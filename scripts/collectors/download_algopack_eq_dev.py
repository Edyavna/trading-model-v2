"""Historical EQ SuperCandles. No live or holdout dependencies."""

import argparse
import calendar
import hashlib
import json
import logging
import os
import re
import ssl
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import mean, median
from tempfile import NamedTemporaryFile

import httpx
import polars as pl

ROOT = Path(__file__).resolve().parents[2]
CACHE = ROOT / "data/cache/algopack_eq_dev"
OUT = ROOT / "data/processed"
START, END = "2022-03-28", "2025-12-31"
DATES = ("2022-06-01", "2024-06-03", "2025-12-15")
TRADE = "val_b val_s vol_b vol_s trades_b trades_s disb".split()
BOOK = "spread_bbo spread_lv10 spread_1mio val_b val_s levels_b levels_s imbalance_val imbalance_vol".split()
FIELDS = {"tradestats": TRADE, "obstats": BOOK}
KEY = ["tradedate", "secid"]


def check(product, symbol, lo, hi):
    if product not in FIELDS or not re.fullmatch("[A-Z0-9_]{1,32}", symbol):
        raise ValueError("Invalid product or ticker")
    if not START <= lo <= hi <= END or any(
        date.fromisoformat(d).isoformat() != d for d in (lo, hi)
    ):
        raise ValueError("Outside Dev")


def bounds(month):
    first = date.fromisoformat(month + "-01")
    if str(first)[:7] != month:
        raise ValueError("Expected YYYY-MM")
    last = first.replace(day=calendar.monthrange(first.year, first.month)[1])
    lo, hi = max(str(first), START), str(last)
    check("obstats", "SBER", lo, hi)
    return lo, hi


def pairs():
    result = set()
    pit = pl.read_parquet(OUT / "universe_pit.parquet")
    for sym, d in (
        pit.filter(pl.col("liquidity_rank").is_between(1, 40))
        .select("secid", "effective_date")
        .iter_rows()
    ):
        first = date.fromisoformat(str(d)).replace(day=1)
        if START[:7] <= str(first)[:7] <= END[:7]:
            for day in (first, first - timedelta(days=1)):
                if str(day)[:7] >= START[:7]:
                    result.add((sym, str(day)[:7]))
    return sorted(result)


def check_stamps(row):
    for key, fmt in (("tradetime", "%H:%M:%S"), ("systime", "%Y-%m-%d %H:%M:%S")):
        value = row[key]
        if key == "systime" and value is None:
            continue
        if not isinstance(value, str) or datetime.strptime(value, fmt).strftime(fmt) != value:
            raise ValueError("Invalid timestamp format")


