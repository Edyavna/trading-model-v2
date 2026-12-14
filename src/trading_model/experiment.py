"""Run preregistered scenarios and publish reproducible research artifacts."""
import hashlib
import json
import re
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, replace
from datetime import datetime, time
from pathlib import Path
from tempfile import TemporaryDirectory

import polars as pl
from threadpoolctl import threadpool_limits

from .data_view import FORTS_FROZEN, load_forts_specs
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
from .validation import probability_of_backtest_overfitting

STAMP = pl.Datetime("us", "UTC")
TRADE_SCHEMA = {
    "secid": pl.String, "signal_ts": STAMP, "entry_ts": STAMP, "entry_price": pl.Float64,
    "entry_qty": pl.Int64, "commission_rub": pl.Float64, "realized_rub": pl.Float64,
    "spread_impact_rub": pl.Float64, "exit_price": pl.Float64, "exit_ts": STAMP,
    "observed_at": STAMP, "exit_reason": pl.String, "borrow_fee_rub": pl.Float64,
    "dividend_rub": pl.Float64, "variation_margin_rub": pl.Float64,
    "funding_rub": pl.Float64, "net_pnl_rub": pl.Float64, "scenario": pl.String,
    "status": pl.String, "remaining_qty": pl.Int64, "terminal_price": pl.Float64,
    "unrealized_rub": pl.Float64,
}
FILL_SCHEMA = {
    "ts": STAMP, "signal_ts": STAMP, "secid": pl.String, "qty": pl.Int64, "price": pl.Float64,
    "reference": pl.Float64, "commission": pl.Float64, "notional": pl.Float64,
    "reason": pl.String, "execution_source": pl.String,
    "observed_at": STAMP, "realized_rub": pl.Float64, "scenario": pl.String,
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
    bootstrap_block_sessions: int = 5
    validate_cpcv: bool = False
    validate_pbo: bool = False
    synthetic_forts: bool = False

    def __post_init__(self):
        if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", self.run_id)
                or type(self.synthetic_forts) is not bool
                or self.synthetic_forts and self.hypothesis is not None
                or self.hypothesis is not None and not re.fullmatch(r"H-\d{3}", self.hypothesis)
                or type(self.bootstrap_block_sessions) is not int or self.bootstrap_block_sessions < 1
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


def execution_summary(fills):
    sources = Counter()
    total = fallback_total = 0.
    fallback_count = 0
    for _, fill, _ in fills:
        sources[fill.execution_source] += 1
        total += fill.notional
        if fill.execution_source.startswith("heuristic_fallback:"):
            fallback_count += 1
            fallback_total += fill.notional
    return {
        "source_counts": dict(sources),
        "fallback_fills": fallback_count,
        "fallback_fill_share": fallback_count / len(fills) if fills else None,
        "fallback_notional_share": fallback_total / total if total else None,
        "forced_fills": sources["forced_fixed_spread"],
    }


def trade_rows(result):
    states = {}
    trades = []
    events = [(ts, 1, (ticker, kind, cash)) for ts, ticker, kind, cash in result.cashflows]
    for split in result.trade_splits:
        stamp = datetime.combine(split.effective, time(), MOSCOW)
        events.append((stamp, 0, split))
    flow = iter(sorted(events, key=lambda row: row[:2]))
    event = next(flow, None)

    def advance(through):
        nonlocal event
        while event is not None and event[0] <= through:
            _, priority, payload = event
            if priority == 0:
                row = states.get(payload.secid)
                if row is not None:
                    ratio = payload.new_shares / payload.old_shares
                    row["remaining"] = row["remaining"] * payload.new_shares // payload.old_shares
                    row["exit_units"] *= ratio
            else:
                ticker, kind, cash = payload
                if ticker in states and kind in {"borrow", "dividend", "variation_margin", "funding"}:
                    states[ticker]["cashflows"][kind] += cash
            event = next(flow, None)

    def finish(row, *, ts=None, observed=None, reason=None, terminal=None):
        cashflows = row.pop("cashflows")
        qty, exit_units = row.pop("remaining"), row.pop("exit_units")
        exit_notional = row.pop("exit_notional")
        unrealized = terminal["unrealized_rub"] if terminal else 0.
        return dict(row, status="open" if terminal else "closed", remaining_qty=qty,
                    terminal_price=terminal["price"] if terminal else None, unrealized_rub=unrealized,
                    exit_price=exit_notional / exit_units if terminal is None else None,
                    exit_ts=ts, observed_at=observed, exit_reason=reason,
                    borrow_fee_rub=-cashflows["borrow"], dividend_rub=cashflows["dividend"],
                    variation_margin_rub=cashflows["variation_margin"], funding_rub=cashflows["funding"],
                    net_pnl_rub=row["realized_rub"] + unrealized - row["commission_rub"] + sum(cashflows.values()))

    for observed, fill, realized in result.fills:
        advance(fill.ts)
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
        if row["remaining"] == 0 or row["remaining"] * fill.qty < 0:
            row["exit_notional"] += abs(fill.qty) * fill.price
            row["exit_units"] += abs(fill.qty)
        if row["remaining"] == 0:
            trades.append(finish(states.pop(ticker), ts=fill.ts, observed=observed, reason=fill.reason))
    if result.equity:
        stamp = result.equity[-1].ts
        advance(stamp)
        for ticker, terminal in sorted(result.terminal_positions.items()):
            row = states[ticker]
            if row["remaining"] != terminal["quantity"]:
                raise ValueError(f"Trade attribution quantity mismatch: {ticker}")
            trades.append(finish(row, observed=stamp, terminal=terminal))
    return trades


def validation_report(config, cpcv, pbo):
    report = {}
    if config.validate_cpcv:
        if cpcv is None:
            report["cpcv"] = dict(status="skipped", reason="splitter_labels_calendar_required")
        else:
            splitter, labels, calendar = cpcv
            folds = list(splitter.split(labels, calendar))
            paths = splitter.paths(folds, labels, calendar)
            report["cpcv"] = dict(status="pass", folds=len(folds), paths=len(paths),
                                  test_groups=[list(fold.groups) for fold in folds],
                                  train_sizes=[len(fold.train) for fold in folds],
                                  test_sizes=[len(fold.test) for fold in folds])
    if config.validate_pbo:
        if pbo is None:
            report["pbo"] = dict(status="skipped", reason="preregistered_candidates_and_fold_scores_required")
        else:
            candidates, train_scores, test_scores = pbo
            if len(set(candidates)) != len(candidates) or any(
                len(row) != len(candidates) for matrix in (train_scores, test_scores) for row in matrix
            ):
                raise ValueError("PBO scores must correspond to distinct preregistered candidates")
            report["pbo"] = dict(status="pass", candidates=list(candidates), folds=len(train_scores),
                                 probability=probability_of_backtest_overfitting(train_scores, test_scores))
    return report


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
                   profile_source=None, cutoffs=(), output_root=None, cpcv=None, pbo=None):
    if config.hypothesis and not cutoffs:
        raise ValueError("Registered runs require lookahead cutoffs")
    forts = set(dataset.forts_tickers)
    forts.update(ticker for ticker, spec in instruments.items() if spec.futures)
    forts.update(event.secid for event in dataset.settlements)
    forts.update(ticker for event in dataset.rolls for ticker in (event.old, event.new))
    if forts and not config.synthetic_forts:
        days = {ticker: set() for ticker in forts}
        for bar in dataset.bars:
            if bar.secid in days:
                days[bar.secid].add(bar.start.astimezone(MOSCOW).date())
        for event in dataset.settlements:
            days[event.secid].add(event.ts.astimezone(MOSCOW).date())
        for event in dataset.rolls:
            day = event.ts.astimezone(MOSCOW).date()
            days[event.old].add(day)
            days[event.new].add(day)
        for ticker, dates in sorted(days.items()):
            if not dates:
                raise ValueError(f"{FORTS_FROZEN}: {ticker}: no dated bars or events")
            start, end = min(dates), max(dates)
            spec = load_forts_specs([ticker], start=start, end=end)[ticker]
            if instruments.get(ticker) != spec:
                raise ValueError(f"{FORTS_FROZEN}: {ticker}, {start}..{end}: supplied terms differ")
    validation = validation_report(config, cpcv, pbo)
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
                                trial_sharpe_std_daily=config.trial_sharpe_std_daily, seed=config.seed,
                                bootstrap_block_sessions=config.bootstrap_block_sessions)
            metrics.update(concentration(row["net_pnl_rub"] for row in rows))
            trade_pnl = sum(row["net_pnl_rub"] for row in rows)
            unrealized = sum(row["unrealized_rub"] for row in rows)
            nav_pnl = result.equity[-1].close - result.initial_capital
            metrics.update(trade_net_pnl_rub=trade_pnl, unrealized_pnl_rub=unrealized,
                           unrealized_share_of_nav_pnl=unrealized / nav_pnl if nav_pnl else None,
                           nav_pnl_rub=nav_pnl, non_trade_nav_residual_rub=nav_pnl - trade_pnl,
                           unknown_sector_exposure=result.counters["unknown_sector_exposure"])
            n_open = sum(row["status"] == "open" for row in rows)
            results[label] = dict(metrics, counters=result.counters, unresolved=result.unresolved,
                                  accounting=result.accounting, execution=execution_summary(result.fills),
                                  n_trades=len(rows) - n_open, n_open_trades=n_open, n_signals=len(result.signals))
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
    report = dict(run_id=config.run_id, config=asdict(config), scenarios=results, validation=validation,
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
