"""Fetch only 2021–2025 TQBR candles and checkpoint complete ISS months."""
import argparse
import calendar
import json
import math
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import urlopen

import polars as pl
import pyarrow as pa
import pyarrow.parquet as pq
from download_moex_daily_universe import BASE, END, ROOT, START, build_universe, context

OUT = ROOT / "data" / "processed"
MOSCOW = timezone(timedelta(hours=3))  # Moscow used UTC+3 throughout 2021–2025.
SCHEMA = pa.schema([
    ("ts_utc", pa.timestamp("us", tz="UTC")), ("session_date", pa.date32()),
    ("session_phase", pa.dictionary(pa.int8(), pa.string())),
    ("secid", pa.dictionary(pa.int16(), pa.string())),
    ("entity_id", pa.dictionary(pa.int16(), pa.string())),
    *((name, pa.float64()) for name in ("open", "high", "low", "close")),
    ("volume_shares", pa.int64()), ("value_rub", pa.float64()), ("is_synthesized", pa.bool_()),
])


def universe():
    stocks = pl.read_parquet(OUT / "stocks_daily.parquet")
    sessions = stocks["tradedate"].unique().sort().cast(pl.String).to_list()
    if not sessions or not START <= sessions[0] <= sessions[-1] <= END:
        raise ValueError("Invalid daily input dates")
    pit = build_universe(stocks.with_columns(pl.col("tradedate").cast(pl.String)), sessions, size=50)
    daily = stocks.filter(pl.col("secid").is_in(pit["secid"].unique().to_list()))
    daily = daily.filter(pl.col("close").is_not_null() & (pl.col("value") > 0))
    return pit, daily


def phase(local):
    minute = local.hour * 60 + local.minute
    for start, end, label in ((410, 589, "morning"), (590, 599, "open_auction"),
                              (600, 1119, "main"), (1120, 1130, "close_auction"),
                              (1140, 1430, "evening")):
        if start <= minute <= end:
            return label
    return "other"


def request_json(url, ssl):
    for attempt in range(4):
        try:
            with urlopen(url, context=ssl, timeout=20) as response:
                return json.load(response)
        except HTTPError as error:
            if error.code not in {429, 500, 502, 503, 504} or attempt == 3:
                raise
        except (URLError, TimeoutError, ValueError):
            if attempt == 3:
                raise
        time.sleep(2**attempt)
    raise RuntimeError("Retry limit reached")


def month_rows(ssl, ticker, start, end):
    if not re.fullmatch(r"[A-Z0-9_]+", ticker) or not START <= start <= end <= END:
        raise ValueError("Invalid ticker or archive range")
    endpoint = f"{BASE}/engines/stock/markets/shares/boards/TQBR/securities/{ticker}/candles.json"
    offset = 0
    previous = None
    while True:
        params = urlencode({"from": start, "till": end, "interval": 1, "start": offset, "iss.meta": "off"})
        block = request_json(f"{endpoint}?{params}", ssl)["candles"]
        if not block["data"]:
            return
        for raw in block["data"]:
            candle = dict(zip(block["columns"], raw, strict=True))
            local = datetime.fromisoformat(candle["begin"])
            if (local.tzinfo is not None or local.second or local.microsecond
                    or not start <= local.date().isoformat() <= end
                    or previous is not None and local <= previous):
                raise ValueError(f"{ticker}: duplicate, unordered or out-of-range candle {local}")
            previous = local
            o, h, low, c = (candle[key] for key in ("open", "high", "low", "close"))
            volume, value = candle["volume"], candle["value"]
            if not (0 < low <= min(o, c) <= max(o, c) <= h and int(volume) == volume >= 0 and value >= 0 and math.isfinite(h) and math.isfinite(value)):
                raise ValueError(f"{ticker}: invalid values at {local}")
            yield dict(ts_utc=local.replace(tzinfo=MOSCOW), session_date=local.date(),
                       session_phase=phase(local), secid=ticker, entity_id=ticker,
                       open=o, high=h, low=low, close=c, volume_shares=int(volume),
                       value_rub=value, is_synthesized=False)
        offset += len(block["data"])