class API:
    def __init__(self):
        self.token = os.environ["MOEX_ALGOPACK_TOKEN"]
        if not self.token.strip():
            raise ValueError("Missing credential")
        self.ctx = ssl.create_default_context(
            cafile=str(ROOT / "configs/Russian_Trusted_Root_CA.cer")
        )
        self.retries = []
        self.stream = None
        self.connections = self.requests = 0
        self.open()

    def open(self):
        self.client = httpx.Client(
            verify=self.ctx,
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(30, connect=20),
        )

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.client.close()

    def page(self, product, symbol, lo, hi, start):
        check(product, symbol, lo, hi)
        url = f"https://apim.moex.com/iss/datashop/algopack/eq/{product}/{symbol}.json"
        for i in range(5):
            try:
                r = self.client.get(
                    url,
                    params={"from": lo, "till": hi, "start": start, "iss.meta": "off"},
                    headers={"Authorization": "Bearer " + self.token},
                )
            except (httpx.TransportError, ssl.SSLError) as exc:
                reason = type(exc).__name__
            else:
                self.requests += 1
                stream = r.extensions.get("network_stream")
                if stream is not self.stream:
                    self.connections += 1
                    self.stream = stream
                if self.token in r.text or self.token in str(r.headers):
                    raise ValueError("Credential reflected")
                if r.status_code == 200:
                    obj = r.json()
                    if self.token in str(obj):
                        raise ValueError("Credential reflected")
                    for table in obj.values():
                        if any(c.upper() == "ERROR_MESSAGE" for c in table.get("columns", [])):
                            raise ValueError("ISS ERROR_MESSAGE")
                    return obj
                reason = f"HTTP {r.status_code}"
                if r.status_code != 429 and r.status_code < 500:
                    raise ValueError(reason)
            if i == 4:
                raise RuntimeError("Retries exhausted: " + reason)
            self.retries.append(reason)
            self.client.close()
            time.sleep(2**i)
            self.open()

    def fetch(self, product, symbol, lo, hi):
        rows = []
        seen = set()
        info = {}
        while True:
            obj = self.page(product, symbol, lo, hi, len(rows))
            block = obj["data"]
            columns = block["columns"]
            names = [c.lower() for c in columns]
            if len(set(names)) != len(names) or not set(
                KEY + ["tradetime", "systime"] + FIELDS[product]
            ) <= set(names):
                raise ValueError("Schema mismatch")
            cursor = obj["data.cursor"]
            c = dict(zip(cursor["columns"], cursor["data"][0], strict=True))
            if not info:
                info = dict(
                    columns=columns,
                    dates=obj.get("data.dates", {}).get("data"),
                    total=c["TOTAL"],
                    page_size=c["PAGESIZE"],
                    pages=[],
                )
            if columns != info["columns"] or c["TOTAL"] != info["total"] or c["INDEX"] != len(rows):
                raise ValueError("Unstable cursor")
            info["pages"].append(len(block["data"]))
            if not block["data"]:
                if len(rows) != info["total"]:
                    raise ValueError("Truncated partition")
                return rows, info
            for values in block["data"]:
                row = dict(zip(names, values, strict=True))
                day, clock = row["tradedate"], row["tradetime"]
                check(product, symbol, day, day)
                check_stamps(row)
                if row["secid"] != symbol or not lo <= day <= hi or (day, clock) in seen:
                    raise ValueError("Unexpected or duplicate bar")
                seen.add((day, clock))
                rows.append(row)
            if len(rows) > info["total"]:
                raise ValueError("Cursor overflow")


def metrics(product, rows):
    clocks = [r["tradetime"] for r in rows]
    result = dict(
        bars=len(rows),
        first_tradetime=min(clocks, default=None),
        last_tradetime=max(clocks, default=None),
        max_systime=max((r["systime"] for r in rows if r["systime"]), default=None),
    )
    for field in FIELDS[product]:
        values = [r[field] for r in rows if r[field] is not None]
        if product == "obstats" or field == "disb":
            result[field + "_mean"] = mean(values) if values else None
            if product == "obstats":
                result[field + "_median"] = median(values) if values else None
        else:
            result[field] = sum(values) if values and len(values) == len(rows) else None
    if product == "tradestats":
        for side in "bs":
            v, n = result["val_" + side], result["trades_" + side]
            result["avg_" + side] = v / n if v is not None and n and n > 0 else None
        b, s = result["val_b"], result["val_s"]
        result["imbalance"] = (
            (b - s) / (b + s) if b is not None and s is not None and b + s > 0 else None
        )
    return result


def daily(product, rows):
    groups = defaultdict(list)
    for r in rows:
        check_stamps(r)
        groups[r["tradedate"], r["secid"]].append(r)
    schema = dict.fromkeys(KEY, pl.String)
    for prefix in ("all_", "main_"):
        for name in metrics(product, []):
            schema[prefix + name] = (
                pl.String
                if name.endswith("time")
                else pl.Int64
                if name == "bars" or name.startswith(("trades_", "vol_"))
                else pl.Float64
            )
    records = []
    for (day, sym), bars in sorted(groups.items()):
        main = [r for r in bars if "10:00:00" <= r["tradetime"] <= "18:40:00"]
        record = dict(tradedate=day, secid=sym)
        for prefix, part in (("all_", bars), ("main_", main)):
            record.update({prefix + k: v for k, v in metrics(product, part).items()})
        records.append(record)
    return pl.DataFrame(records, schema=schema)


