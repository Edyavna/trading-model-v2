"""H-031. Preregistered MX timing with shared opening execution."""

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from contextlib import redirect_stdout
from dataclasses import asdict
from datetime import date, timedelta
from math import isfinite, prod
from pathlib import Path
from statistics import median

import polars as pl

from experiments.h027_regime_lqdt import decision_status as decision_status
from experiments.h027_regime_lqdt import risk_free, run_path
from experiments.h028_h030_futoi_commodities import snapshot, zscore
from scripts.verify_data_manifest import verify
from trading_model.data_view import _safe_parquet, load_opening_dev, opening_schedule
from trading_model.metrics import daily_rows, paired_bootstrap_interval
from trading_model.minute_units import ticker_switch
from trading_model.types import MOSCOW

GAP = ("2022-10-10", "GAZP")
CONTROLS = ("control_equities", "control_lqdt")


def top10(calendar, idx, members, values, boundary):
    if idx < 20:
        return ()

    def turnover(t, d):
        code = ("TCSG" if d < boundary else "T") if t in {"TCSG", "T"} else t
        v = values.get((code, d))
        return v if v is not None and isfinite(v) and v > 0 else 0

    scores = {t: median(turnover(t, d) for d in calendar[idx - 20 : idx]) for t in members}
    return tuple(sorted((t for t in scores if scores[t] > 0), key=lambda t: (-scores[t], t))[:10])


def regimes(calendar, schedule, rows):
    groups = defaultdict(list)
    for row in rows:
        if row["ticker"] == "MX":
            groups[row["trade_session_date"]].append(row)
    flags, details = {}, {}
    for d in schedule:
        i = calendar.index(d)
        window = [
            snapshot(groups[str(calendar[j])], str(calendar[j + 1]))
            for j in range(max(0, i - 20), i)
        ]
        result = zscore(window)
        z = result[0] if result else None
        certified = len(window) == 20 and all(x is not None and x[1] for x in window)
        flags[d] = z is not None and z > 0
        details[str(d)] = dict(signal_day=str(calendar[i - 1]), z_mx=z, certified=certified)
    return flags, details


def expiration_switches(flags):
    total = 0
    prev = None
    for d, on in sorted(flags.items()):
        if prev is not None and on != prev and d.month in (3, 6, 9, 12):
            first = d.replace(day=1)
            third = first + timedelta(days=14 + (3 - first.weekday()) % 7)
            total += int(abs((d - third).days) <= 2)
        prev = on
    return total


def audit(entries, opening_days, scale_skips, filled):
    anomalies = [e for e in entries if not e["valid"]]
    exceptions = set()
    for e in anomalies:
        key = (e["day"], e["secid"])
        if key == GAP and e.get("ex_div_amount") == 51.03 and key not in filled:
            exceptions.add(key)
        elif e["day"] in opening_days:
            raise ValueError("Unresolved archive price scale")
    if set(scale_skips) - exceptions:
        raise ValueError("Unresolved archive price scale")
    return anomalies


def trajectory(dataset, stress, flags, certified_start, opening_days, scale_skips):
    result = run_path(dataset, stress, flags)
    rows = daily_rows(result)
    days = [r["session_date"] for r in rows]
    if days != [p.day for p in dataset.openings]:
        raise ValueError("Unpaired sessions")
    levels = [result.initial_capital] + [r["equity"] for r in rows]
    returns = [b / a - 1 for a, b in zip(levels[:-1], levels[1:], strict=True)]
    plans = {p.day: p for p in dataset.openings}
    fills = []
    zero = 0
    for ts, fill, pnl in result.fills:
        day = ts.astimezone(MOSCOW).date()
        plan = plans[day]
        quote = next(q for q in plan.quotes if q.secid == fill.secid and q.end == ts)
        turnover = plan.prior[fill.secid][1]
        zero += int(quote.synthetic or quote.volume <= 0 or turnover <= 0)
        opening_days.add(str(day))
        fills.append(
            dict(day=str(day), **asdict(fill), prior_turnover_rub=turnover, realized_rub=pnl)
        )
    if zero:
        raise ValueError("Zero volume opening fill")
    skips = Counter(
        dict.fromkeys(
            (
                "stale_mark",
                "price_scale",
                "cash",
                "participation_or_lot",
                "missing_open",
                "lot_or_split",
                "missing_prior",
                "lot_unavailable",
                "exposure",
            ),
            0,
        )
    )
    for skip in result.skips:
        reason = skip["reason"]
        skips[reason] += 1
        if reason != "stale_mark":
            opening_days.add(skip["day"])
        if reason == "price_scale":
            scale_skips.append((skip["day"], skip["secid"]))
    c = result.counters
    clipped = c.get("liquidity_clipped_orders", 0)
    cert = None
    if certified_start is not None:
        cert = (
            prod(
                1 + r
                for d, r in zip(days, returns, strict=True)
                if d.year == 2025 and d >= certified_start
            )
            - 1
        )
    return dict(
        total=levels[-1] / levels[0] - 1,
        annual={
            str(y): prod(1 + r for d, r in zip(days, returns, strict=True) if d.year == y) - 1
            for y in sorted({d.year for d in days})
        },
        max_drawdown=rows[-1]["worst_drawdown_to_date"],
        turnover_rub=sum(f["notional"] for f in fills),
        commission_rub=sum(f["commission"] for f in fills),
        spread_rub=sum(abs(f["price"] - f["reference"]) * abs(f["qty"]) for f in fills),
        lqdt_fees_rub=c["lqdt_fees_rub"],
        switches=c.get("switches", 0),
        delay_sessions=c.get("transition_days", 0),
        shares={
            k: c.get(k.lower() + "_days", 0) / len(days)
            for k in ("RISK_ON", "RISK_OFF", "TRANSITION")
        },
        fills_count=len(fills),
        liquidity_clipped_orders=clipped,
        clipped_ratio=clipped / len(fills) if fills else None,
        zero_volume_fills=zero,
        skip_counts=dict(skips),
        terminal_positions=result.terminal_positions,
        certified_2025=cert,
        expiration_week_switches=expiration_switches(flags),
        fills=fills,
        skips=result.skips,
        counters=c,
        daily=rows,
        cashflows=result.cashflows,
    ), returns


