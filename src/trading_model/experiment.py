"""Run preregistered scenarios and publish reproducible research artifacts."""
import hashlib
import json
import re
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory

import polars as pl
from threadpoolctl import threadpool_limits

from .engine import BacktestEngine, EngineConfig, assert_no_lookahead
from .execution import (
    DEFAULT_PROFILE_PATH,
    HISTORICAL_STRICT,
    STRESS_CALIBRATION,
    ExecutionModel,
    scenarios,
)
from .metrics import breakeven_extra_bps, concentration, daily_rows, summarize
from .types import MOSCOW

STAMP = pl.Datetime("us", "UTC")
TRADE_SCHEMA = {
    "secid": pl.String, "signal_ts": STAMP, "entry_ts": STAMP, "entry_price": pl.Float64,
    "entry_qty": pl.Int64, "commission_rub": pl.Float64, "realized_rub": pl.Float64,
    "spread_impact_rub": pl.Float64, "exit_price": pl.Float64, "exit_ts": STAMP,
    "observed_at": STAMP, "exit_reason": pl.String, "borrow_fee_rub": pl.Float64,
    "dividend_rub": pl.Float64, "variation_margin_rub": pl.Float64,
    "funding_rub": pl.Float64, "net_pnl_rub": pl.Float64, "scenario": pl.String,
}
FILL_SCHEMA = {
    "ts": STAMP, "signal_ts": STAMP, "secid": pl.String, "qty": pl.Int64, "price": pl.Float64,
    "reference": pl.Float64, "commission": pl.Float64, "notional": pl.Float64,
    "reason": pl.String, "observed_at": STAMP, "realized_rub": pl.Float64, "scenario": pl.String,
}


@dataclass(frozen=True)
class ExperimentConfig:
    run_id: str
    engine: EngineConfig = EngineConfig()
    hypothesis: str | None = None
    seed: int = 0
    n_trials: int = 1
    n_eff: float = 1.
    trial_sharpe_std_daily: float | None = None
    git_sha: str | None = None
    data_manifest_sha256: str | None = None
    robustness: bool = True
    stress_calibration: bool = False

    def __post_init__(self):
        if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", self.run_id)
                or self.hypothesis is not None and not re.fullmatch(r"H-\d{3}", self.hypothesis)
                or not 1 <= self.n_eff <= self.n_trials):
            raise ValueError("Invalid run identity or trial count")


class ExcludeTicker:
    def __init__(self, strategy, ticker):
        self.strategy, self.ticker = strategy, ticker

    def on_bar(self, ctx):
        return [signal for signal in self.strategy.on_bar(ctx) if signal.secid != self.ticker]


def manifest_hash(path=Path("data/manifest.json")):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def trade_rows(result):
    states = {}
    trades = []
    flows = iter(sorted(result.cashflows, key=lambda row: row[0]))
    event = next(flows, None)
    for observed, fill, realized in result.fills:
        while event is not None and event[0] <= fill.ts:
            _, ticker, kind, cash = event
            if ticker in states and kind in {"borrow", "dividend", "variation_margin", "funding"}:
                states[ticker]["cashflows"][kind] += cash
            event = next(flows, None)
        ticker = fill.secid
        if ticker not in states:
            states[ticker] = dict(
                secid=ticker, signal_ts=fill.signal_ts, entry_ts=fill.ts, entry_price=fill.price,
                entry_qty=fill.qty, remaining=fill.qty, exit_notional=0., exit_units=0,
                commission_rub=fill.commission, realized_rub=0., spread_impact_rub=(
                    fill.notional * abs(fill.price - fill.reference) / fill.price),
                cashflows=defaultdict(float))
            continue
        row = states[ticker]
        row["commission_rub"] += fill.commission
        row["spread_impact_rub"] += fill.notional * abs(fill.price - fill.reference) / fill.price
        row["remaining"] += fill.qty
        row["realized_rub"] += realized
        row["exit_notional"] += abs(fill.qty) * fill.price
        row["exit_units"] += abs(fill.qty)
        if row["remaining"] == 0:
            cashflows = row.pop("cashflows")
            row["exit_price"] = row.pop("exit_notional") / row.pop("exit_units")
            row.pop("remaining")
            trade = dict(row, exit_ts=fill.ts, observed_at=observed, exit_reason=fill.reason,
                         borrow_fee_rub=-cashflows["borrow"], dividend_rub=cashflows["dividend"],
                         variation_margin_rub=cashflows["variation_margin"], funding_rub=cashflows["funding"],
                         net_pnl_rub=row["realized_rub"] - row["commission_rub"] + sum(cashflows.values()))
            trades.append(trade)
            states.pop(ticker)
    return trades


