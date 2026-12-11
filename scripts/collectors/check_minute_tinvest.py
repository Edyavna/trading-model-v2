"""Cross-check one historical TQBR trading day against T-Invest GetCandles."""
import argparse
import json
import os
import statistics
from datetime import date, datetime, time, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPSHandler, Request, build_opener

import polars as pl
from download_moex_1m_archive import MOSCOW, OUT
from download_moex_daily_universe import END, START, context
from download_tinvest_dividends import NoRedirect

URL = ("https://invest-public-api.tbank.ru/rest/"
       "tinkoff.public.invest.api.contract.v1.MarketDataService/GetCandles")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", required=True, type=date.fromisoformat)
    parser.add_argument("--ticker", choices=("SBER", "GAZP", "LKOH", "VTBR"), default="SBER")
    parser.add_argument("--lot-size", required=True, type=int, help="Verified historical lot size")
    parser.add_argument("--ca-file", type=Path)
    args = parser.parse_args()
    day = args.date.isoformat()
    if not START <= day <= END or args.lot_size < 1:
        parser.error("Use a date within 2021–2025 and a positive lot size")
    token = os.environ.get("TINVEST_TOKEN")
    if not token:
        parser.error("TINVEST_TOKEN is required")
    start = datetime.combine(args.date, time(), tzinfo=MOSCOW)
    request = Request(URL, data=json.dumps({
        "instrumentId": f"{args.ticker}_TQBR",
        "from": start.isoformat(), "to": (start + timedelta(days=1, seconds=-1)).isoformat(),
        "interval": "CANDLE_INTERVAL_1_MIN", "candleSourceType": "CANDLE_SOURCE_EXCHANGE",
    }).encode(), headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        opener = build_opener(NoRedirect(), HTTPSHandler(context=context(args.ca_file)))
        with opener.open(request, timeout=15) as response:
            payload = json.load(response)["candles"]
    except HTTPError as error:
        raise SystemExit(f"T-Invest HTTP {error.code}") from None
    except (URLError, TimeoutError, ValueError, KeyError) as error:
        raise SystemExit(f"T-Invest unavailable: {type(error).__name__}") from None
    iss_path = OUT / "bars_1m_checkpoints" / day[:7] / f"{args.ticker}.parquet"
    iss = pl.read_parquet(iss_path).filter(pl.col("session_date") == args.date)
    expected = {timestamp: (close, volume) for timestamp, close, volume in
                iss.select("ts_utc", "close", "volume_shares").iter_rows()}
    actual = {}
    for item in payload:
        timestamp = datetime.fromisoformat(item["time"])
        if timestamp.astimezone(MOSCOW).date() != args.date or timestamp in actual:
            raise ValueError("Invalid date or duplicate in T-Invest")
        if item["isComplete"]:
            close = float(item["close"]["units"]) + item["close"]["nano"] / 1e9
            actual[timestamp] = close, int(item["volume"]) * args.lot_size
    overlap = expected.keys() & actual.keys()
    price_errors = [abs(expected[key][0] - actual[key][0]) for key in overlap]
    median = round(statistics.median(price_errors), 9) if price_errors else None
    volume_differences = sum(expected[key][1] != actual[key][1] for key in overlap)
    print(json.dumps(dict(date=day, ticker=args.ticker, overlap=len(overlap),
                          iss_only=len(expected.keys() - actual.keys()),
                          tinvest_only=len(actual.keys() - expected.keys()),
                          median_close_error=median, volume_mismatches=volume_differences)))
    return int(median != 0 or volume_differences != 0)


if __name__ == "__main__":
    raise SystemExit(main())
