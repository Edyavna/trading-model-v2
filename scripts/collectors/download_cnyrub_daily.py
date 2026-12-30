"""CETS CNYRUB_TOM daily trading history."""
import math
from datetime import datetime

import polars as pl

if __package__:
    from . import dev_snapshot as dev
else:
    import dev_snapshot as dev

START = "2021-01-01"
PATH = "history/engines/currency/markets/selt/boards/CETS/securities/CNYRUB_TOM.json"
FIELDS = "boardid secid tradedate open high low close waprice numtrades".split()


def history(get, end):
    dev.bounds(START, end)
    rows = dev.paged(get, PATH, {"from": START, "till": end}, "history")
    seen = set()
    for r in rows:
        day = r["tradedate"]
        dev.bounds(day, day, START, end)
        if r["boardid"] != "CETS" or r["secid"] != "CNYRUB_TOM" or day in seen:
            raise ValueError("Unexpected CETS identity")
        seen.add(day)
        for k in FIELDS[3:]:
            value = r[k]
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"Invalid {k} on {day}")
    return pl.DataFrame(rows, infer_schema_length=None).select(FIELDS).sort("tradedate")


def combine(prices, rows):
    seen = set()
    daily = {}
    for row in rows:
        day = row["tradedate"]
        dev.bounds(day, day)
        key = (day, row["tradetime"])
        if key in seen or row["secid"] != "CNYRUB_TOM":
            raise ValueError("Invalid FX observation")
        seen.add(key)
        datetime.strptime(row["tradetime"], "%H:%M:%S")
        stamp = row["systime"]
        if stamp is not None:
            datetime.fromisoformat(stamp)
        record = daily.setdefault(day, dict(tradedate=day, value_rub=0, fx_volume=0,
                                             fx_trades=0, fx_intervals=0, max_systime=None))
        for field, column in (("val", "value_rub"), ("vol", "fx_volume"), ("trades", "fx_trades")):
            value = row[field]
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                raise ValueError("Invalid FX totals")
            record[column] += value
        record["fx_intervals"] += 1
        if stamp and stamp > (record["max_systime"] or ""):
            record["max_systime"] = stamp
    if not daily:
        raise ValueError("Empty FX source")
    totals = pl.DataFrame(list(daily.values()), infer_schema_length=None)
    return prices.join(totals, on="tradedate", how="left", validate="1:1").sort("tradedate")


def main(argv=None):
    end = dev.options(argv, START)
    with dev.connection(False) as get:
        prices = history(get, end)
    rows = []
    with dev.connection(True) as get:
        for year in range(2021, int(end[:4]) + 1):
            lo, hi = f"{year}-01-01", min(end, f"{year}-12-31")
            batch = dev.paged(get, "datashop/algopack/fx/tradestats/CNYRUB_TOM.json",
                              {"from": lo, "till": hi}, "data")
            if any(not lo <= r["tradedate"] <= hi for r in batch):
                raise ValueError("Outside requested FX interval")
            rows.extend(batch)
            print(year, len(batch), flush=True)
    dev.publish(combine(prices, rows), dev.OUT / "cnyrub_daily.parquet")


if __name__ == "__main__":
    main()
