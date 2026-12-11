"""Load date-bounded daily MOEX data. This program only produces development data."""
import argparse
import json
import ssl
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen

import polars as pl

ROOT = Path(__file__).resolve().parents[2]
START, END = "2021-01-01", "2025-12-31"
BASE = "https://iss.moex.com/iss"
INDEXES = ("IMOEX", "RUSFAR", "RGBI", "IMOEX2", "MCFTR", "MOEXOG", "MOEXFN",
           "MOEXMM", "MOEXCN", "MOEXIT", "MOEXEU", "MOEXTL", "MOEXCH", "MOEXRE")
FUT_ROOTS = {"BR", "GD", "Si", "USDRUBF", "GLDRUB", "MIX", "MX", "IMOEXF",
             "SR", "GZ", "LK", "RN", "YD", "GM", "VB", "NV", "MN", "PL", "TN"}


def context(certificate):
    ctx = ssl.create_default_context()
    if certificate:
        raw = certificate.read_bytes()
        pem = raw.decode("ascii") if raw.startswith(b"-----") else ssl.DER_cert_to_PEM_cert(raw)
        ctx.load_verify_locations(cadata=pem)
    return ctx


def fetch(ctx, path, table="history", **params):
    for bound in ("date", "from", "till"):
        if bound in params and not START <= params[bound] <= END:
            raise ValueError(f"Outside the permitted download period: {params[bound]}")
    if "date" not in params and not {"from", "till"} <= params.keys():
        raise ValueError("A trading date or explicit lower and upper bounds are required")
    offset = 0
    rows = []
    while True:
        query = urlencode({"iss.meta": "off", "start": offset, **params})
        for attempt in range(4):
            try:
                with urlopen(f"{BASE}/{path}.json?{query}", context=ctx, timeout=30) as reply:
                    payload = json.load(reply)
                break
            except (OSError, ValueError):
                if attempt == 3:
                    raise
                time.sleep(2**attempt)
        block = payload[table]
        for values in block["data"]:
            row = {k.lower(): v for k, v in zip(block["columns"], values, strict=True)}
            day = row.get("tradedate", params.get("date"))
            if not isinstance(day, str) or not params.get("from", START) <= day <= params.get("till", END):
                raise ValueError(f"Out-of-range response for {path}: {day}")
            if "date" in params and day != params["date"]:
                raise ValueError(f"Unexpected trading date in {path}: {day}")
            rows.append(row)
        cursor = payload.get(f"{table}.cursor", {}).get("data", [])
        if cursor:
            index, total, page_size = cursor[0][:3]
            if index != offset or page_size <= 0 or (index < total and not block["data"]):
                raise ValueError(f"Invalid pagination for {path}")
            offset = index + page_size
            if offset >= total:
                return rows
        elif table != "history" or len(block["data"]) == 0:
            return rows
        else:
            raise ValueError(f"Missing history cursor for {path}")


def unique_daily(rows, keys):
    df = pl.DataFrame(rows, infer_schema_length=None)
    if df.is_empty():
        raise ValueError("A required table is empty")
    if df.select(pl.struct(keys).is_duplicated().any()).item():
        raise ValueError(f"Duplicate daily keys: {keys}")
    return df.sort(keys)


def build_universe(stocks, sessions, size=40):
    """Freeze each month's eligibility from exactly 60 prior exchange sessions."""
    daily = stocks.filter(pl.col("close").is_not_null() & (pl.col("value") > 0))
    memberships = []
    for pos, session in enumerate(sessions):
        if pos < 60 or sessions[pos - 1][:7] == session[:7]:
            continue
        past = sessions[pos - 60:pos]
        eligible = (
            daily.filter(pl.col("tradedate").is_in(past))
            .group_by("secid")
            .agg(pl.len().alias("active"), pl.col("value").median().alias("median_value_60d"),
                 pl.col("numtrades").median().alias("median_trades_60d"))
            .filter(pl.col("active") >= 57)
            .sort(["median_value_60d", "secid"], descending=[True, False])
            .head(size)
            .with_row_index("liquidity_rank", offset=1)
            .with_columns(pl.lit(session).alias("effective_date"), pl.lit(past[-1]).alias("asof"),
                          (pl.col("active") / 60).alias("active_days_ratio"))
        )
        memberships.append(eligible)
    if not memberships:
        raise ValueError("Insufficient calendar history for a monthly universe")
    return pl.concat(memberships)


