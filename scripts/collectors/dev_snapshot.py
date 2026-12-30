"""Shared bounded Dev HTTP and publication helpers."""
import argparse
import json
import os
import ssl
import time
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from tempfile import NamedTemporaryFile

import httpx
import polars as pl

from trading_model import moex_transport as transport

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "data/processed"
LIMIT = "2025-12-31"
START = "2022-03-28"


def bounds(lo, hi, first="2021-01-01", last=LIMIT):
    if not (first <= lo <= hi <= last <= LIMIT and str(date.fromisoformat(lo)) == lo
            and str(date.fromisoformat(hi)) == hi):
        raise ValueError(f"Outside permitted dates {first} .. {last}")


def options(argv, first, last=LIMIT):
    parser = argparse.ArgumentParser()
    parser.add_argument("--end-date", default=last)
    end = parser.parse_args(argv).end_date
    bounds(first, end, first, last)
    return end


def calendar(out, lo, hi):
    bounds(lo, hi)
    df = pl.read_parquet(out / "indices_daily.parquet", columns=["secid", "tradedate"])
    return sorted({day for ticker, day in df.iter_rows() if ticker == "IMOEX" and lo <= day <= hi})


@contextmanager
def connection(auth):
    token = os.environ.get("MOEX_ALGOPACK_TOKEN", "").strip() if auth else ""
    if not transport.proxy_url() or (auth and not token):
        raise ValueError("Explicit route and credentials required")
    ctx = ssl.create_default_context(cafile=str(ROOT / "configs/Russian_Trusted_Root_CA.cer"))
    host = "https://apim.moex.com/iss/" if auth else "https://iss.moex.com/iss/"
    headers = {"Authorization": "Bearer " + token} if auth else {}
    try:
        client = httpx.Client(verify=ctx, trust_env=False, follow_redirects=False, http2=True,
                              timeout=httpx.Timeout(30, connect=15), proxy=transport.proxy_url())
    except Exception:
        raise ValueError("Invalid MOEX configuration") from None

    def request(path, params):
        if "date" in params:
            bounds(params["date"], params["date"])
        if "date" not in params or "from" in params or "till" in params:
            bounds(params["from"], params["till"])
        for attempt in range(5):
            try:
                r = client.get(host + path, params={**params, "iss.meta": "off"}, headers=headers)
            except (httpx.TransportError, ssl.SSLError):
                reason = "network"
            else:
                transport.check_echo(token, r.headers, r.content)
                if r.status_code == 200:
                    obj = r.json()
                    transport.check_echo(token, json.dumps(obj, ensure_ascii=False))
                    if any("ERROR_MESSAGE" in t.get("columns", []) for t in obj.values()):
                        raise ValueError("MOEX API error")
                    return obj
                reason = f"HTTP {r.status_code}"
                if r.status_code != 429 and r.status_code < 500:
                    raise ValueError(reason)
            if attempt == 4:
                raise RuntimeError("Retries exhausted " + reason)
            time.sleep(2**attempt)
    with client:
        yield request


def records(obj, name):
    block = obj[name]
    cols = list(map(str.lower, block["columns"]))
    if not cols or len(set(cols)) != len(cols):
        raise ValueError("Ambiguous columns")
    return [dict(zip(cols, r, strict=True)) for r in block["data"]]


def paged(get, path, params, key):
    rows = []
    total = columns = None
    while True:
        obj = get(path, {**params, "start": len(rows)})
        page = records(obj, key)
        cursor, = records(obj, key + ".cursor")
        start, size, count = (cursor[k] for k in ("index", "pagesize", "total"))
        if total is None:
            total, columns = count, obj[key]["columns"]
        if (not all(type(n) is int for n in (start, size, count)) or size < 1
                or start != len(rows) or count != total or start > count
                or len(page) != min(size, count - start) or obj[key]["columns"] != columns):
            raise ValueError("Broken cursor")
        rows.extend(page)
        if len(rows) == count:
            return rows


def publish(frame, path):
    if not frame.height:
        raise ValueError("Empty dataset")
    with NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        pending = Path(tmp.name)
    try:
        frame.write_parquet(pending, compression="zstd")
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)
    print(path.name, frame.height, frame["tradedate"].min(), frame["tradedate"].max())
