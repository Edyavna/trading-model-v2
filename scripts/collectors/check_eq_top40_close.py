"""Inventory historical Top-40 at the fixed 18:40 cutoff without reading returns."""

import argparse
import hashlib
import json
import os
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import HTTPSHandler, ProxyHandler, Request, build_opener

import polars as pl
from check_eq_daily_close import ROOT, SLOT, NoRedirect, context

DATA = ROOT / "data/processed"
OUT = ROOT / "artifacts/eq-top40-close"
PRODUCTS = {"tradestats": ["vol_b", "vol_s"], "obstats": ["imbalance_val"]}


def download(job):
    ticker, days, label, with_values = job
    directory = OUT.with_name("eq-top40-values-2025") if with_values else OUT
    path = directory / f"{days[0][:7]}-{ticker}-{label}.json"
    if path.exists():
        return json.loads(path.read_bytes())
    opener = build_opener(
        NoRedirect(),
        ProxyHandler({"https": os.environ["MOEX_HTTPS_PROXY"]}),
        HTTPSHandler(context=context(ROOT / "configs/Russian_Trusted_Root_CA.cer")),
    )
    offset = 0
    slots = {}
    digest = hashlib.sha256()
    total = None
    while True:
        params = {
            "from": days[0],
            "till": days[-1],
            "iss.meta": "off",
            "start": offset,
            "data.columns": ",".join(
                ["tradedate", "tradetime", "secid", "SYSTIME", *PRODUCTS[label]]
            ),
        }
        url = f"https://apim.moex.com/iss/datashop/algopack/eq/{label}/{ticker}.json?{urlencode(params)}"
        req = Request(url, headers={"Authorization": "Bearer " + os.environ["MOEX_ALGOPACK_TOKEN"]})
        for i in range(4):
            try:
                with opener.open(req, timeout=30) as reply:
                    raw = reply.read()
                break
            except (TimeoutError, URLError):
                if i == 3:
                    raise
                time.sleep(2**i)
        digest.update(raw)
        payload = json.loads(raw)
        block = payload["data"]
        cursor = payload["data.cursor"]
        c = dict(zip(cursor["columns"], cursor["data"][0], strict=True))
        if c["INDEX"] != offset or (total is not None and total != c["TOTAL"]):
            raise ValueError(f"Unstable pagination {ticker} {days[0]} {label}")
        total = c["TOTAL"]
        for values in block["data"]:
            r = dict(zip([x.lower() for x in block["columns"]], values, strict=True))
            d = r["tradedate"]
            if r["secid"] != ticker or not days[0] <= d <= days[-1]:
                raise ValueError("Unexpected partition")
            if r["tradetime"] == SLOT and d in days:
                if d in slots:
                    raise ValueError("Duplicate 18:40 row")
                slots[d] = [r["systime"], all(r[x] is not None for x in PRODUCTS[label])]
                if with_values:
                    slots[d].extend(r[x] for x in PRODUCTS[label])
        offset += len(block["data"])
        if offset == total:
            break
        if not block["data"] or offset > total:
            raise ValueError("Incomplete pagination")
    result = dict(slots=slots, sha256=digest.hexdigest())
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(result), encoding="utf-8")
    tmp.replace(path)
    return result


def freeze_h021_input():
    relative = "data/processed/algopack/eq/2025-h021-daily.json"
    manifest = json.loads((ROOT / "data/manifest.json").read_bytes())
    entries = [entry for entry in manifest["files"] if entry["path"] == relative]
    if len(entries) != 1:
        raise ValueError(f"Expected one manifest entry for {relative}")
    source = OUT.with_name("eq-top40-values-2025") / "daily.json"
    payload = source.read_bytes()
    if hashlib.sha256(payload).hexdigest() != entries[0]["sha256"]:
        raise ValueError("H-021 cache does not match the frozen manifest hash")
    destination = ROOT
    for part in relative.split("/"):
        destination = destination / part
        if destination.is_symlink() or destination.is_junction():
            raise ValueError(f"Linked H-021 destination is forbidden: {destination}")
    if destination.exists():
        if destination.read_bytes() != payload:
            raise ValueError(f"Refusing to overwrite a different {relative}")
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    pending = destination.with_suffix(".tmp")
    pending.write_bytes(payload)
    pending.replace(destination)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--full-year-values", action="store_true")
    mode.add_argument("--freeze-h021-input", action="store_true",
                      help="Restore the exact H-021 snapshot from the local cache without network access")
    args = parser.parse_args()
    if args.freeze_h021_input:
        freeze_h021_input()
        return
    with_values = args.full_year_values
    directory = OUT.with_name("eq-top40-values-2025") if with_values else OUT
    start = "2025-01-01" if with_values else "2025-02-01"
    days = sorted(
        set(pl.read_parquet(DATA / "stocks_daily.parquet", columns=["tradedate"])["tradedate"])
    )
    days = [d for d in days if start <= d <= "2025-12-31"]
    nxt = dict(zip(days[:-1], days[1:], strict=True))
    pit = pl.read_parquet(DATA / "universe_pit.parquet").filter(pl.col("liquidity_rank") <= 40)
    slots = defaultdict(list)
    for d in days:
        snap = pit.filter(pl.col("effective_date") <= d)
        snap = snap.filter(pl.col("effective_date") == snap["effective_date"].max())
        assert snap["secid"].n_unique() == snap.height == 40 and snap["asof"].max() < d
        for t in snap["secid"]:
            slots[t, d[:7]].append(d)
    openings = {}
    for t in sorted({k[0] for k in slots}):
        f = DATA / f"bars_1m/2025/{t}.parquet"
        if not f.exists():
            continue
        bars = pl.read_parquet(
            f, columns=["session_date", "ts_utc", "volume_shares", "is_synthesized"]
        )
        first = (
            bars.filter((pl.col("volume_shares") > 0) & ~pl.col("is_synthesized"))
            .group_by("session_date")
            .agg(pl.col("ts_utc").min().dt.convert_time_zone("Europe/Moscow"))
        )
        openings.update({(t, str(d)): ts.replace(tzinfo=None) for d, ts in first.iter_rows()})
    directory.mkdir(exist_ok=True, parents=True)
    jobs = [(t, ds, label, with_values) for (t, _), ds in slots.items() for label in PRODUCTS]
    results = defaultdict(dict)
    with ThreadPoolExecutor(max_workers=8) as pool:
        for (t, ds, label, _), block in zip(jobs, pool.map(download, jobs), strict=True):
            for d in ds:
                row = block["slots"].get(d)
                deadline = openings.get((t, nxt.get(d)))
                if row is None:
                    status = "missing_slot"
                elif not row[0] or not row[1]:
                    status = "missing_fields"
                elif datetime.fromisoformat(row[0]) < datetime.fromisoformat(f"{d} {SLOT}"):
                    status = "invalid_stamp"
                elif not deadline:
                    status = "unknown_open"
                elif datetime.fromisoformat(row[0]) >= deadline:
                    status = "late"
                else:
                    status = "ready"
                results[d, t].update(opening=str(deadline) if deadline else None)
                results[d, t][label] = status
                if with_values and status == "ready":
                    results[d, t][label + "_values"] = row[2:]
    records = [dict(day=d, ticker=t, **v) for (d, t), v in sorted(results.items())]
    assert len(records) == len(days) * 40
    (directory / "daily.json").write_text(json.dumps(records), encoding="utf-8")
    print(
        "dates",
        len(days),
        "ticker-days",
        len(records),
        "distinct tickers",
        len({t for _, t in results}),
    )


if __name__ == "__main__":
    main()
