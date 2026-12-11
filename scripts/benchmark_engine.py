"""Measure the development engine over the historical PIT universe."""
import argparse
import json
from datetime import date
from time import perf_counter

import polars as pl

from trading_model.data_view import PROCESSED, load_dev
from trading_model.engine import BacktestEngine, EngineConfig
from trading_model.types import Instrument


class CashControl:
    def on_bar(self, ctx):
        return []


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--minutes", type=int, choices=(1, 5, 15, 60), required=True)
    args = parser.parse_args()
    start, end = date(2022, 3, 24), date(2025, 12, 31)
    pit = pl.read_parquet(PROCESSED / "universe_pit_top50.parquet").filter(
        pl.col("liquidity_rank") <= 40, pl.col("effective_date") <= str(end))
    active = pit.filter(
        (pl.col("effective_date") >= str(start))
        | (pl.col("effective_date") == pit.filter(
            pl.col("effective_date") < str(start))["effective_date"].max()))
    tickers = active["secid"].unique().sort().to_list()
    before = perf_counter()
    dataset = load_dev(start, end, tickers, minutes=args.minutes)
    loaded = perf_counter()
    result = BacktestEngine(EngineConfig(), {key: Instrument(1) for key in tickers}).run(CashControl(), dataset)
    done = perf_counter()
    print(json.dumps(dict(start=str(start), end=str(end), minutes=args.minutes,
                          strategy="cash_control", union_tickers=len(tickers), bars=len(dataset.bars),
                          simulated_steps=len(result.equity), load_seconds=round(loaded-before, 3),
                          simulation_seconds=round(done-loaded, 3), total_seconds=round(done-before, 3))))


if __name__ == "__main__":
    main()
