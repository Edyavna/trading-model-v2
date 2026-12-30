"""Observe account-dependent short limits at fixed session phases."""
import argparse
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from .collect_orderbook_l2 import get_book
from .common import LIVE, MOSCOW, append_rows, finish, session_day, utc_now
from .preflight import open_client
from .tinvest_client import BrokerError
from .warmup_instruments import session

PHASES = {"open": ("10:00:02", "10:00:15", "10:00:30", "10:01:00", "10:05:00"),
          "mid": ("14:00:00",), "close": ("18:35:00",)}


def sample(client, account, ticker, info, phase, target):
    payload = {"instrumentId": info["uid"]}
    row = get_book(client, ticker, info, phase, target)
    status = client.call("MarketDataService/GetTradingStatus", payload)
    limits = client.call("OrdersService/GetMaxLots", dict(payload, accountId=account))
    sell = limits.get("sellMarginLimits", {})
    raw = sell.get("sellMaxMarketLots", sell.get("sellMaxLots"))
    lots = int(raw) if raw is not None else None
    depth = row.get("depth_bid_5_rub")
    capacity = None if lots is None or depth is None else min(
        depth, lots * int(info["lot"]) * row["best_bid"])
    return dict(row, trading_status=status.get("tradingStatus"),
                market_order_available=status.get("marketOrderAvailableFlag"),
                sell_margin_lots=lots, sell_margin_source=(
                    "sellMaxMarketLots" if "sellMaxMarketLots" in sell else
                    "sellMaxLots" if raw is not None else None),
                short_enabled=info["shortEnabledFlag"], dshort=info["dshort"],
                short_capacity_rub=capacity, borrow_rate=None)


def share_universe(instruments):
    return {t: item for t, item in instruments.items()
            if item.get("instrument_type", "share") == "share"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=PHASES)
    args = parser.parse_args()
    account = os.getenv("TINVEST_PAPER_ACCOUNT_ID")
    if not account:
        raise SystemExit("TINVEST_PAPER_ACCOUNT_ID missing; L2 can run independently")
    day = session_day()
    rows = errors = 0
    with open_client("account_ops") as client:
        snapshot = session(client, day)
        if not snapshot["is_trading_day"]:
            return finish(0, status="non_trading_day")
        if not snapshot["short_account_checked"]:
            client.call("UsersService/GetMarginAttributes", {"accountId": account})
        path = LIVE / "raw" / str(day) / "short_capacity.jsonl"

        def capture(ticker, info, target):
            try:
                row = sample(client, account, ticker, info, args.phase, target)
            except (BrokerError, KeyError, TypeError, ValueError) as error:
                reason = str(error) if isinstance(error, BrokerError) else type(error).__name__
                row = dict(secid=ticker, phase=args.phase, scheduled_at_utc=target.isoformat(),
                           error=reason)
            return row

        with ThreadPoolExecutor(max_workers=12) as pool:
            batches = []
            for slot in PHASES[args.phase]:
                target = datetime.fromisoformat(f"{day}T{slot}").replace(tzinfo=MOSCOW)
                delay = (target - utc_now()).total_seconds()
                if delay < -12:
                    errors += 1
                    continue
                time.sleep(max(delay, 0))
                batches.extend(pool.submit(capture, ticker, info, target)
                               for ticker, info in share_universe(snapshot["instruments"]).items())
            for future in batches:
                row = future.result()
                append_rows(path, [row])
                errors += int("error" in row)
                rows += int(row.get("sell_margin_lots") is not None)
    return finish(rows, errors)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (BrokerError, OSError, ValueError, KeyError) as error:
        raise SystemExit(str(error) if isinstance(error, BrokerError) else type(error).__name__) from None
