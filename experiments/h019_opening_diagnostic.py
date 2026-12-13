"""Run an isolated H-019 opening-input and ledger diagnostic on one Dev session."""
import argparse
import json
from collections import defaultdict
from datetime import date, datetime, time
from functools import reduce
from math import ceil, floor, gcd
from pathlib import Path

import numpy as np
import polars as pl

from trading_model.accounting import AccountingConfig
from trading_model.allocator import AllocationConfig
from trading_model.data_view import Dataset, _safe_parquet
from trading_model.engine import BacktestEngine, EngineConfig, TargetRebalance
from trading_model.execution import ExecutionConfig
from trading_model.metrics import daily_rows, paired_bootstrap_interval
from trading_model.opening import MAX_PRICE_RATIO, checked_opening_bars
from trading_model.types import MOSCOW, Instrument, Universe

ROOT = Path("data/processed")
CAPITAL = 1_000_000
FIRST_SESSION = "2022-08-26"
LAST_SESSION = "2025-12-30"


def load_daily(name):
    return _safe_parquet(ROOT / f"{name}.parquet").collect()


def prepare(session):
    day = session.isoformat()
    if not FIRST_SESSION <= day <= LAST_SESSION:
        raise ValueError("H-019 diagnostic requires a session inside its frozen Dev window")
    calendar = (load_daily("indices_daily").filter(pl.col("secid") == "MCFTR")
                .sort("tradedate")["tradedate"].to_list())
    if day not in calendar[calendar.index(FIRST_SESSION)::10]:
        raise ValueError("H-019 diagnostic requires a scheduled rebalance session")
    index = calendar.index(day)
    signal, lookback = calendar[index - 1], calendar[index - 61]
    signal_ts = datetime.combine(date.fromisoformat(signal), time(23, 59), MOSCOW)
    snapshots = load_daily("universe_pit").filter(
        pl.col("effective_date") <= signal, pl.col("asof") <= signal)
    snapshot = snapshots.filter(pl.col("effective_date") == snapshots["effective_date"].max())
    tickers = snapshot["secid"].to_list()
    adjusted = (load_daily("stocks_daily_adjusted")
                .filter(pl.col("secid").is_in(tickers), pl.col("tradedate").is_in([signal, lookback])))
    closes = {(ticker, at): close for ticker, at, close in
              adjusted.select("secid", "tradedate", "close").iter_rows()}
    ranks = []
    for ticker in tickers:
        recent, old = closes.get((ticker, signal)), closes.get((ticker, lookback))
        if recent and old and recent > 0 and old > 0:
            ranks.append((1 - recent / old, ticker))
    ranking = [ticker for _, ticker in sorted(ranks)]
    raw = load_daily("stocks_daily").filter(
        pl.col("tradedate") == signal, pl.col("secid").is_in(ranking))
    references = dict(raw.select("secid", "close").iter_rows())

    minutes = []
    proxy_lots = {}
    for ticker in ranking:
        for year in sorted({signal[:4], day[:4]}):
            path = ROOT / "bars_1m" / year / f"{ticker}.parquet"
            if not path.is_file():
                continue
            rows = (_safe_parquet(path).with_columns(pl.col("session_date").cast(pl.String).alias("day"))
                    .filter(pl.col("day").is_in([day, signal])).collect())
            if year == signal[:4]:
                sizes = rows.filter(pl.col("day") == signal, ~pl.col("is_synthesized"),
                                    pl.col("session_phase") == "main",
                                    pl.col("volume_shares") > 0)["volume_shares"]
                proxy_lots[ticker] = reduce(gcd, sizes, 0)
            minutes.append(rows.filter(pl.col("day") == day))
    if not minutes:
        raise ValueError("No opening-minute inputs for this session")
    bars, rejected = checked_opening_bars(pl.concat(minutes), references)
    if not bars:
        raise ValueError(f"No compatible opening prices for {day}: {rejected}")
    return signal_ts, ranking, references, proxy_lots, bars, rejected


def run_side(inputs, selected, lots, stress):
    signal_ts, ranking, references, _, bars, _ = inputs
    by_end = defaultdict(dict)
    specs = {}
    weight = CAPITAL / max(len(selected), 1)
    for bar in bars:
        ticker = bar.secid
        lot = lots.get(ticker, 0)
        if ticker in selected and lot:
            specs[ticker] = Instrument(lot)
            by_end[bar.end][ticker] = floor(weight / references[ticker] / lot) * lot
    # Retain identical valuation timestamps on both sides, including cash-only cases.
    dataset = Dataset(tuple(bars), (Universe(signal_ts.date(), signal_ts, tuple(ranking)),))
    config = EngineConfig(
        accounting=AccountingConfig(target_aum_rub=CAPITAL, dividend_tax=0., apply_income_tax=False),
        allocation=AllocationConfig(max_sector_exposure=1.),
        execution=ExecutionConfig(commission_bps=6 if stress else 4,
                                  fixed_half_spread_bps=16 if stress else 8, impact_coeff=0.),
    )
    rebalances = {ts: TargetRebalance(signal_ts, quantities) for ts, quantities in by_end.items()}
    result = BacktestEngine(config, specs).run_target_rebalances(dataset, rebalances)
    returns = np.asarray([row["equity"] for row in daily_rows(result)]) / CAPITAL - 1
    marks = {bar.secid: bar for bar in bars}
    fills = [{"ticker": fill.secid, "bar_start": marks[fill.secid].start.isoformat(),
              "bar_end": fill.ts.isoformat(), "quantity": fill.qty, "price": fill.price}
             for _, fill, _ in result.fills]
    return returns, {"fills": fills, "ending_positions": result.unresolved, "counters": result.counters}


def diagnostic(session):
    inputs = prepare(session)
    _, ranking, _, proxy_lots, bars, rejected = inputs
    selected = set(ranking[:ceil(len(ranking) / 5)])
    result = {"session": session.isoformat(), "status": "isolated_completed_minute_diagnostic",
              "economic_replay": "blocked_by_opening_execution_and_corporate_actions",
              "max_price_ratio": MAX_PRICE_RATIO, "price_unit_rejections": rejected,
              "missing_opening_minutes": sorted(set(ranking) - set(rejected) - {bar.secid for bar in bars}),
              "missing_previous_session_lot_proxy": sorted(t for t in ranking if not proxy_lots.get(t))}
    for label, lots, stress in (("estimated_lots", proxy_lots, False),
                                ("estimated_lots_stress", proxy_lots, True),
                                ("unit_lot", dict.fromkeys(ranking, 1), False)):
        candidate, candidate_details = run_side(inputs, selected, lots, stress)
        control, control_details = run_side(inputs, set(ranking), lots, stress)
        result[label] = {"candidate": candidate_details, "control": control_details,
                         "paired_interval": paired_bootstrap_interval(candidate, control)}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session", type=date.fromisoformat, default=date.fromisoformat(FIRST_SESSION))
    args = parser.parse_args()
    print(json.dumps(diagnostic(args.session), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
