"""Fetch one dated AlgoPack partition per product without printing credentials."""
import argparse
import json
import os
from datetime import date
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

import polars as pl
from download_moex_daily_universe import END, ROOT, START, context

BASE = "https://apim.moex.com/iss"
PRODUCTS = {"obstats": ("datashop/algopack/eq/obstats", "SBER", "secid"),
            "tradestats": ("datashop/algopack/eq/tradestats", "SBER", "secid"),
            "futoi": ("analyticalproducts/futoi/securities/Si", "Si", "ticker")}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def collect(opener, base, product, endpoint, ticker, ticker_key, day, headers):
    rows = []
    offset = 0
    while True:
        params = {"from": day, "till": day, "iss.meta": "off"}
        if product != "futoi":
            params["start"] = offset
        request = Request(f"{base}/{endpoint}.json?{urlencode(params)}", headers=headers)
        with opener.open(request, timeout=15) as response:
            payload = json.load(response)
        block = payload.get("futoi" if product == "futoi" else "data")
        if block is None:
            blocks = [value for value in payload.values() if "columns" in value and "data" in value]
            if len(blocks) != 1:
                raise ValueError(f"{product}: unexpected response tables")
            block = blocks[0]
        if not block["data"]:
            break
        for raw in block["data"]:
            row = dict(zip(block["columns"], raw, strict=True))
            if row["tradedate"] != day or row[ticker_key].upper() != ticker.upper():
                raise ValueError(f"{product}: returned an unexpected date or instrument")
            session = row.get("trade_session_date")
            if session is not None and not START <= session <= END:
                raise ValueError("FUTOI trade session date lies outside the development period")
            rows.append(row)
        if product == "futoi":
            if len(rows) >= 1000:
                raise ValueError("FUTOI partition may be truncated at the 1000-row limit")
            break
        offset += len(block["data"])
        if offset > 3000:
            raise ValueError(f"{product}: suspicious pagination for one instrument/day")
    if not rows:
        return 0
    frame = pl.DataFrame(rows, infer_schema_length=None)
    key = ["tradedate", "tradetime", ticker_key] + (["clgroup"] if product == "futoi" else [])
    if frame.select(pl.struct(key).is_duplicated().any()).item():
        raise ValueError(f"{product}: duplicate product keys")
    folder_name = "futoi_public" if product == "futoi" and base != BASE else product
    folder = ROOT / "data" / "processed" / "algopack" / folder_name
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{day}-{ticker}.parquet"
    temporary = target.with_suffix(".tmp")
    frame.sort(key).write_parquet(temporary, compression="zstd")
    temporary.replace(target)
    return frame.height


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", required=True, type=date.fromisoformat)
    parser.add_argument("--ca-file", type=Path)
    parser.add_argument("--equity", default="SBER", choices=("SBER", "GAZP", "LKOH", "VTBR"))
    parser.add_argument("--future", default="Si", choices=("Si", "MX", "BR", "SR", "GZ"))
    parser.add_argument("--public-futoi", action="store_true")
    args = parser.parse_args()
    day = args.date.isoformat()
    if not START <= day <= END:
        parser.error("Date must be within 2021–2025")
    token = None if args.public_futoi else os.environ.get("MOEX_ALGOPACK_TOKEN")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    opener = build_opener(NoRedirect(), HTTPSHandler(context=context(args.ca_file)))
    statuses = {}
    base = "https://iss.moex.com/iss" if args.public_futoi else BASE
    for product, (endpoint, default_ticker, key) in PRODUCTS.items():
        if args.public_futoi and product != "futoi":
            continue
        ticker = args.future if product == "futoi" else args.equity
        endpoint = endpoint.removesuffix(f"/{default_ticker}") + f"/{ticker}"
        try:
            rows = collect(opener, base, product, endpoint,
                           ticker, key, day, headers)
            statuses[product] = {"rows": rows, "status": "ok" if rows else "empty"}
        except HTTPError as error:
            statuses[product] = {"status": f"http_{error.code}"}
        except (URLError, TimeoutError, ValueError, KeyError) as error:
            statuses[product] = {"status": type(error).__name__}
    print(json.dumps({"date": day, "authenticated": bool(token), "products": statuses}))
    return int(any(item["status"] != "ok" for item in statuses.values()))


if __name__ == "__main__":
    raise SystemExit(main())