def save(frame, name):
    out = ROOT / "data" / "processed"
    out.mkdir(parents=True, exist_ok=True)
    target = out / f"{name}.parquet"
    pending = target.with_suffix(".tmp")
    frame.write_parquet(pending, compression="zstd")
    pending.replace(target)
    print(f"{name}: {frame.height:,} rows", flush=True)


def collect(ctx, workers):
    prefix = "history/engines/stock/markets"
    ranges = {"from": START, "till": END}
    index_rows = [
        row for ticker in INDEXES
        for row in fetch(ctx, f"{prefix}/index/securities/{ticker}", **ranges,
                         **{"history.columns": "BOARDID,SECID,TRADEDATE,OPEN,CLOSE,TRADINGSESSION"})
    ]
    cash = [r for r in index_rows if r["close"] is not None and r["tradingsession"] in (None, 3, "3")]
    indexes = unique_daily(cash, ["tradedate", "secid"])
    dates = indexes.filter(pl.col("secid") == "IMOEX")["tradedate"].to_list()
    save(indexes, "indices_daily")
    save(indexes.filter(pl.col("secid") == "RUSFAR"), "risk_free_daily")

    cache = ROOT / "data" / "cache" / "iss_daily"
    cache.mkdir(parents=True, exist_ok=True)

    def cached(key, path, day, **params):
        filename = cache / f"{key}-{day}.json"
        if filename.exists():
            return json.loads(filename.read_text(encoding="utf-8"))
        rows = fetch(ctx, path, date=day, **params)
        pending = filename.with_suffix(".tmp")
        pending.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        pending.replace(filename)
        return rows

    def stock_session(day):
        rows = cached("stocks", f"{prefix}/shares/boards/TQBR/securities", day,
                      **{"history.columns": "SECID,TRADEDATE,OPEN,CLOSE,VOLUME,VALUE,NUMTRADES,TRADINGSESSION"})
        return [r for r in rows if r["tradingsession"] in (None, 3, "3")]

    def sector_snapshot(task):
        ticker, day = task
        rows = cached(ticker, f"statistics/engines/stock/markets/index/analytics/{ticker}",
                      day, table="analytics")
        return [dict(indexid=ticker, tradedate=day, secid=r["ticker"], weight=r["weight"])
                for r in rows if r["tradedate"] == day]

    def gather(fn, jobs, label):
        rows = []
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for i, batch in enumerate(pool.map(fn, jobs), 1):
                rows.extend(batch)
                if i % 100 == 0:
                    print(f"{label}: {i}/{len(jobs)}", flush=True)
        return rows

    stocks = unique_daily(gather(stock_session, dates, "stocks"), ["tradedate", "secid"])
    universe = build_universe(stocks, dates)
    save(stocks, "stocks_daily")
    save(universe, "universe_pit")
    snapshots = sorted(universe["asof"].unique().to_list())
    tasks = [(ticker, day) for day in snapshots for ticker in ("IMOEX", *INDEXES[5:])]
    save(unique_daily(gather(sector_snapshot, tasks, "sectors"), ["tradedate", "indexid", "secid"]),
         "sector_membership")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ca-file", type=Path)
    parser.add_argument("--workers", type=int, default=6, choices=range(1, 9))
    args = parser.parse_args()
    collect(context(args.ca_file), args.workers)


if __name__ == "__main__":
    main()
