"""Build ruble commodity proxies and an explicitly incomplete FORTS inventory."""
import argparse
from itertools import accumulate
from operator import mul
from pathlib import Path

import polars as pl

ROOT = Path(__file__).resolve().parents[2] / "data" / "processed"


def chain(frame, label, pattern):
    """Lag the contract choice; use same-contract returns across roll boundaries."""
    subset = frame.filter(pl.col("secid").str.contains(pattern))
    by_day = {
        day: {row["secid"]: (row["close"], row["volume"] or 0) for row in rows.iter_rows(named=True)
              if row["close"] is not None and row["close"] > 0}
        for (day,), rows in subset.group_by("tradedate")
    }
    prev = {}
    output = []
    for day in sorted(by_day):
        cur = by_day[day]
        if prev:
            contract = min(prev, key=lambda ticker: (-prev[ticker][1], ticker))
            ratio = cur[contract][0] / prev[contract][0] if contract in cur else None
            if prev[contract][1] > 0:
                output.append({"tradedate": day, label: ratio, f"{label}_contract": contract})
        prev = cur
    if not output:
        return pl.DataFrame(schema={"tradedate": pl.String, label: pl.Float64,
                                    f"{label}_contract": pl.String})
    return pl.DataFrame(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--commodities-only", action="store_true")
    args = parser.parse_args()
    forts = pl.read_parquet(ROOT / "forts_daily.parquet")
    if forts.filter(pl.col("tradedate").is_null() | (pl.col("tradedate") > "2025-12-31")).height:
        raise ValueError("Unexpected date in FORTS")
    if not args.commodities_only:
        build_contract_inventory(forts)
    build_commodities(forts)


def build_contract_inventory(forts):
    contracts = (
        forts.group_by("secid", "assetcode")
        .agg(pl.col("tradedate").min().alias("first_observed"),
             pl.col("tradedate").max().alias("last_observed"),
             pl.col("swaprate").count().alias("funding_observations"))
        .with_columns(pl.lit(None, dtype=pl.Date).alias("expiry_date"),
                      pl.lit(None, dtype=pl.Float64).alias("minstep"),
                      pl.lit(None, dtype=pl.Float64).alias("stepprice"),
                      pl.lit(None, dtype=pl.Float64).alias("initial_margin"),
                      pl.lit("missing_historical_specification").alias("spec_status"))
        .sort("assetcode", "secid")
    )
    contracts.write_parquet(ROOT / "forts_contracts.parquet", compression="zstd")
    print(f"FORTS inventory: {contracts.height} observed contracts; specification fields are missing")


def compound_proxy(values):
    index = list(accumulate((value if value is not None else 1. for value in values),
                            mul, initial=100.))
    return [level if value is not None else None
            for value, level in zip(values, index[1:], strict=True)]


def build_commodities(forts):
    br = chain(forts, "br", r"^BR[FGHJKMNQUVXZ][0-9]+$")
    usd = chain(forts, "usd", r"^Si[FGHJKMNQUVXZ][0-9]+$")
    gold = chain(forts, "gold", r"^GL[FGHJKMNQUVXZ][0-9]+$")
    macro = (br.join(usd, on="tradedate", how="full", coalesce=True)
             .join(gold, on="tradedate", how="full", coalesce=True)
             .sort("tradedate")
             .with_columns((pl.col("br") * pl.col("usd")).alias("brent_rub_gross_proxy"),
                           pl.col("gold").alias("gold_rub_gross_proxy")))
    # Preserve missing observations instead of filling roll gaps with flat returns.
    for name in ("brent_rub_gross_proxy", "gold_rub_gross_proxy"):
        macro = macro.with_columns(pl.Series(name.replace("gross", "index"), compound_proxy(macro[name].to_list())))
    macro.write_parquet(ROOT / "commodities_rub_daily.parquet", compression="zstd")
    print(f"Commodity proxies: {macro.height} dates (BR x Si and ruble gold futures)")


if __name__ == "__main__":
    main()