def write_table(table, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_suffix(".tmp")
    pq.write_table(table, pending, compression="zstd")
    pending.replace(path)


def checkpoint(ssl, ticker, month, expected_dates, entity):
    year, number = map(int, month.split("-"))
    target = OUT / "bars_1m_checkpoints" / month / f"{ticker}.parquet"
    if not target.is_file():
        last = calendar.monthrange(year, number)[1]
        rows = list(month_rows(ssl, ticker, f"{month}-01", f"{month}-{last:02d}"))
        if not rows:
            raise ValueError(f"{ticker} {month}: no candles despite daily trades")
        for row in rows:
            row["entity_id"] = entity
        write_table(pa.Table.from_pylist(rows, schema=SCHEMA), target)
    data = pq.read_table(target, columns=["session_date", "session_phase"])
    dates = data["session_date"].to_pylist()
    phases = data["session_phase"].to_pylist()
    present = {date.isoformat() for date in dates}
    return target, {
        "ticker": ticker, "month": month, "rows": data.num_rows,
        "expected_days": len(expected_dates), "missing_days": sorted(expected_dates - present),
        "main_minutes": sum(p == "main" and d.isoformat() in expected_dates
                            for d, p in zip(dates, phases, strict=True)),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ca-file", type=Path)
    parser.add_argument("--tickers", nargs="+")
    parser.add_argument("--months", nargs="+")
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()
    pit, daily = universe()
    if args.tickers and set(args.tickers) - set(pit["secid"]):
        parser.error("Requested ticker is outside the PIT Top-50 union")
    write_table(pit.to_arrow(), OUT / "universe_pit_top50.parquet")
    months = daily.with_columns(pl.col("tradedate").cast(pl.String).alias("day")).with_columns(
        pl.col("day").str.slice(0, 7).alias("month")
    ).group_by("secid", "month").agg(pl.col("day")).sort("secid", "month")
    tasks = [(ticker, month, set(days)) for ticker, month, days in months.iter_rows()
             if (not args.tickers or ticker in args.tickers) and (not args.months or month in args.months)]
    if not tasks:
        parser.error("No archive tasks match the requested selection")
    ssl = context(args.ca_file)
    print(f"Requested {len(tasks)} ticker-months", flush=True)
    lineage = json.loads((ROOT / "configs" / "equity_action_evidence.json").read_text(encoding="utf-8"))
    entities = {entry["new"]: entry["old"] for entry in lineage["lineage"]}
    needed = {}
    for ticker, month, _ in months.iter_rows():
        needed.setdefault((ticker, month[:4]), []).append(month)
    tasks.sort(key=lambda task: (task[0] not in {"SBER", "YNDX"} or not task[1].startswith("2023"),
                                 task[0], task[1]))
    completed = {}
    failures = []
    remaining = {key: set(year_months) for key, year_months in needed.items()}
    for (ticker, year), year_months in needed.items():
        remaining[ticker, year].difference_update(
            month for month in year_months
            if (OUT / "bars_1m_checkpoints" / month / f"{ticker}.parquet").is_file()
        )

    def publish(ticker, year):
        target = OUT / "bars_1m" / year / f"{ticker}.parquet"
        if not remaining[ticker, year] and not target.is_file():
            paths = [OUT / "bars_1m_checkpoints" / month / f"{ticker}.parquet"
                     for month in needed[ticker, year]]
            write_table(pa.concat_tables([pq.read_table(path) for path in paths]), target)

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(checkpoint, ssl, ticker, month, days, entities.get(ticker, ticker)):
                   (ticker, month) for ticker, month, days in tasks}
        for future in as_completed(futures):
            ticker, month = futures[future]
            try:
                completed[ticker, month] = future.result()
                remaining[ticker, month[:4]].discard(month)
                publish(ticker, month[:4])
            except (OSError, ValueError, KeyError) as error:
                failures.append(dict(ticker=ticker, month=month, error=str(error)))
            if (len(completed) + len(failures)) % 20 == 0:
                print(f"Monthly checkpoints: {len(completed)} ready, {len(failures)} failed", flush=True)
    report = dict(archive_ticker_months=months.height, requested=len(tasks), failed=failures,
                  completed=[completed[key][1] for key in sorted(completed)])
    (OUT / "minute_data_quality_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"Completed {len(completed)} of {len(tasks)} ticker-months", flush=True)
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
