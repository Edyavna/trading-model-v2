"""Preregistered H-027. Explicit invocation only."""

import json
from datetime import date
from math import prod
from pathlib import Path

import numpy as np

from trading_model.accounting import AccountingConfig
from trading_model.allocator import AllocationConfig
from trading_model.data_view import load_opening_dev, opening_schedule
from trading_model.engine import BacktestEngine, EngineConfig
from trading_model.execution import ExecutionConfig
from trading_model.metrics import daily_rows, paired_bootstrap_interval
from trading_model.types import MOSCOW, Instrument


def risk_free(days, rates):
    def factor(a, b):
        known = max((d for d in rates if d <= a), default=None)
        if known is None or b <= a:
            raise ValueError("Missing prior rate or invalid calendar")
        return 1 + rates[known] * (b - a).days / 365

    return prod(factor(a, b) for a, b in zip(days[:-1], days[1:], strict=True)) - 1


def regime_signal(calendar, idx, prices, rates):
    if not 61 <= idx < len(calendar) or calendar[idx - 61] < date(2022, 3, 28):
        raise ValueError("Invalid warmup")
    days = calendar[idx - 61 : idx]
    return prices[days[-1]] / prices[days[0]] - 1 > risk_free(days, rates)


def decision_status(base, controls, stress, stressed, dd, equity_dd, lower):
    if base <= max(controls):
        return "stop"
    if stress > max(stressed) and dd < equity_dd and len(lower) == 2 and min(lower) > 0:
        return "require_forward_protocol"
    return "inconclusive"


def bootstrap(a, b):
    return {
        str(k): paired_bootstrap_interval(a, b, block=k, seed=27, repetitions=10000)
        for k in (20, 10, 40)
    }


def run_path(dataset, stress, regimes):
    config = EngineConfig(
        AccountingConfig(
            target_aum_rub=1_000_000,
            apply_income_tax=False,
            dividend_tax=0.0,
            dividend_policy="statutory_lag",
            require_workday_for_estimate=True,
            cash_mode="lqdt",
            ruble_buffer_fraction=0.15,
            lqdt_tax_rate=0.0,
            lqdt_settlement_sessions=1,
            lqdt_participation=0.02,
            lqdt_commission_bps=6 if stress else 4,
            lqdt_half_spread_bps=16 if stress else 8,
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
    return engine.run_openings(dataset, regimes=regimes)


def trajectory(dataset, stress, regimes, *, opening_days=None):
    result = run_path(dataset, stress, regimes)
    if opening_days is not None:
        opening_days.update(str(ts.astimezone(MOSCOW).date()) for ts, _, _ in result.fills)
        for skip in result.skips:
            if skip["reason"] == "price_scale":
                raise ValueError("Unresolved archive price scale")
            if skip["reason"] != "stale_mark":
                opening_days.add(skip["day"])
    rows = daily_rows(result)
    levels = np.array([result.initial_capital] + [row["equity"] for row in rows])
    returns = levels[1:] / levels[:-1] - 1
    days = [row["session_date"] for row in rows]
    if days != [p.day for p in dataset.openings]:
        raise ValueError("Unpaired sessions")
    fills = [f for _, f, _ in result.fills]
    counts = result.counters
    summary = dict(
        total=float(levels[-1] / levels[0] - 1),
        annual={
            str(y): prod(1 + r for d, r in zip(days, returns, strict=True) if d.year == y) - 1
            for y in sorted({d.year for d in days})
        },
        max_drawdown=rows[-1]["worst_drawdown_to_date"],
        turnover_rub=sum(f.notional for f in fills),
        commission_rub=sum(f.commission for f in fills),
        spread_rub=sum(abs(f.price - f.reference) * abs(f.qty) for f in fills),
        lqdt_fees_rub=counts["lqdt_fees_rub"],
        switches=counts.get("switches", 0),
        delay_sessions=counts.get("transition_days", 0),
        shares={
            k: counts.get(k.lower() + "_days", 0) / len(days)
            for k in ("RISK_ON", "RISK_OFF", "TRANSITION")
        },
        stale_marks=counts.get("stale_marks", 0),
        skips=len(result.skips),
        counters=counts,
        daily=rows,
        cashflows=result.cashflows,
    )
    return summary, returns


def evaluate(dataset, benchmark):
    calendar = sorted(benchmark)
    start = dataset.openings[0].day
    prices = {d: pair[1] for d, pair in benchmark.items()}
    rates = dict(dataset.rates)
    schedule = opening_schedule(calendar, start, step=21)
    signals = {d: regime_signal(calendar, calendar.index(d), prices, rates) for d in schedule}
    controls = ("control_equities", "control_lqdt")
    paths = {
        "candidate": signals,
        controls[0]: dict.fromkeys(schedule, True),
        controls[1]: dict.fromkeys(schedule, False),
    }
    days = calendar[calendar.index(start) :]
    if days != [p.day for p in dataset.openings]:
        raise ValueError("Incomplete calendar")
    report = dict(
        MCFTR=prices[days[-1]] / benchmark[start][0] - 1,
        RUSFAR=risk_free(days, rates),
        decisions={str(d): v for d, v in signals.items()},
    )
    opening_days = set(report["decisions"])
    anomalies = [entry for entry in dataset.opening_audit if not entry["valid"]]
    report["opening_audit_anomalies"] = anomalies
    for case in ("base", "stress"):
        rows = report[case] = {}
        returns = {}
        for name, flags in paths.items():
            rows[name], returns[name] = trajectory(
                dataset, case == "stress", flags, opening_days=opening_days
            )
        rows["intervals"] = {k: bootstrap(returns["candidate"], returns[k]) for k in controls}
    if any(entry["day"] in opening_days for entry in anomalies):
        raise ValueError("Unresolved archive price scale")
    base, stress = report["base"], report["stress"]
    report["status"] = decision_status(
        base["candidate"]["total"],
        [base[k]["total"] for k in controls],
        stress["candidate"]["total"],
        [stress[k]["total"] for k in controls],
        stress["candidate"]["max_drawdown"],
        stress[controls[0]]["max_drawdown"],
        [ci["20"][0] for ci in base["intervals"].values() if ci["20"] is not None],
    )
    return report


def run_h027(run_id, *, output_root=Path("artifacts/runs")):
    import re

    from scripts.verify_data_manifest import verify

    if not re.fullmatch(r"h027-[a-zA-Z0-9_-]+", run_id):
        raise ValueError("Invalid run id")
    folder = Path(output_root) / run_id
    folder.mkdir(parents=True, exist_ok=False)
    verify(Path.cwd())
    dataset, benchmark = load_opening_dev(
        lambda prices, calendar, i, members: tuple(sorted(members)), daily_lqdt=True
    )
    report = dict(run_id=run_id, **evaluate(dataset, benchmark))
    payload = json.dumps(report, default=str, allow_nan=False)
    (folder / "report.json").write_text(payload, encoding="utf8")
    return report


if __name__ == "__main__":
    import argparse
    import sys
    from contextlib import redirect_stdout

    parser = argparse.ArgumentParser()
    parser.add_argument("run_id")
    args = parser.parse_args()
    with redirect_stdout(sys.stderr):
        report = run_h027(args.run_id)
    print(json.dumps(report, default=str, allow_nan=False))
