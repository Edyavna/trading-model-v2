"""Audit archival timestamps on the first trading date of each Dev month."""

import json
import os
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from itertools import product
from urllib.request import HTTPSHandler, ProxyHandler, build_opener

import polars as pl
from check_eq_supercandles import DATES, ROOT, SYMBOLS, NoRedirect, context, fetch


def run():
    data = ROOT / "data/processed"
    days = sorted(
        set(pl.read_parquet(data / "stocks_daily.parquet", columns=["tradedate"])["tradedate"])
    )
    months = {}
    for d in days:
        if "2022-06-01" <= d <= "2025-12-31":
            months.setdefault(d[:7], d)
    openings = {}
    for ticker, year in product(SYMBOLS, range(2022, 2026)):
        frame = pl.read_parquet(
            data / f"bars_1m/{year}/{ticker}.parquet",
            columns=["session_date", "ts_utc", "volume_shares", "is_synthesized"],
        )
        first = (
            frame.filter((pl.col("volume_shares") > 0) & ~pl.col("is_synthesized"))
            .group_by("session_date")
            .agg(pl.col("ts_utc").min().dt.convert_time_zone("Europe/Moscow"))
        )
        for d, ts in first.iter_rows():
            openings[ticker, str(d)] = ts.replace(tzinfo=None)

    def audit(job):
        d, ticker = job
        op = build_opener(
            ProxyHandler({"https": os.environ["MOEX_HTTPS_PROXY"]}),
            NoRedirect(),
            HTTPSHandler(context=context(ROOT / "configs/Russian_Trusted_Root_CA.cer")),
        )
        token = os.environ["MOEX_ALGOPACK_TOKEN"]
        t, ti, th = fetch(op, token, "tradestats", ticker, d)
        b, bi, bh = fetch(op, token, "obstats", ticker, d)
        nxt = days[days.index(d) + 1]
        opening = openings.get((ticker, nxt))
        keys = t.keys() & b.keys()
        usable = keys - ti - bi
        counts = Counter()
        details = {}
        for label, raw in (("trade", t), ("book", b)):
            lags = []
            for k in usable:
                if raw[k]:
                    diff = (
                        datetime.fromisoformat(raw[k]) - datetime.fromisoformat(f"{d} {k}")
                    ).total_seconds()
                    lags.append(diff)
                    if diff < 0:
                        counts[label + "_negative"] += 1
                else:
                    counts[label + "_missing"] += 1
            details[label] = dict(
                median_seconds=pl.Series(lags, dtype=pl.Float64).median(),
                example=raw.get(min(usable)) if usable else None,
            )
        for k in usable:
            start = datetime.fromisoformat(f"{d} {k}")
            if not t[k] or not b[k]:
                continue
            stamps = [datetime.fromisoformat(x[k]) for x in (t, b)]
            if min(stamps) < start:
                continue
            pub = max(stamps)
            counts["same_day"] += pub.date() == start.date()
            if opening:
                counts["before_open"] += pub < opening
        return dict(
            day=d,
            ticker=ticker,
            monthly=d in months.values(),
            open=str(opening) if opening else None,
            trade=len(t),
            book=len(b),
            matched=len(keys),
            usable=len(usable),
            counts=dict(counts),
            details=details,
            hashes=[th, bh],
        )

    jobs = product(sorted(set(months.values()) | set(DATES)), SYMBOLS)
    with ThreadPoolExecutor(max_workers=4) as pool:
        rows = list(pool.map(audit, jobs))
    dest = ROOT / "artifacts/eq-supercandles-monthly.json"
    dest.parent.mkdir(exist_ok=True)
    tmp = dest.with_suffix(".tmp")
    tmp.write_text(json.dumps(rows, indent=2), encoding="utf-8")
    tmp.replace(dest)
    print("monthly dates", len(months), "partitions incl controls", len(rows))


if __name__ == "__main__":
    run()
