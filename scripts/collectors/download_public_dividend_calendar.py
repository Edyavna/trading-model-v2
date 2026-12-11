import json
from concurrent.futures import ThreadPoolExecutor
from urllib.error import URLError
from urllib.request import urlopen

import polars as pl
from download_public_dividends import DATA, TableRows, day


def main():
    allowed = set(pl.read_parquet(DATA / "universe_pit.parquet")["secid"].to_list())
    rows = []
    def page(year):
        url = f"https://smart-lab.ru/dividends/index?year={year}"
        for _ in range(2):
            try:
                with urlopen(url, timeout=8) as response:
                    parser = TableRows()
                    parser.feed(response.read().decode("utf-8"))
                return url, parser.rows
            except (URLError, TimeoutError, UnicodeError):
                continue
        return url, []
    with ThreadPoolExecutor(max_workers=6) as pool:
        pages = list(pool.map(page, range(2020, 2026)))
    for url, page_rows in pages:
        print(f"{url}: {len(page_rows)} table rows", flush=True)
        for row in page_rows:
            if len(row) != 11 or row[1] not in allowed:
                continue
            record = day(row[7])
            if not record or not "2021-01-01" <= record <= "2025-12-31":
                continue
            try:
                amount = float(row[3].replace(",", ".").replace(" ", ""))
            except ValueError:
                continue
            if amount > 0:
                rows.append(dict(source="smartlab", secid=row[1], url=url, record_date=record,
                                 amount=amount, last_buy_source=day(row[6])))
    if not rows:
        raise ValueError("No matching rows in the annual dividend calendars")
    df = pl.DataFrame(rows).unique()
    df.write_parquet(DATA / "dividend_candidates_annual.parquet", compression="zstd")
    print(json.dumps({"annual_candidates": df.height, "tickers": df["secid"].n_unique()}))


if __name__ == "__main__":
    main()
