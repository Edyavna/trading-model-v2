"""Build the verified subset of dividend events and report disclosure coverage."""
import json
from bisect import bisect_left
from pathlib import Path

import polars as pl

from trading_model.stage1 import agm_coverage

ROOT = Path(__file__).resolve().parents[2]


def dividend_dates(event, dates):
    record = event["record_date"]
    pos = bisect_left(dates, record)
    if "cum_div_date" in event or "ex_div_date" in event:
        cum_date, ex_date = event.get("cum_div_date"), event.get("ex_div_date")
        if (cum_date not in dates or ex_date not in dates
                or not cum_date < ex_date <= record or not event.get("settlement_source")):
            raise ValueError(f"Invalid verified settlement dates: {event['entity_id']}")
        return cum_date, ex_date
    settlement = 2 if record < "2023-07-31" else 1
    if pos < settlement:
        raise ValueError("Missing calendar before record date")
    return dates[pos - settlement], dates[pos + 1 - settlement]


def main():
    directory = ROOT / "data" / "processed"
    evidence = ROOT / "configs" / "verified_dividend_disclosures.json"
    events = json.loads(evidence.read_text(encoding="utf-8-sig"))["events"]
    indices = pl.read_parquet(directory / "indices_daily.parquet")
    dates = indices.filter(pl.col("secid") == "IMOEX")["tradedate"].sort().to_list()
    if not dates or dates[-1] > "2025-12-31":
        raise ValueError("Invalid calendar bounds")
    output = []
    for event in events:
        item = event.copy()
        tickers = item.pop("secids")
        record = item["record_date"]
        if not "2021-01-01" <= item["agm_approved_date"] <= item["published_date"] < record <= dates[-1]:
            raise ValueError(f"Invalid event dates: {item['entity_id']}")
        cum_date, ex_date = dividend_dates(item, dates)
        for ticker in tickers:
            output.append(dict(item, secid=ticker, currency="RUB", coverage="sample_only",
                               cum_div_date=cum_date, ex_div_date=ex_date))
    frame = pl.DataFrame(output, infer_schema_length=None)
    frame.write_parquet(directory / "dividends.parquet", compression="zstd")
    print(f"{frame.height} instrument rows; {agm_coverage(events)}")


if __name__ == "__main__":
    main()
