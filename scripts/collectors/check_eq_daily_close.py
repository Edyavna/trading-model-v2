"""Audit the fixed 18:40 Moscow EQ snapshot against the next observed opening."""

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from urllib.error import URLError
from urllib.request import HTTPSHandler, ProxyHandler, build_opener

import polars as pl
from check_eq_supercandles import ROOT, SYMBOLS, NoRedirect, context, fetch

SLOT = "18:40:00"


def main():
    data = ROOT / "data/processed"
    days = sorted(
        set(pl.read_parquet(data / "stocks_daily.parquet", columns=["tradedate"])["tradedate"])
    )
    days = [d for d in days if "2025-02-01" <= d <= "2025-12-31"]
    next_day = dict(zip(days[:-1], days[1:], strict=True))
    opening = {}
    for ticker in SYMBOLS:
        frame = pl.read_parquet(
            data / f"bars_1m/2025/{ticker}.parquet",
            columns=["session_date", "volume_shares", "ts_utc", "is_synthesized"],
        )
        first = (
            frame.filter((pl.col("volume_shares") > 0) & ~pl.col("is_synthesized"))
            .group_by("session_date")
            .agg(pl.col("ts_utc").min().dt.convert_time_zone("Europe/Moscow"))
        )
        for d, ts in first.iter_rows():
            opening[ticker, str(d)] = ts.replace(tzinfo=None)
    dest = ROOT / "artifacts/eq-supercandles-daily-close"
    dest.mkdir(parents=True, exist_ok=True)

    def audit(job):
        day, ticker = job
        path = dest / f"{day}-{ticker}.json"
        if path.exists():
            return json.loads(path.read_text())
        op = build_opener(
            ProxyHandler({"https": os.environ["MOEX_HTTPS_PROXY"]}),
            NoRedirect(),
            HTTPSHandler(context=context(ROOT / "configs/Russian_Trusted_Root_CA.cer")),
        )
        deadline = opening.get((ticker, next_day.get(day)))
        row = dict(day=day, ticker=ticker, opening=deadline.isoformat() if deadline else None)
        for label in ("tradestats", "obstats"):
            for attempt in range(3):
                try:
                    stamps, missing, digest = fetch(
                        op, os.environ["MOEX_ALGOPACK_TOKEN"], label, ticker, day
                    )
                    break
                except (URLError, TimeoutError):
                    if attempt == 2:
                        raise
                    time.sleep(attempt + 1)
            raw = stamps.get(SLOT)
            status = "missing_slot"
            if SLOT in stamps:
                if SLOT in missing or not raw:
                    status = "missing_fields"
                else:
                    stamp = datetime.fromisoformat(raw)
                    if stamp < datetime.fromisoformat(f"{day} {SLOT}"):
                        status = "invalid_stamp"
                    elif deadline is None:
                        status = "unknown_open"
                    else:
                        status = "ready" if stamp < deadline else "late"
            row[label] = dict(status=status, stamp=raw, sha256=digest)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(row), encoding="utf-8")
        tmp.replace(path)
        return row

    with ThreadPoolExecutor(max_workers=5) as pool:
        rows = list(pool.map(audit, ((d, t) for d in days for t in SYMBOLS)))
    print("session dates", len(days), "ticker-days", len(rows))


if __name__ == "__main__":
    main()
