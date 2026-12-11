"""Archive the last FUTOI observation for each participant group and trading day."""
import calendar
import json
from concurrent.futures import ThreadPoolExecutor
from itertools import product
from pathlib import Path
from urllib.request import urlopen

import polars as pl
from download_moex_daily_universe import ROOT, context

TICKERS = ("MX", "Si", "BR", "SR", "GZ", "LK")
TLS = context(ROOT / "configs/Russian_Trusted_Root_CA.cer")


def fetch(job):
    ticker, year, month = job
    start = max(f"{year}-{month:02}-01", "2022-06-01")
    end_month = month + 2
    end = f"{year}-{end_month:02}-{calendar.monthrange(year, end_month)[1]}"
    if end < start:
        return []
    url = (f"https://iss.moex.com/iss/analyticalproducts/futoi/securities/{ticker}.json"
           f"?from={start}&till={end}&latest=1&iss.meta=off")
    with urlopen(url, context=TLS, timeout=30) as response:
        block = json.load(response)["futoi"]
    rows = [dict(zip(block["columns"], values, strict=True)) for values in block["data"]]
    if len(rows) >= 1000 or any(not start <= r["tradedate"] <= end
                                or r["ticker"].upper() != ticker.upper() for r in rows):
        raise ValueError(f"Unexpected response for {job}")
    return [r for r in rows if r.get("trade_session_date")
            and "2022-06-01" <= r["trade_session_date"] <= "2025-12-31"]


def main():
    jobs = product(TICKERS, range(2022, 2026), (1, 4, 7, 10))
    with ThreadPoolExecutor(max_workers=5) as pool:
        rows = [row for batch in pool.map(fetch, jobs) for row in batch]
    data = pl.DataFrame(rows, infer_schema_length=None).sort("ticker", "tradedate", "clgroup")
    if data.select(pl.struct("ticker", "tradedate", "clgroup").is_duplicated().any()).item():
        raise ValueError("Duplicate daily observations")
    target = ROOT / "data/processed/futoi_daily.parquet"
    temporary = Path(str(target) + ".tmp")
    data.write_parquet(temporary)
    temporary.replace(target)
    print(data.height, "rows")


if __name__ == "__main__":
    main()
