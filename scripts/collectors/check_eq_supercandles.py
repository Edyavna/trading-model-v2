"""Check historical EQ SuperCandles joins without evaluating returns."""
import hashlib
import json
import os
from collections import Counter
from datetime import datetime
from pathlib import Path
from urllib.request import HTTPSHandler, ProxyHandler, Request, build_opener

from download_algopack import NoRedirect, context

ROOT = Path(__file__).resolve().parents[2]
DATES = ("2022-09-15", "2023-09-15", "2024-09-16", "2025-09-15")
SYMBOLS = ("SBER", "GAZP", "LKOH")


def fetch(opener, token, product, ticker, day):
    endpoint = f"https://apim.moex.com/iss/datashop/algopack/eq/{product}/{ticker}.json"
    offset = 0
    digest = hashlib.sha256()
    stamps = {}
    incomplete = set()
    features = {"vol_b", "vol_s"} if product == "tradestats" else {"imbalance_val"}
    while True:
        request = Request(f"{endpoint}?from={day}&till={day}&start={offset}&iss.meta=off",
                          headers={"Authorization": f"Bearer {token}"})
        with opener.open(request, timeout=30) as reply:
            raw = reply.read()
        digest.update(raw)
        block = json.loads(raw)["data"]
        columns = [c.lower() for c in block["columns"]]
        if not features.issubset(columns):
            raise ValueError(f"{product}: missing fields, columns={columns}")
        for values in block["data"]:
            row = dict(zip(columns, values, strict=True))
            key = row["tradetime"]
            if row["secid"] != ticker or row["tradedate"] != day or key in stamps:
                raise ValueError("Unexpected key or duplicate interval")
            stamps[key] = row["systime"]
            if any(row[c] is None for c in features):
                incomplete.add(key)
        count = len(block["data"])
        if not count:
            break
        offset += count
        if offset > 1000:
            raise ValueError("Unexpected partition size")
    return stamps, incomplete, digest.hexdigest()


def main():
    opener = build_opener(ProxyHandler({"https": os.environ["MOEX_HTTPS_PROXY"]}),
                          NoRedirect(), HTTPSHandler(context=context(ROOT / "configs/Russian_Trusted_Root_CA.cer")))
    token = os.environ["MOEX_ALGOPACK_TOKEN"]
    archive = []
    for day in DATES:
        for ticker in SYMBOLS:
            t, ti, th = fetch(opener, token, "tradestats", ticker, day)
            b, bi, bh = fetch(opener, token, "obstats", ticker, day)
            keys = t.keys() & b.keys()
            counts = Counter()
            for k in keys - ti - bi:
                if not t[k] or not b[k]:
                    continue
                stamp = max(datetime.fromisoformat(t[k]), datetime.fromisoformat(b[k]))
                lag = (stamp - datetime.fromisoformat(f"{day} {k}")).total_seconds()
                if lag >= 0:
                    counts["within5m"] += lag < 300
                    counts["same_day"] += stamp.date().isoformat() == day
            row = dict(day=day,ticker=ticker,trade=len(t),book=len(b),matched=len(keys),
                       usable=len(keys-ti-bi),within5m=counts["within5m"],same_day=counts["same_day"],
                       trade_hash=th,book_hash=bh)
            archive.append(row)
            print(day,ticker,*[row[c] for c in ("trade","book","matched","usable","within5m","same_day")],flush=True)
    target = ROOT / "artifacts/eq-supercandles-coverage.json"
    target.parent.mkdir(exist_ok=True)
    target.write_text(json.dumps(archive, indent=2),encoding="utf-8")


if __name__ == "__main__":
    main()
