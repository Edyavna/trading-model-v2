"""Cross-check one historical TQBR trading day against T-Invest GetCandles."""
import argparse
import json
import os
import statistics
from datetime import date, datetime, time, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPSHandler, ProxyHandler, Request, build_opener

import polars as pl
from download_moex_1m_archive import MOSCOW, OUT
from download_moex_daily_universe import END, START, context
from download_tinvest_dividends import NoRedirect

URL = ("https://invest-public-api.tbank.ru/rest/"
       "tinkoff.public.invest.api.contract.v1.MarketDataService/GetCandles")


def proxy_handler(cli_proxy, environment_proxy):
    proxy = cli_proxy or environment_proxy
    return ProxyHandler({"https": proxy, "http": proxy} if proxy else {})


def compare(expected, actual, lot_size):
    overlap = expected.keys() & actual.keys()
    price_errors = [abs(expected[key][3] - actual[key][3]) for key in overlap]
    median = round(statistics.median(price_errors), 9) if price_errors else None
    ohlc_differences = sum(any(abs(a - b) > 1e-8 for a, b in
                               zip(expected[key][:4], actual[key][:4], strict=True))
                           for key in overlap)
    volume_differences = sum(expected[key][4] != actual[key][4] * lot_size for key in overlap)
    return dict(overlap=len(overlap), iss_only=len(expected.keys() - actual.keys()),
                tinvest_only=len(actual.keys() - expected.keys()), median_close_error=median,
                ohlc_mismatches=ohlc_differences, volume_mismatches=volume_differences)


def parse_candles(payload, day):
    actual = {}
    for item in payload:
        timestamp = datetime.fromisoformat(item["time"])
        if timestamp.astimezone(MOSCOW).date() != day or timestamp in actual:
            raise ValueError("Invalid date or duplicate in T-Invest")
        if item["isComplete"]:
            prices = tuple(float(item[name]["units"]) + item[name]["nano"] / 1e9
                           for name in ("open", "high", "low", "close"))
            actual[timestamp] = (*prices, int(item["volume"]))
    return actual


def fetch_payload(opener, request):
    try:
        with opener.open(request, timeout=15) as response:
            return json.load(response)["candles"]
    except HTTPError as error:
        raise SystemExit(f"T-Invest HTTP {error.code}") from None
    except (URLError, TimeoutError, ValueError, KeyError) as error:
        raise SystemExit(f"T-Invest unavailable: {type(error).__name__}") from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", required=True, type=date.fromisoformat)
    parser.add_argument("--ticker", choices=("SBER", "GAZP", "LKOH", "VTBR"), default="SBER")
    parser.add_argument("--lot-size", required=True, type=int,
                        help="Current T-Invest lot size; GetCandles volume is in current lots")
    parser.add_argument("--ca-file", type=Path)
    parser.add_argument("--proxy", help="Explicit HTTP CONNECT proxy, overriding TINVEST_HTTPS_PROXY")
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
    opener = build_opener(NoRedirect(), proxy_handler(args.proxy, os.environ.get("TINVEST_HTTPS_PROXY")),
                          HTTPSHandler(context=context(args.ca_file)))
    payload = fetch_payload(opener, request)
    iss_path = OUT / "bars_1m" / day[:4] / f"{args.ticker}.parquet"
    if not iss_path.is_file():
        iss_path = OUT / "bars_1m_checkpoints" / day[:7] / f"{args.ticker}.parquet"
    iss = pl.scan_parquet(iss_path).filter(pl.col("session_date") == args.date).collect()
    fields = ("open", "high", "low", "close")
    expected = {row[0]: row[1:] for row in iss.select("ts_utc", *fields, "volume_shares").iter_rows()}
    actual = parse_candles(payload, args.date)
    result = compare(expected, actual, args.lot_size)
    print(json.dumps(dict(date=day, ticker=args.ticker, **result)))
    return int(not result["overlap"] or expected.keys() != actual.keys()
               or result["ohlc_mismatches"] or result["volume_mismatches"])


if __name__ == "__main__":
    raise SystemExit(main())
