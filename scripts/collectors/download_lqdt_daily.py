"""Collect the daily TQTF history of VTBM/LQDT for the development period."""
import argparse
from pathlib import Path

import polars as pl
from download_moex_daily_universe import END, START, context, fetch, save


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ca-file", type=Path)
    args = parser.parse_args()
    ctx = context(args.ca_file)
    rows = []
    for ticker, first, last in (
        ("VTBM", START, "2022-07-21"),
        ("LQDT", "2022-07-22", END),
    ):
        part = fetch(ctx, f"history/engines/stock/markets/shares/boards/TQTF/securities/{ticker}",
                     **{"from": first, "till": last,
                        "history.columns": "SECID,BOARDID,TRADEDATE,CLOSE,VOLUME"})
        if not part or any(row["secid"] != ticker or row["boardid"] != "TQTF" for row in part):
            raise ValueError(f"Unexpected TQTF history for {ticker}")
        rows.extend(part)
    frame = pl.DataFrame(rows).rename({"secid": "source_secid"}).with_columns(secid=pl.lit("LQDT"))
    if frame["tradedate"].n_unique() != frame.height or frame.filter(
        ((pl.col("volume") > 0) & pl.col("close").is_null()) | (pl.col("close") <= 0)
    ).height:
        raise ValueError("Duplicate dates or invalid closing prices in LQDT history")
    save(frame.sort("tradedate"), "lqdt_daily")


if __name__ == "__main__":
    main()
