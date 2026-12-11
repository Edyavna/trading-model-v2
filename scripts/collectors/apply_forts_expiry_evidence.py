"""Populate observed contracts only from archived MOEX expiry evidence."""
import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import polars as pl
from build_forts_tables import main as build_forts_tables
from download_forts_daily import COLUMNS, PATH
from download_moex_daily_universe import context, fetch, save, unique_daily
from download_public_dividends import DATA, ROOT


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fill-history", action="store_true")
    parser.add_argument("--ca-file", type=Path)
    args = parser.parse_args()
    evidence = ROOT / "configs" / "forts_expiry_evidence.json"
    values = json.loads(evidence.read_text(encoding="utf-8"))
    if any(not "2021-01-01" <= row["last_trade_date"] <= row["expiry_date"] <= "2025-12-31"
           for row in values):
        raise ValueError("Invalid archival contract dates")
    if args.fill_history:
        daily = pl.read_parquet(DATA / "forts_daily.parquet")
        existing = set(daily["secid"].unique().to_list())
        ctx = context(args.ca_file)

        def fetch_one(row):
            return fetch(ctx, f"{PATH}/{row['secid']}", **{
                "from": "2021-01-01", "till": row["last_trade_date"], "history.columns": COLUMNS,
            })

        jobs = [row for row in values if row["secid"] not in existing]
        with ThreadPoolExecutor(max_workers=6) as pool:
            additional = [x for batch in pool.map(fetch_one, jobs) for x in batch]
        if additional:
            full = unique_daily(daily.to_dicts() + additional, ["tradedate", "secid"])
            save(full, "forts_daily")
            build_forts_tables()
        print(f"Backfilled {len(additional)} historical FORTS rows")
    obs = pl.read_parquet(DATA / "forts_contracts.parquet").drop(
        "expiry_date", "last_trade_date", "source", strict=False)
    updated = (obs.join(pl.DataFrame(values), on="secid", how="left", validate="1:1")
               .with_columns(pl.col("last_trade_date", "expiry_date").str.to_date(),
                             pl.when(pl.col("expiry_date").is_not_null()).then(pl.lit("expiry_verified"))
                             .otherwise(pl.lit("missing_historical_specification")).alias("spec_status")))
    updated.write_parquet(DATA / "forts_contracts.parquet", compression="zstd")
    print(f"FORTS verified expiries: {updated['expiry_date'].count()}/{updated.height}")


if __name__ == "__main__":
    main()
