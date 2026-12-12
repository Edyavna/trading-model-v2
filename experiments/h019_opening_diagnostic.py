"""Paired H-019 diagnostic on the frozen development calendar."""
import hashlib
import json
from collections import defaultdict
from datetime import datetime
from functools import reduce
from math import ceil, floor, gcd
from pathlib import Path

import numpy as np
import polars as pl

from trading_model.execution import ExecutionConfig, ExecutionModel
from trading_model.types import MOSCOW, Bar, Instrument

ROOT = Path("data/processed")
CAPITAL = 1_000_000
REPORT_DIR = Path("artifacts/diagnostics/h019-opening-diagnostic")


def load(name):
    return pl.read_parquet(ROOT / f"{name}.parquet")


def prepare():
    index = load("indices_daily").filter(pl.col("secid") == "MCFTR").sort("tradedate")
    days = index["tradedate"].to_list()
    start = days.index("2022-08-26")
    dates = days[start:]
    scheduled = days[start::10]
    signals = {day: days[days.index(day) - 1] for day in scheduled}
    lookbacks = {day: days[days.index(day) - 61] for day in scheduled}
    snapshots = defaultdict(list)
    for row in load("universe_pit").iter_rows(named=True):
        snapshots[row["effective_date"]].append(row)
    raw = {(s, d): (c, v) for s, d, c, v in
           load("stocks_daily").select("secid", "tradedate", "close", "value").iter_rows()}
    adjusted = {(s, d): c for s, d, c in
                load("stocks_daily_adjusted").select("secid", "tradedate", "close").iter_rows()}
    actions = json.loads(Path("configs/equity_action_evidence.json").read_text(encoding="utf-8"))
    splits = {(row["secid"], row["date"]): row["new_per_old"] for row in actions["splits"]}
    ranks = {}
    for day, signal in signals.items():
        snapshot = snapshots[max(date for date in snapshots if date <= signal)]
        scores = []
        for row in snapshot:
            ticker = row["secid"]
            recent = adjusted.get((ticker, signal)) or 0
            old = adjusted.get((ticker, lookbacks[day])) or 0
            if row["asof"] <= signal and recent > 0 and old > 0:
                scores.append((1 - recent / old, ticker))
        ranks[day] = [ticker for _, ticker in sorted(scores)]
    tickers = sorted({ticker for ranking in ranks.values() for ticker in ranking})
    minutes = {}
    needed = set(scheduled) | set(signals.values())
    for year in sorted({day[:4] for day in needed}):
        for ticker in tickers:
            path = ROOT / "bars_1m" / year / f"{ticker}.parquet"
            if not path.exists():
                continue
            rows = (
                pl.scan_parquet(path)
                .with_columns(pl.col("session_date").cast(pl.String).alias("day"))
                .filter(pl.col("day").is_in(needed), ~pl.col("is_synthesized"),
                        pl.col("volume_shares") > 0,
                        pl.col("session_phase").is_in(["main", "open_auction"]))
                .select("day", "ts_utc", "session_phase", "open", "volume_shares")
                .sort("ts_utc").collect()
            )
            for (day,), group in rows.group_by("day"):
                sizes = group.filter(pl.col("session_phase") == "main")["volume_shares"]
                minutes[ticker, day] = group["open"][0], reduce(gcd, sizes, 0)
    return dates, signals, ranks, raw, adjusted, minutes, splits, index["close"][-1] / index["open"][start]


