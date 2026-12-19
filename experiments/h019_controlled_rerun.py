"""H-019 controlled repeat. Importing this module never starts an evaluation."""

import json
import re
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

import numpy as np
import polars as pl

from scripts.verify_data_manifest import verify
from trading_model.accounting import AccountingConfig
from trading_model.allocator import AllocationConfig
from trading_model.data_view import MarketIndex, load_opening_dev
from trading_model.engine import BacktestEngine, EngineConfig
from trading_model.execution import ExecutionConfig
from trading_model.experiment import FILL_SCHEMA, execution_summary, manifest_hash
from trading_model.metrics import daily_rows, paired_bootstrap_interval
from trading_model.types import Instrument


def prepare(prices, calendar, i, members):
    recent, old = calendar[i - 1], calendar[i - 61]
    scores = [
        (1 - prices[t, recent] / prices[t, old], t)
        for t in members
        if (prices.get((t, recent)) or 0) > 0 and (prices.get((t, old)) or 0) > 0
    ]
    return tuple(t for _, t in sorted(scores))


def intervals(a, b):
    return {
        str(k): paired_bootstrap_interval(a, b, block=k, seed=19, repetitions=10_000)
        for k in (20, 10, 40)
    }


def compounded(values):
    return float(np.prod(1 + np.asarray(values)) - 1)


def attribution(days, a, b):
    keep = [d.year != 2023 for d in days]
    return compounded(np.asarray(a)[keep]) - compounded(np.asarray(b)[keep])


def trajectory(dataset, stress, candidate):
    config = EngineConfig(
        AccountingConfig(
            target_aum_rub=1_000_000,
            apply_income_tax=False,
            dividend_tax=0.0,
            dividend_policy="statutory_lag",
            require_workday_for_estimate=True,
            cash_mode="zero",
        ),
        ExecutionConfig(
            commission_bps=6 if stress else 4,
            fixed_half_spread_bps=16 if stress else 8,
            impact_coeff=0.15,
            max_participation_rate=0.02,
        ),
        AllocationConfig(max_sector_exposure=1.0),
    )
    engine = BacktestEngine(config, {t: Instrument(1) for t in dataset.equity_lot_required})
    result = engine.run_openings(dataset, candidate=candidate)
    rows = daily_rows(result)
    levels = np.array([result.initial_capital] + [row["equity"] for row in rows])
    returns = levels[1:] / levels[:-1] - 1
    days = [row["session_date"] for row in rows]
    fills = [dict(asdict(f), observed_at=ts, realized_rub=pnl) for ts, f, pnl in result.fills]
    summary = dict(
        config=asdict(config),
        counters=result.counters,
        skips=result.skips,
        terminal=result.terminal_positions,
        execution=execution_summary(result.fills),
        fills=fills,
        daily=[dict(row, day=str(d)) for row, d in zip(rows, days, strict=True)],
        total=compounded(returns),
        annual={
            str(y): compounded(returns[[d.year == y for d in days]])
            for y in sorted({d.year for d in days})
        },
        turnover_rub=sum(f["notional"] for f in fills),
        commission_rub=sum(f["commission"] for f in fills),
        spread_rub=sum(abs(f["price"] - f["reference"]) * abs(f["qty"]) for f in fills),
    )
    return summary, days, returns


def decision_status(base, lower, stress, without_2023):
    if base <= 0:
        return "stop"
    if lower is not None and min(lower, stress, without_2023) > 0:
        return "require_forward_protocol"
    return "inconclusive"


def evaluate(dataset, benchmark, run_id):
    if any(not entry["valid"] for entry in dataset.opening_audit):
        raise ValueError("Unresolved archive price scale")
    days = sorted(benchmark)
    index = MarketIndex(dataset)
    ages, rates = [], []
    for day in days:
        rate = index.risk_free_before(day)
        if rate is None:
            raise ValueError("Missing prior RUSFAR")
        ages.append((day - max(d for d in index.rate_days if d < day)).days)
        rates.append(rate)
    cash_return = compounded(
        [
            (1 + rates[i - 1]) ** ((day - days[i - 1]).days / 365) - 1
            for i, day in enumerate(days)
            if i
        ]
    )
    benchmarks = dict(
        mcftr_open_equals_close=all(o == c for o, c in benchmark.values()),
        mcftr=benchmark[days[-1]][1] / benchmark[days[0]][0] - 1,
        calendar=list(map(str, days)),
        rusfar_age_days=ages,
        rates=rates,
        rusfar=cash_return,
    )
    scenarios, comparison = {}, {}
    for label in ("base", "stress"):
        pair = []
        for side in ("candidate", "control"):
            summary, dates, values = trajectory(dataset, label == "stress", side == "candidate")
            if dates != days:
                raise ValueError("Unpaired MCFTR dates")
            scenarios[f"{label}_{side}"] = summary
            pair.append(values)
        a, b = pair
        comparison[label] = dict(
            difference=compounded(a) - compounded(b),
            without_2023=attribution(days, a, b),
            intervals=intervals(a, b),
        )
    base = comparison["base"]
    lower = base["intervals"]["20"]
    decision = decision_status(
        base["difference"],
        lower[0] if lower else None,
        comparison["stress"]["difference"],
        base["without_2023"],
    )
    return json.loads(
        json.dumps(
            dict(
                run_id=run_id,
                opening_audit=dataset.opening_audit,
                benchmarks=benchmarks,
                scenarios=scenarios,
                results={"H-019": dict(evaluated=True, status=decision, comparison=comparison)},
            ),
            default=str,
            allow_nan=False,
        )
    )


def run_controlled(run_id):
    """Explicit step 2B only. Reserve a unique output directory before computing."""
    if not re.fullmatch(r"h019-[a-zA-Z0-9_-]+", run_id):
        raise ValueError("Invalid run id")
    protocol = Path("docs/research/h019-controlled-rerun.md")
    frozen = dict(
        re.findall(r"^([\w./-]+) ([a-f0-9]{64})$", protocol.read_text(encoding="utf8"), re.M)
    )
    if len(frozen) != 10 or any(manifest_hash(Path(p)) != digest for p, digest in frozen.items()):
        raise ValueError("H-019 input hashes differ")
    verify(Path.cwd())
    dataset, benchmark = load_opening_dev(prepare)
    if any(not entry["valid"] for entry in dataset.opening_audit):
        raise ValueError("Unresolved archive price scale")
    hashes = {
        **frozen,
        "runner": manifest_hash(Path(__file__)),
        "protocol": manifest_hash(protocol),
    }
    folder = Path("artifacts/runs") / run_id
    folder.mkdir(parents=True, exist_ok=False)
    report = evaluate(dataset, benchmark, run_id)
    report["hashes"] = hashes
    write_report(report, folder)
    return report


def write_report(report, folder):
    records = [
        dict(row, scenario=key)
        for key, scenario in report["scenarios"].items()
        for row in scenario["fills"]
    ]
    for row in records:
        for field in ("ts", "signal_ts", "observed_at"):
            row[field] = datetime.fromisoformat(row[field])
    pl.from_dicts(records, schema=FILL_SCHEMA).write_parquet(folder / "fills.parquet")
    (folder / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")
    return report
