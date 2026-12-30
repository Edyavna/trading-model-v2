"""Freeze the configured monitoring universe and check the broker calendar."""
import argparse
import json
import os
import re
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

from .common import CACHE, atomic_json, finish, quote, session_day
from .preflight import open_client, print_check
from .tinvest_client import BrokerError

CONFIG = Path("configs/live.json")


CATALOGS = {"etf": "Etfs", "currency": "Currencies", "share": "Shares"}
FIELDS = ("uid", "figi", "shortEnabledFlag", "dshort", "dlong", "klong", "kshort",
          "minPriceIncrement", "currency", "nominal")


def validate_windows(spec, settings):
    if "windows_msk" not in spec:
        return
    windows = spec["windows_msk"]
    if not isinstance(windows, list) or not windows:
        raise ValueError("Expected non-empty windows_msk")
    seen = set()
    for pair in windows:
        if (not isinstance(pair, list) or len(pair) != 2
                or not all(isinstance(t, str) and re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", t)
                           for t in pair)
                or pair[0] >= pair[1] or tuple(pair) in seen
                or pair not in settings.get("windows_msk", [])):
            raise ValueError("Invalid or unknown windows_msk interval")
        seen.add(tuple(pair))


def resolve(rows, spec):
    ticker, board = spec["ticker"], spec["class_code"]
    kind = spec["instrument_type"]
    matches = [r for r in rows if r["ticker"] == ticker and r["classCode"] == board
               and r.get("currency") == spec.get("currency", "rub") == "rub"
               and r.get("uid") and spec.get("uid", r["uid"]) == r["uid"]]
    if len(matches) != 1:
        return None
    row = matches[0]
    lot = str(row.get("lot"))
    if not lot.isdecimal() or int(lot) <= 0:
        return None
    if kind == "currency" and quote(row.get("nominal") or {}) != 1:
        return None
    item = dict({k: row.get(k) for k in FIELDS}, lot=int(lot), class_code=board,
                instrument_type=kind, tape_audit=spec.get("tape_audit", True),
                tape_ticker_cc=spec.get("tape_ticker_cc") or f"{ticker}_{board}")
    if "windows_msk" in spec:
        item["windows_msk"] = spec["windows_msk"]
    return item


def profile_key(spec):
    key = spec.get("profile_key", spec["ticker"])
    if "profile_key" in spec and key != f"{spec['ticker']}_{spec['class_code']}":
        raise ValueError("Invalid profile_key")
    return key


def coverage_error(instruments, extras):
    shares = sum(i.get("instrument_type", "share") == "share" for i in instruments.values())
    return shares < 25 or any(profile_key(x) not in instruments for x in extras)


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
    settings = json.loads(CONFIG.read_text(encoding="utf-8"))
    tickers = settings["tickers"]
    extras = settings.get("extra_instruments", [])
    specs = [dict(ticker=t, class_code="TQBR", instrument_type="share") for t in tickers]
    names = set(tickers)
    for spec in extras:
        if profile_key(spec) in names:
            raise ValueError("Duplicate instrument ticker")
        if (spec["instrument_type"] not in CATALOGS or not spec["class_code"]
                or not isinstance(spec.get("tape_audit", True), bool)):
            raise ValueError("Invalid extra instrument")
        validate_windows(spec, settings)
        names.add(profile_key(spec))
    base = client.call("InstrumentsService/Shares", {"instrumentStatus": "INSTRUMENT_STATUS_BASE"})
    catalogs, instruments = {}, {}
    for spec in specs + extras:
        kind = spec["instrument_type"]
        rows = base["instruments"]
        if spec["ticker"] not in tickers:
            if kind not in catalogs:
                catalogs[kind] = client.call("InstrumentsService/" + CATALOGS[kind], {
                    "instrumentStatus": "INSTRUMENT_STATUS_ALL"})["instruments"]
            rows = catalogs[kind]
        item = resolve(rows, spec)
        if item:
            instruments[profile_key(spec)] = item
    missing_extra = sorted(names - set(tickers) - instruments.keys())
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
    snapshot.update(instruments=instruments, missing=sorted(names - instruments.keys()),
                    missing_extra=missing_extra, extra_instruments=extras,
                    short_account_checked=account_checked, short_account_error=account_error,
                    http_version=client.http_version)
    atomic_json(CACHE, snapshot)
    return snapshot


def session(client, day):
    if CACHE.is_file():
        snapshot = json.loads(CACHE.read_text(encoding="utf-8"))
        settings = json.loads(CONFIG.read_text(encoding="utf-8"))
        extras = settings.get("extra_instruments", [])
        for spec in extras:
            validate_windows(spec, settings)
        if snapshot["day"] == str(day) and (not snapshot["is_trading_day"] or (
                snapshot.get("extra_instruments", []) == extras and not snapshot.get("missing_extra"))):
            return snapshot
    return warmup(client, day)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe", action="store_true")
    args = parser.parse_args()
    if args.probe:
        return print_check("public_l2", probe=True)
    with open_client("public_l2") as client:
        snapshot = warmup(client, session_day())
    if not snapshot["is_trading_day"]:
        return finish(0, status="non_trading_day")
    count = len(snapshot["instruments"])
    bad = coverage_error(snapshot["instruments"], snapshot.get("extra_instruments", []))
    return finish(count, int(bad or bool(snapshot.get("short_account_error"))))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (BrokerError, OSError, ValueError, KeyError) as error:
        raise SystemExit(str(error) if isinstance(error, BrokerError) else type(error).__name__) from None