def capacity(evaluate, settings, model, adv):
    rows = []
    initial = settings.accounting.target_aum_rub
    unavailable = [reason for present, reason in ((model.profile, "profile_missing"), (adv, "adv_missing"))
                   if not present]
    if unavailable:
        return None, rows, dict.fromkeys(unavailable, 1)
    reasons = Counter()
    for scale in (1, 2, 5, 10):
        config = replace(settings, accounting=replace(settings.accounting, target_aum_rub=initial * scale))
        result = evaluate(config)
        score = summarize(result)["excess_sharpe"]
        failures = Counter()
        if not result.fills:
            failures["no_fills"] += 1
        if result.counters.get("liquidity_clipped_orders", 0):
            failures["liquidity_clipped_orders"] += result.counters["liquidity_clipped_orders"]
        for _, fill, _ in result.fills:
            local = fill.ts.astimezone(MOSCOW)
            limit, reason = model.select_calibration(fill.secid, fill.ts, fill.qty, fill.notional)
            if reason:
                failures[reason] += 1
            turnover = adv.get((fill.secid, local.date()))
            if not turnover:
                failures["adv_unavailable_for_fill"] += 1
            elif fill.notional > turnover * .01:
                failures["above_adv_limit"] += 1
            if limit and fill.notional > limit["max_order_rub_l2"]:
                failures["above_l2_depth_limit"] += 1
        supported = not failures
        if score is None:
            failures["excess_sharpe_unavailable"] += 1
        elif score < .5:
            failures["excess_sharpe_below_threshold"] += 1
        if result.unresolved:
            failures["open_positions"] += 1
        reasons.update(failures)
        rows.append(dict(aum_rub=initial * scale, excess_sharpe=score, limits_supported=supported,
                         passed=not failures, fills=len(result.fills), reasons=dict(failures)))
    eligible = [row["aum_rub"] for row in rows if row["passed"]]
    return max(eligible, default=None), rows, dict(reasons)


