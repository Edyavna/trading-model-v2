"""Build the verified subset of dividend events and report disclosure coverage."""
import json
from bisect import bisect_left
from pathlib import Path

import polars as pl

from trading_model.stage1 import agm_coverage

ROOT = Path(__file__).resolve().parents[2]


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
        pos = bisect_left(dates, record)
        if pos < 2:
            raise ValueError("Missing calendar before record date")
        settlement = 2 if record < "2023-07-31" else 1
        for ticker in tickers:
            output.append(dict(item, secid=ticker, currency="RUB", coverage="sample_only",
                               cum_div_date=dates[pos - settlement],
                               ex_div_date=dates[pos + 1 - settlement]))
    frame = pl.DataFrame(output)
    frame.write_parquet(directory / "dividends.parquet", compression="zstd")
    print(f"{frame.height} instrument rows; {agm_coverage(events)}")


if __name__ == "__main__":
    main()