def atomic(path, write):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
    try:
        write(tmp)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def validate(df):
    if df.select(KEY).is_duplicated().any():
        raise ValueError("Duplicate daily key")
    for d, s in df.select(KEY).iter_rows():
        check("obstats", s, d, d)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read(path):
    p, s, m = path.parent.parent.name, path.parent.name, path.stem
    lo, hi = bounds(m)
    check(p, s, lo, hi)
    meta = json.loads(path.with_suffix(".meta.json").read_text())
    if meta["sha256"] != digest(path) or meta["task"] != [p, s, m]:
        raise ValueError("Invalid checkpoint")
    df = pl.read_parquet(path)
    validate(df)
    if p == "tradestats":
        # Accept whole-ruble checkpoints from the initial SBER smoke.
        amounts = ["all_val_b", "all_val_s", "main_val_b", "main_val_s"]
        if all(df.schema.get(k) == pl.Int64 for k in amounts):
            df = df.cast(dict.fromkeys(amounts, pl.Float64))
    if (
        df.schema != daily(p, []).schema
        or meta["status"] != ("empty" if df.is_empty() else "ok")
        or any(sym != s or not lo <= day <= hi for day, sym in df.select(KEY).iter_rows())
    ):
        raise ValueError("Invalid checkpoint content")
    return df


def build(products):
    for p in products:
        files = sorted((CACHE / p).glob("*/*.parquet"))
        if not files:
            raise ValueError("No checkpoints")
        df = pl.concat([read(path) for path in files]).sort(KEY)
        validate(df)
        atomic(OUT / f"algopack_{p}_daily.parquet", df.write_parquet)


def backfill(api, args, products, symbols, months):
    done = 0
    for s, m in pairs():
        if symbols and s not in symbols or months and m not in months:
            continue
        for p in products:
            lo, hi = bounds(m)
            check(p, s, lo, hi)
            path = CACHE / p / s / (m + ".parquet")
            marker = path.with_suffix(".meta.json")
            if marker.exists() and path.exists():
                read(path)
                continue
            rows, info = api.fetch(p, s, lo, hi)
            df = daily(p, rows)
            validate(df)
            atomic(path, df.write_parquet)
            meta = dict(task=[p, s, m], status="ok" if rows else "empty", sha256=digest(path))
            atomic(
                marker, lambda tmp, meta=meta: tmp.write_text(json.dumps(meta), encoding="ascii")
            )
            print(json.dumps(meta | dict(days=len(df), pages=info["pages"])), flush=True)
            done += 1
            if done == args.max_tasks:
                return


def main(argv=None):
    parser = argparse.ArgumentParser(allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group(required=True)
    for name in ["probe", "backfill", "build"]:
        mode.add_argument("--" + name, action="store_true")
    parser.add_argument("--products", default=",".join(FIELDS))
    parser.add_argument("--tickers")
    parser.add_argument("--months")
    parser.add_argument("--max-tasks", type=int)
    args = parser.parse_args(argv)
    products = args.products.split(",")
    symbols = args.tickers.split(",") if args.tickers is not None else []
    months = args.months.split(",") if args.months is not None else []
    for m in months:
        bounds(m)
    for p in products:
        for s in symbols or ["SBER"]:
            check(p, s, START, END)
    if args.max_tasks is not None and args.max_tasks < 1:
        raise ValueError("Invalid task limit")
    if not args.backfill and (months or args.max_tasks or (symbols and args.build)):
        raise ValueError("Backfill filters only")
    if args.build:
        return build(products)
    start = time.monotonic()
    with API() as api:
        report = {}
        if args.probe:
            if len(symbols) > 1:
                raise ValueError("One symbol only")
            s = (symbols or ["SBER"])[0]
            for p in products:
                report[p] = {}
                for d in DATES:
                    rows, info = api.fetch(p, s, d, d)
                    report[p][d] = info | dict(
                        rows=len(rows),
                        secid=s,
                        example=[rows[0][k] for k in ("tradetime", "systime")] if rows else None,
                    )
        else:
            backfill(api, args, products, symbols, months)
        print(
            json.dumps(
                report
                | dict(
                    seconds=round(time.monotonic() - start, 2),
                    responses=api.requests,
                    connections=api.connections,
                    retries=api.retries,
                )
            )
        )


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        main()
    except Exception as exc:
        print(
            "Collection failed:",
            type(exc).__name__,
            str(exc)
            if type(exc) is RuntimeError and str(exc).startswith("Retries exhausted:")
            else "",
        )
        raise SystemExit(1) from None