def run_experiment(config, factory, dataset, instruments, *, profile=None, observed_spread=None,
                   profile_source=None, cutoffs=(), output_root=None):
    if config.hypothesis and not cutoffs:
        raise ValueError("Registered runs require lookahead cutoffs")
    adv = {(ticker, day): value for ticker, day, value in dataset.adv}
    if profile is None:
        profile = ExecutionModel.load_profile()
        profile_source = profile_source or str(DEFAULT_PROFILE_PATH)
    else:
        profile_source = profile_source or "caller_supplied"
    profile_dates = {
        field: selector((str(row[field]) for row in profile.values() if row.get(field)), default=None)
        for field, selector in (("first_session", min), ("last_session", max))
    }

    def execution_model(settings, mode):
        return ExecutionModel(settings.execution, profile, observed_spread, adv, calibration_mode=mode)

    def engine(settings, mode=HISTORICAL_STRICT):
        return BacktestEngine(settings, instruments, execution_model(settings, mode))

    def evaluate(settings, strategy_factory=factory, *, mode=HISTORICAL_STRICT):
        return engine(settings, mode).run(strategy_factory(), dataset)

    def capacity_report(settings, mode):
        estimate, rows, reasons = capacity(
            lambda scaled: evaluate(scaled, mode=mode), settings, execution_model(settings, mode), adv)
        return dict(mode=mode, profile_source=str(profile_source), **profile_dates,
                    estimated_capacity_rub=estimate, rows=rows, reasons=reasons)

    results, equity, trades, executions = {}, [], [], []
    base_settings = None
    with threadpool_limits(limits=1):
        if cutoffs:
            assert_no_lookahead(engine(config.engine), factory, dataset, cutoffs)
        for label, (execution, borrow) in scenarios(config.engine.execution).items():
            accounting = config.engine.accounting
            if accounting.margin_mode == "legacy":
                accounting = replace(accounting, borrow_spread=borrow)
            settings = replace(config.engine, execution=execution, accounting=accounting)
            result = evaluate(settings)
            rows = trade_rows(result)
            metrics = summarize(result, n_eff=config.n_eff,
                                trial_sharpe_std_daily=config.trial_sharpe_std_daily, seed=config.seed)
            metrics.update(concentration(row["net_pnl_rub"] for row in rows))
            results[label] = dict(metrics, counters=result.counters, unresolved=result.unresolved,
                                  accounting=result.accounting,
                                  n_trades=len(rows), n_signals=len(result.signals))
            equity.extend(dict(row, scenario=label) for row in daily_rows(result))
            trades.extend(dict(row, scenario=label) for row in rows)
            executions.extend(dict(asdict(fill), observed_at=observed, realized_rub=pnl, scenario=label)
                              for observed, fill, pnl in result.fills)
            if label == "BASE_REALISTIC":
                base_settings = settings
                base_result = result
        base = results["BASE_REALISTIC"]
        if config.robustness:
            def at_cost(bps):
                settings = replace(base_settings, execution=replace(base_settings.execution, extra_bps=bps))
                return summarize(evaluate(settings))["excess_return"]

            base["breakeven_extra_bps"] = breakeven_extra_bps(at_cost)
            removals = {}
            for ticker in sorted({fill.secid for _, fill, _ in base_result.fills}):
                rerun = evaluate(base_settings, lambda ticker=ticker: ExcludeTicker(factory(), ticker))
                removals[ticker] = summarize(rerun)["excess_return"]
            base["leave_one_ticker_out"] = removals
            base["leave_one_ticker_out_worst"] = min(removals.values(), default=None)
            historical = capacity_report(base_settings, HISTORICAL_STRICT)
            base["estimated_capacity_rub"] = historical["estimated_capacity_rub"]
            base["capacity_stress"] = historical["rows"]
            base["capacity_calibration"] = {key: value for key, value in historical.items() if key != "rows"}
        if config.stress_calibration:
            stress_settings = replace(base_settings, execution=replace(base_settings.execution,
                                                                        l2_slippage_quantile="p90"))
            base["stress_calibration"] = capacity_report(stress_settings, STRESS_CALIBRATION)
    report = dict(run_id=config.run_id, config=asdict(config), scenarios=results,
                  instruments={ticker: asdict(spec) for ticker, spec in sorted(instruments.items())},
                  lookahead="pass" if cutoffs else "not_run")
    if config.hypothesis:
        report["results"] = {config.hypothesis: dict(evaluated=True, status="stage2_candidate")}
    root = Path(output_root) if output_root else Path(
        "artifacts/runs" if config.hypothesis else "artifacts/diagnostics")
    root.mkdir(parents=True, exist_ok=True)
    destination = root / config.run_id
    if destination.exists():
        raise FileExistsError(destination)
    with TemporaryDirectory(dir=root) as temp:
        staging = Path(temp) / config.run_id
        staging.mkdir()
        (staging / "report.json").write_text(
            json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n",
            encoding="utf-8")
        pl.from_dicts(equity, infer_schema_length=None).write_parquet(staging / "equity_daily.parquet")
        pl.from_dicts(trades, schema=TRADE_SCHEMA).write_parquet(staging / "trades.parquet")
        pl.from_dicts(executions, schema=FILL_SCHEMA).write_parquet(staging / "fills.parquet")
        staging.rename(destination)
    return report
