"""Freeze the configured monitoring universe and check the broker calendar."""
import argparse
import json
import os
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

from .common import CACHE, atomic_json, finish, session_day
from .tinvest_client import BrokerError, TInvest

CONFIG = Path("configs/live.json")


def warmup(client, day):
    start = datetime.combine(day, time(), UTC)
    schedules = client.call("InstrumentsService/TradingSchedules", {
        "from": start.isoformat(), "to": (start + timedelta(days=1)).isoformat(),
        "exchange": "MOEX",
    })
    trading_days = [row for exchange in schedules["exchanges"]
                    for row in exchange["days"] if row["date"][:10] == str(day)]
    if not trading_days:
        raise BrokerError("MOEX calendar missing requested day")
    snapshot = {"day": str(day), "is_trading_day": any(row["isTradingDay"] for row in trading_days)}
    if not snapshot["is_trading_day"]:
        atomic_json(CACHE, snapshot)
        return snapshot
    tickers = json.loads(CONFIG.read_text(encoding="utf-8"))["tickers"]
    shares = client.call("InstrumentsService/Shares", {"instrumentStatus": "INSTRUMENT_STATUS_BASE"})
    fields = ("uid", "figi", "lot", "shortEnabledFlag", "dshort", "dlong", "klong", "kshort",
              "minPriceIncrement")
    by_ticker = {share["ticker"]: share for share in shares["instruments"]
                 if share["classCode"] == "TQBR" and share["currency"] == "rub"}
    instruments = {ticker: {key: by_ticker[ticker].get(key) for key in fields}
                   for ticker in tickers if ticker in by_ticker}
    instruments = {ticker: item for ticker, item in instruments.items()
                   if item["uid"] and int(item["lot"] or 0) > 0}
    account = os.getenv("TINVEST_PAPER_ACCOUNT_ID")
    account_checked = False
    account_error = None
    if account:
        try:
            accounts = client.call("UsersService/GetAccounts", {"status": "ACCOUNT_STATUS_OPEN"})
            if account not in {item["id"] for item in accounts["accounts"]}:
                raise BrokerError("Configured account not accessible")
            client.call("UsersService/GetMarginAttributes", {"accountId": account})
            account_checked = True
        except BrokerError as error:
            account_error = str(error)
    snapshot.update(instruments=instruments, missing=sorted(set(tickers) - instruments.keys()),
                    short_account_checked=account_checked, short_account_error=account_error,
                    http_version=client.http_version)
    atomic_json(CACHE, snapshot)
    return snapshot


def session(client, day):
    if CACHE.is_file():
        snapshot = json.loads(CACHE.read_text(encoding="utf-8"))
        if snapshot["day"] == str(day):
            return snapshot
    return warmup(client, day)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe", action="store_true")
    args = parser.parse_args()
    with TInvest.from_env() as client:
        if args.probe:
            client.call("InstrumentsService/TradingSchedules", {
                "exchange": "MOEX", "from": f"{session_day()}T00:00:00Z",
                "to": f"{session_day() + timedelta(days=1)}T00:00:00Z",
            })
            print(f"Transport: {client.http_version}")
            return finish(1)
        snapshot = warmup(client, session_day())
    if not snapshot["is_trading_day"]:
        return finish(0, status="non_trading_day")
    count = len(snapshot["instruments"])
    return finish(count, int(count < 25 or bool(snapshot.get("short_account_error"))))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (BrokerError, OSError, ValueError, KeyError) as error:
        raise SystemExit(str(error) if isinstance(error, BrokerError) else type(error).__name__) from None
