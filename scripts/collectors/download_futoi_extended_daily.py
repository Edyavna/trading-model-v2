"""Dev FUTOI, last observation of each group by trading day."""
import calendar
from datetime import datetime

import polars as pl

if __package__:
    from . import dev_snapshot as dev
else:
    import dev_snapshot as dev

TICKERS = ("GD", "CR", "IMOEXF", "CNYRUBF", "GLDRUBF")
FIELDS = ("sess_id seqnum tradedate tradetime ticker clgroup pos pos_long pos_short "
          "pos_long_num pos_short_num systime trade_session_date").split()


def eod(rows, ticker, lo, hi):
    dev.bounds(lo, hi, dev.START)
    if ticker not in TICKERS:
        raise ValueError("Unexpected ticker")
    result = {}
    for row in rows:
        day = row["tradedate"]
        dev.bounds(day, day, lo, hi)
        if row["ticker"] != ticker or row["clgroup"] not in {"FIZ", "YUR"}:
            raise ValueError("Invalid FUTOI identity")
        if not row.get("trade_session_date"):
            raise ValueError("Missing session date")
        dev.bounds(row["trade_session_date"], row["trade_session_date"], dev.START)
        datetime.strptime(row["tradetime"], "%H:%M:%S")
        if row["systime"] is not None:
            datetime.fromisoformat(row["systime"])
        key = (day, row["clgroup"])
        item = {k: row[k] for k in FIELDS}
        old = result.get(key)
        if old is None or old["tradetime"] < item["tradetime"]:
            result[key] = item
        elif old["tradetime"] == item["tradetime"] and old != item:
            raise ValueError("Conflicting EOD records")
    return list(result.values())


def fetch(get, ticker, lo, hi):
    dev.bounds(lo, hi, dev.START)
    if ticker not in TICKERS:
        raise ValueError("Unexpected ticker")
    obj = get(f"analyticalproducts/futoi/securities/{ticker}.json",
              {"from": lo, "till": hi, "latest": 1})
    rows = dev.records(obj, "futoi")
    if len(rows) >= 1000 or "futoi.cursor" in obj:
        raise ValueError("Check FUTOI response size")
    safe = []
    for row in rows:
        dev.bounds(row["tradedate"], row["tradedate"], lo, hi)
        session = row.get("trade_session_date")
        if session and dev.START <= session <= dev.LIMIT:
            safe.append(row)
    if len(safe) != len(rows):
        print(ticker, lo, hi, "excluded session dates", len(rows) - len(safe))
    return eod(safe, ticker, lo, hi)


def main(argv=None):
    end = dev.options(argv, dev.START)
    rows = []
    with dev.connection(True) as get:
        for ticker in TICKERS:
            for year in range(2022, int(end[:4]) + 1):
                for month in (1, 4, 7, 10):
                    lo = max(f"{year}-{month:02}-01", dev.START)
                    last = calendar.monthrange(year, month + 2)[1]
                    hi = min(end, f"{year}-{month + 2:02}-{last}")
                    if lo <= hi:
                        rows.extend(fetch(get, ticker, lo, hi))
            print(ticker, sum(r["ticker"] == ticker for r in rows), flush=True)
    schema = pl.read_parquet_schema(dev.OUT / "futoi_daily.parquet")
    if list(schema) != FIELDS:
        raise ValueError("Legacy schema changed")
    df = pl.DataFrame(rows, schema=schema).sort("ticker", "tradedate", "clgroup")
    if end == dev.LIMIT and set(df["ticker"]) != set(TICKERS):
        raise ValueError("Missing FUTOI series")
    dev.publish(df, dev.OUT / "futoi_extended_daily.parquet")


if __name__ == "__main__":
    main()
