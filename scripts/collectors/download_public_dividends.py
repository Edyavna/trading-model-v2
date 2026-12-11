"""Read public dividend histories and reconcile by ticker, record date and cash amount."""
import argparse
import json
import re
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

import polars as pl
from download_moex_daily_universe import ROOT

DATA = ROOT / "data" / "processed"
SOURCES = {
    "smartlab": "https://smart-lab.ru/q/{}/dividend/",
    "dohod": "https://www.dohod.ru/ik/analytics/dividend/{}",
}


class TableRows(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows, self.row, self.cell = [], None, None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.row = []
        if tag == "td" and self.row is not None:
            self.cell = []

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag == "td" and self.cell is not None:
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell = None
        if tag == "tr" and self.row is not None:
            self.rows.append(self.row)
            self.row = self.cell = None


def day(value):
    if re.fullmatch(r"\d{2}\.\d{2}\.\d{4}", value):
        d, m, y = value.split(".")
        return f"{y}-{m}-{d}"
    return None


def extract(source, ticker, html):
    parser = TableRows()
    parser.feed(html)
    records = set()
    for row in parser.rows:
        if source == "smartlab" and len(row) == 7 and row[0] == ticker:
            record, amount, last_buy = day(row[2]), row[4], day(row[1])
            if "₽" not in amount:
                continue
        elif source == "dohod" and len(row) == 4 and re.fullmatch(r"20\d{2}", row[2]):
            record, amount, last_buy = day(row[1]), row[3], None
        else:
            continue
        if record is None or not "2021-01-01" <= record <= "2025-12-31":
            continue
        num = amount.replace("₽", "").replace(" ", "").replace(",", ".")
        if re.fullmatch(r"\d+(?:\.\d+)?", num) and float(num) > 0:
            records.add((record, float(num), last_buy))
    return sorted(records, key=lambda x: (x[0], x[1], x[2] or ""))


def load(job):
    source, ticker = job
    url = SOURCES[source].format(ticker if source == "smartlab" else ticker.lower())
    try:
        with urlopen(url, timeout=12) as response:
            html = response.read().decode("utf-8")
        rows = extract(source, ticker, html)
        return source, ticker, url, "parsed" if rows else "no_eligible_rows", rows
    except (HTTPError, URLError, TimeoutError, UnicodeError) as exc:
        return source, ticker, url, f"unavailable:{getattr(exc, 'code', type(exc).__name__)}", []


def main():
    tickers = sorted(pl.read_parquet(DATA / "universe_pit.parquet")["secid"].unique().to_list())
    jobs = [(source, ticker) for ticker in tickers for source in SOURCES]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--retry-transient", action="store_true")
    args = parser.parse_args()
    coverage_path = DATA / "dividend_public_coverage.json"
    candidates_path = DATA / "dividend_candidates.parquet"
    previous, old = [], []
    if args.retry_transient:
        previous = json.loads(coverage_path.read_text(encoding="utf-8"))
        old = pl.read_parquet(candidates_path).to_dicts()
        jobs = [(item["source"], item["secid"]) for item in previous
                if item["status"].startswith("unavailable:") and item["status"] != "unavailable:404"]
    results = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        for i, result in enumerate(pool.map(load, jobs), 1):
            results.append(result)
            if i % 40 == 0:
                print(f"Dividend source pages: {i}/{len(jobs)}", flush=True)
    records = [dict(source=src, secid=ticker, url=url, record_date=record,
                    amount=amount, last_buy_source=last_buy)
               for src, ticker, url, _, rows in results for record, amount, last_buy in rows]
    records.extend(old)
    if not records:
        raise ValueError("No accessible candidate payments")
    pl.DataFrame(records).write_parquet(DATA / "dividend_candidates.parquet", compression="zstd")
    summary = [{"source": src, "secid": ticker, "status": status, "records": len(rows)}
               for src, ticker, _, status, rows in results]
    keyed = {(r["source"], r["secid"]): r for r in previous + summary}
    coverage_path.write_text(json.dumps(list(keyed.values()), indent=2), encoding="utf-8")
    print(f"{len(records)} candidate rows across {len(tickers)} historical tickers")


if __name__ == "__main__":
    main()