def evaluate(dataset, benchmark, positions):
    calendar = sorted(benchmark)
    days = [p.day for p in dataset.openings]
    if days != calendar[calendar.index(days[0]) :]:
        raise ValueError("Incomplete calendar")
    schedule = opening_schedule(calendar, days[0], step=10)
    signals, details = regimes(calendar, schedule, positions)
    start = next((d for d in schedule if d.year == 2025 and details[str(d)]["certified"]), None)
    paths = {
        "candidate": signals,
        CONTROLS[0]: dict.fromkeys(schedule, True),
        CONTROLS[1]: dict.fromkeys(schedule, False),
    }
    report = dict(
        MCFTR=benchmark[days[-1]][1] / benchmark[days[0]][0] - 1,
        RUSFAR=risk_free(days, dict(dataset.rates)),
        decisions={str(d): v for d, v in signals.items()},
        mx=details,
        certified_start=start,
        limitations=["uncertified_publication_timing"],
        ranking={str(p.day): p.ranking for p in dataset.openings},
    )
    opening_days = set(report["decisions"])
    scale_skips = []
    filled = set()
    for case in ("base", "stress"):
        rows = report[case] = {}
        returns = {}
        for name, flags in paths.items():
            rows[name], returns[name] = trajectory(
                dataset, case == "stress", flags, start, opening_days, scale_skips
            )
            filled.update((f["day"], f["secid"]) for f in rows[name]["fills"])
        rows["intervals"] = {
            k: {
                str(b): paired_bootstrap_interval(
                    returns["candidate"], returns[k], block=b, repetitions=10000, seed=31
                )
                for b in (20, 10, 40)
            }
            for k in CONTROLS
        }
    report["opening_audit_anomalies"] = audit(
        dataset.opening_audit, opening_days, scale_skips, filled
    )
    base, stress = report["base"], report["stress"]
    status = decision_status(
        base["candidate"]["total"],
        [base[k]["total"] for k in CONTROLS],
        stress["candidate"]["total"],
        [stress[k]["total"] for k in CONTROLS],
        stress["candidate"]["max_drawdown"],
        stress["control_equities"]["max_drawdown"],
        [ci["20"][0] for ci in base["intervals"].values() if ci["20"] is not None],
    )
    report.update(status=status, results={"H-031": dict(status=status, evaluated=True)})
    return report


def load_inputs():
    root = Path("data/processed")
    daily = (
        _safe_parquet(root / "stocks_daily.parquet").select("secid", "tradedate", "value").collect()
    )
    values = {(t, date.fromisoformat(d)): v for t, d, v in daily.iter_rows()}
    if len(values) != daily.height:
        raise ValueError("Duplicate daily turnover")
    boundary = date.fromisoformat(ticker_switch()["effective_date"])

    def rank(_prices, calendar, idx, members):
        return top10(calendar, idx, members, values, boundary)

    dataset, benchmark = load_opening_dev(rank, daily_lqdt=True)
    positions = (
        _safe_parquet(root / "futoi_daily.parquet").filter(pl.col("ticker") == "MX").collect()
    )
    return dataset, benchmark, positions.iter_rows(named=True)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("run_id")
    run = parser.parse_args(argv).run_id
    if not re.fullmatch(r"h031-[0-9]{8}-[A-Za-z0-9][A-Za-z0-9_-]*", run):
        raise ValueError("Invalid run ID")
    date.fromisoformat(run[5:13])
    folder = Path("artifacts/runs") / run
    with redirect_stdout(sys.stderr):
        verify(Path.cwd())
        folder.mkdir(parents=True, exist_ok=False)
        report = dict(run_id=run, **evaluate(*load_inputs()))
        payload = json.dumps(report, default=str, allow_nan=False)
        (folder / "report.json").write_text(payload, encoding="utf8")
    print(payload)


if __name__ == "__main__":
    main()
