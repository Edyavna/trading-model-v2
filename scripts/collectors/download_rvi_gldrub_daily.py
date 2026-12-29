"""Collect bounded RVI and GLDRUB_TOM daily history for development."""
import argparse
import math
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import polars as pl
from download_moex_daily_universe import BASE, END, ROOT, START, context

from trading_model.moex_transport import new_client, proxy_url

FIELDS = "BOARDID,SECID,TRADEDATE,OPEN,HIGH,LOW,CLOSE"
SOURCES = {
    "rvi_daily": ("stock/markets/index", "RTSI", "RVI", FIELDS),
    "gldrub_daily": ("currency/markets/selt", "CETS", "GLDRUB_TOM", FIELDS + ",WAPRICE,NUMTRADES"),
}


def history(client, market, board, ticker, fields):
    url = f"{BASE}/history/engines/{market}/boards/{board}/securities/{ticker}.json"
    rows = []
    total = None
    while total is None or len(rows) < total:
        response = client.get(url, params={
            "iss.meta": "off", "history.columns": fields, "from": START, "till": END, "start": len(rows),
        })
        response.raise_for_status()
        payload = response.json()
        page = payload["history"]
        start, count, size = payload["history.cursor"]["data"][0][:3]
        if (start != len(rows) or size <= 0 or count <= start or total not in (None, count)
                or len(page["data"]) != min(size, count - start)):
            raise ValueError(f"Invalid history cursor for {ticker}")
        total = count
        columns = page["columns"]
        if sorted(columns) != sorted(fields.split(",")):
            raise ValueError(f"Unexpected columns for {ticker}")
        for values in page["data"]:
            row = dict(zip(columns, values, strict=True))
            day, close = row["TRADEDATE"], row["CLOSE"]
            if not isinstance(day, str) or not START <= day <= END or str(date.fromisoformat(day)) != day:
                raise ValueError(f"Invalid development date for {ticker}")
            if row["BOARDID"] != board or row["SECID"] != ticker:
                raise ValueError(f"Unexpected instrument for {ticker}")
            if type(close) not in (float, int) or not math.isfinite(close) or close <= 0:
                raise ValueError(f"Invalid close for {ticker}")
            rows.append({key.lower(): row[key] for key in fields.split(",")})
    return pl.DataFrame(rows, infer_schema_length=None).sort("tradedate")


def collect(client, out):
    indices = pl.read_parquet(out / "indices_daily.parquet", columns=["secid", "tradedate"])
    calendar = set(indices.filter(
        (pl.col("secid") == "IMOEX") & pl.col("tradedate").cast(pl.String).is_between(
            pl.lit("2022-03-28"), pl.lit("2025-12-30"))
    )["tradedate"].cast(pl.String))
    if len(calendar) != 958:
        raise ValueError("Unexpected IMOEX calendar")
    with TemporaryDirectory(dir=out) as staging:
        for name, spec in SOURCES.items():
            frame = history(client, *spec)
            days = set(frame["tradedate"])
            if len(days) != frame.height or not calendar.issubset(days):
                raise ValueError(f"Duplicate dates or missing IMOEX sessions in {name}")
            frame.write_parquet(Path(staging) / f"{name}.parquet", compression="zstd")
        for name in SOURCES:
            path = Path(staging) / f"{name}.parquet"
            path.replace(out / path.name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ca-file", type=Path)
    args = parser.parse_args()
    if not proxy_url():
        raise SystemExit("Explicit MOEX route required")
    try:
        with new_client(context(args.ca_file), 30) as client:
            collect(client, ROOT / "data/processed")
    except httpx.HTTPError as error:
        raise SystemExit(type(error).__name__) from None


if __name__ == "__main__":
    main()
