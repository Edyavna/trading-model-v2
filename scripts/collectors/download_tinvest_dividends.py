"""Fetch historical dividend payments; provider dates do not certify publication."""
import argparse
import json
import os
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

import polars as pl
from download_moex_daily_universe import ROOT, context

URL = ("https://invest-public-api.tbank.ru/rest/"
       "tinkoff.public.invest.api.contract.v1.InstrumentsService/GetDividends")
START, END = "2021-01-01", "2025-12-31"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def day(value):
    return value[:10] if isinstance(value, str) and START <= value[:10] <= END else None


def collect(opener, token, ticker):
    request = Request(URL, data=json.dumps(dict(instrumentId=f"{ticker}_TQBR",
                                               **{"from": f"{START}T00:00:00Z"},
                                               to=f"{END}T23:59:59Z")).encode("utf-8"),
                      headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                      method="POST")
    for attempt in range(4):
        try:
            with opener.open(request, timeout=15) as response:
                return json.load(response)["dividends"], 200
        except HTTPError as exc:
            if exc.code in (401, 403):
                raise SystemExit(f"T-Invest rejected read-only authentication: HTTP {exc.code}") from None
            if exc.code not in (429, 500, 502, 503, 504) or attempt == 3:
                return [], exc.code
        except (URLError, TimeoutError):
            if attempt == 3:
                return [], "network_error"
        time.sleep(2**attempt)
    raise RuntimeError("Unreachable retry state")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ca-file", type=Path)
    parser.add_argument("--probe", action="store_true")
    args = parser.parse_args()
    token = os.environ.get("TINVEST_TOKEN")
    if not token:
        raise SystemExit("Set the existing read-only TINVEST_TOKEN in the process environment")
    opener = build_opener(HTTPSHandler(context=context(args.ca_file)), NoRedirect())
    if args.probe:
        dividends, status = collect(opener, token, "SBER")
        print(f"GetDividends probe: {status}; bounded records: {len(dividends)}")
        return
    directory = ROOT / "data" / "processed"
    universe = pl.read_parquet(directory / "universe_pit.parquet")
    tickers = sorted(universe["secid"].unique().to_list())
    report = {}
    output = []
    for ticker in tickers:
        payouts, status = collect(opener, token, ticker)
        report[ticker] = {"status": status, "records": len(payouts)}
        for payout in payouts:
            record = day(payout.get("recordDate"))
            if record is None:
                raise ValueError(f"Outside the requested record-date range: {ticker}")
            money = payout.get("dividendNet") or {}
            amount = int(money.get("units", 0)) + int(money.get("nano", 0)) / 1e9
            output.append(dict(secid=ticker, record_date=record,
                               broker_ex_date=day(payout.get("exDividendDate")),
                               broker_declared_date=day(payout.get("declaredDate")),
                               broker_amount=amount, currency=money.get("currency")))
        time.sleep(0.10)
    (directory / "dividend_source_coverage.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    if output:
        pl.DataFrame(output, infer_schema_length=None).write_parquet(directory / "dividends_broker.parquet",
                                                                    compression="zstd")
    print(f"GetDividends: {sum(item['status'] == 200 for item in report.values())}/{len(tickers)} tickers;"
          f" {len(output)} payment records. Publication evidence is tracked separately.")


if __name__ == "__main__":
    main()