def simulate(inputs, candidate, stress=False, unit_lot=False):
    dates, signals, ranks, raw, adjusted, minutes, splits, _ = inputs
    model = ExecutionModel(ExecutionConfig(
        commission_bps=6 if stress else 4, fixed_half_spread_bps=16 if stress else 8))
    positions = {}
    marks = {}
    cash = CAPITAL
    turnover = commission = spread = 0.
    skips = defaultdict(int)
    skip_rub = defaultdict(float)
    timeline = []
    fills = skipped_rebalances = 0
    for day in dates:
        if day in signals:
            signal = signals[day]
            ranking = ranks[day]
            selected = set(ranking[:ceil(len(ranking) / 5)] if candidate else ranking)
            weight = (cash + sum(qty * marks[ticker] for ticker, qty in positions.items()))
            weight /= max(len(selected), 1)
            orders = []
            fills_before = fills
            timestamp = datetime.fromisoformat(day).replace(hour=10, tzinfo=MOSCOW)
            decision = datetime.fromisoformat(signal).replace(hour=23, minute=59, tzinfo=MOSCOW)
            for ticker in sorted(selected | positions.keys()):
                prev = raw.get((ticker, signal))
                prior_adjusted = adjusted.get((ticker, signal))
                prior = minutes.get((ticker, signal))
                today = minutes.get((ticker, day))
                estimate = weight if ticker in selected else positions[ticker] * marks[ticker]
                if not prev or not prev[0] or not prior_adjusted or not prior or not prior[1] or not today:
                    skips["missing_market_input"] += 1
                    skip_rub["missing_market_input"] += estimate
                    continue
                lot = 1 if unit_lot else prior[1]
                split = splits.get((ticker, day), 1)
                factor = prior_adjusted / prev[0] * split
                current = positions.get(ticker, 0.) * factor
                target = floor(weight * split / prev[0] / lot) * lot if ticker in selected else 0
                delta = target - current
                lots = floor(abs(delta) / lot + 1e-9)
                if lots:
                    orders.append((delta > 0, ticker, lots * lot, lot, factor, today[0], prev[1]))
            for buying, ticker, requested, lot, factor, opening, liquidity in sorted(orders):
                qty = requested
                if buying:
                    cfg = model.config
                    all_in = opening * (1 + cfg.fixed_half_spread_bps / 10_000)
                    all_in *= 1 + cfg.commission_bps / 10_000
                    qty = min(qty, floor(max(0., cash) / all_in / lot) * lot)
                bar = Bar(ticker, timestamp, timestamp.replace(hour=11),
                          opening, opening, opening, opening, 0, 0.)
                fill = model.market(bar, Instrument(lot), qty if buying else -qty, decision,
                                    opening_turnover_rub=liquidity or 0.)
                executed = abs(fill.qty) if fill else 0
                for reason, unfilled in (("cash_limit", requested - qty),
                                        ("participation_limit", qty - executed)):
                    if unfilled:
                        skips[reason] += 1
                        skip_rub[reason] += unfilled * opening
                if fill:
                    if fill.qty % lot or abs(fill.qty) > qty:
                        raise AssertionError("Fill exceeds requested quantity or breaks lot size")
                    cash -= fill.qty * fill.price + fill.commission
                    positions[ticker] = positions.get(ticker, 0.) + fill.qty / factor
                    if positions[ticker] < -1e-10:
                        raise AssertionError("Sale exceeds position")
                    if abs(positions[ticker]) < 1e-10:
                        del positions[ticker]
                    marks[ticker] = opening * factor
                    turnover += fill.notional
                    commission += fill.commission
                    spread += executed * abs(fill.price - opening)
                    fills += 1
            skipped_rebalances += fills == fills_before
        for ticker in positions:
            closing = adjusted.get((ticker, day))
            if closing and closing > 0:
                marks[ticker] = closing
        timeline.append(cash + sum(qty * marks[ticker] for ticker, qty in positions.items()))
        if cash < -1e-6:
            raise AssertionError("Invalid portfolio state")
    return np.array(timeline), dict(fills=fills, no_fill_rebalances=skipped_rebalances,
                                    turnover_rub=turnover, commission_rub=commission,
                                    spread_rub=spread, skips=dict(skips), skip_rub=dict(skip_rub),
                                    ending_positions=len(positions))


def compare(inputs, stress=False, unit_lot=False):
    candidate, candidate_stats = simulate(inputs, True, stress, unit_lot)
    control, control_stats = simulate(inputs, False, stress, unit_lot)
    dates = np.array(inputs[0])
    years = np.array([day[:4] for day in dates])
    returns = np.diff(np.log(np.column_stack((candidate, control))), axis=0,
                      prepend=np.log([[CAPITAL, CAPITAL]]))
    totals = np.expm1(returns.sum(axis=0))
    annual = {year: np.expm1(returns[years == year].sum(axis=0)).tolist()
              for year in sorted(set(years))}
    without = np.expm1(returns[years != "2023"].sum(axis=0))
    intervals = {block: paired_bootstrap_interval(returns, block=block)
                 for block in (10, 20, 40)}
    worst_days = {name: {"date": str(dates[index]), "return": float(np.expm1(returns[index, column]))}
                  for column, name in enumerate(("candidate", "control"))
                  for index in [int(np.argmin(returns[:, column]))]}
    return dict(candidate_return=totals[0], control_return=totals[1], worst_days=worst_days,
                difference=totals[0] - totals[1], interval=intervals[20],
                intervals_by_block=intervals,
                annual=annual, without_2023=without[0] - without[1],
                candidate=candidate_stats, control=control_stats)


def paired_bootstrap_interval(returns, *, seed=19, repetitions=10_000, block=20):
    """Return a paired stationary-bootstrap interval for candidate minus control."""
    rng = np.random.default_rng(seed)
    n = len(returns)
    positions = rng.integers(n, size=repetitions)
    totals = np.zeros((repetitions, 2))
    for _ in range(n):
        totals += returns[positions]
        reset = rng.random(repetitions) < 1 / block
        positions = (positions + 1) % n
        positions[reset] = rng.integers(n, size=int(reset.sum()))
    differences = np.exp(totals[:, 0]) - np.exp(totals[:, 1])
    return np.quantile(differences, [.025, .975]).tolist()


def write_report(result):
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    files = {}
    for name in ("stocks_daily.parquet", "stocks_daily_adjusted.parquet",
                 "universe_pit.parquet", "indices_daily.parquet"):
        digest = hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
        files[name] = digest
    result["protocol"] = {
        "run_id": "h019-opening-diagnostic-20261212",
        "capital_rub": CAPITAL,
        "rebalance_step_sessions": 10,
        "signal_lookback_sessions": 60,
        "bootstrap_seed": 19,
        "bootstrap_repetitions": 10_000,
        "bootstrap_block_sessions": 20,
        "lot_source": "previous_main_session_volume_gcd",
        "data_hashes": files,
        "status": "diagnostic_only",
    }
    REPORT_DIR.joinpath("report.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


if __name__ == "__main__":
    inputs = prepare()
    result = dict(sessions=len(inputs[0]), rebalances=len(inputs[1]),
                          mcftr=inputs[-1] - 1, base=compare(inputs),
                          stress=compare(inputs, stress=True),
                          unit_lot=compare(inputs, unit_lot=True))
    print(json.dumps(write_report(result), ensure_ascii=False, indent=2))
