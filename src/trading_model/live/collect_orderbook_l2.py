"""Capture L2 windows with per-book receipt timestamps."""
import argparse
import asyncio
import json
import math
from datetime import datetime, timedelta

from .common import LIVE, MOSCOW, SIZES, append_rows, finish, quote, session_day, timestamp, utc_now
from .preflight import open_client
from .tinvest_client import BrokerError, L2Client
from .warmup_instruments import CONFIG, coverage_error, session


def walk(levels, shares):
    remaining = shares
    total = 0.0
    for price, available in levels:
        filled = min(remaining, available)
        total += price * filled
        remaining -= filled
        if remaining == 0:
            return total / shares
    return None


def book_metrics(book, lot, received):
    if not book.get("orderbookTs"):
        if book.get("bids", []) == [] and book.get("asks", []) == []:
            return dict(orderbook_ts_utc=None, received_at_utc=received.isoformat(),
                        quote_age_ms=None, valid=False, lot=lot, depth_requested=20,
                        bids=[], asks=[])
        raise ValueError("Missing orderbookTs for nonempty book")

    def levels(side, reverse):
        values = [(quote(row["price"]), int(row["quantity"]) * lot) for row in book[side][:20]]
        if any(price <= 0 or quantity <= 0 for price, quantity in values):
            raise ValueError("Invalid book levels")
        return sorted(values, reverse=reverse)

    bids, asks = levels("bids", True), levels("asks", False)
    stamp = timestamp(book["orderbookTs"])
    age = (received - stamp).total_seconds() * 1000
    valid = bool(bids and asks and bids[0][0] < asks[0][0] and 0 <= age <= 5000)
    row = dict(orderbook_ts_utc=stamp.isoformat(), received_at_utc=received.isoformat(),
               quote_age_ms=age, valid=valid, lot=lot, depth_requested=20,
               bids=[dict(price_rub=price, quantity_shares=shares) for price, shares in bids],
               asks=[dict(price_rub=price, quantity_shares=shares) for price, shares in asks])
    if not valid:
        return row
    bid, ask = bids[0][0], asks[0][0]
    mid = (bid + ask) / 2
    row.update(best_bid=bid, best_ask=ask, mid_price=mid, spread_bps=(ask - bid) / mid * 1e4)
    for side, values in (("bid", bids), ("ask", asks)):
        row[f"{side}_l1_rub"] = math.prod(values[0])
        for depth in (5, 20):
            row[f"depth_{side}_{depth}_rub"] = sum(price * shares for price, shares in values[:depth])
    bid5, ask5 = row["depth_bid_5_rub"], row["depth_ask_5_rub"]
    row["obi_5"] = (bid5 - ask5) / (bid5 + ask5)
    for label, budget in SIZES.items():
        shares = math.ceil(budget / (mid * lot)) * lot
        for side, values, sign in (("buy", asks, 1), ("sell", bids, -1)):
            vwap = walk(values, shares)
            row[f"{side}_vwap_{label}"] = vwap
            row[f"{side}_slip_bps_{label}"] = None if vwap is None else sign * (vwap / mid - 1) * 1e4
            row[f"{side}_book_exhausted_{label}"] = vwap is None
        row[f"book_exhausted_{label}"] = row[f"buy_book_exhausted_{label}"] or row[f"sell_book_exhausted_{label}"]
    return row


def get_book(client, ticker, info, phase, target):
    book = client.call("MarketDataService/GetOrderBook", {"instrumentId": info["uid"], "depth": 20})
    return _row(book, ticker, info, phase, target)


def _row(book, ticker, info, phase, target):
    row = book_metrics(book, int(info["lot"]), utc_now())
    board = info.get("class_code", "TQBR")
    return dict(row, secid=ticker, uid=info["uid"], phase=phase, scheduled_at_utc=target.isoformat(),
                class_code=board, instrument_type=info.get("instrument_type", "share"),
                tape_audit=info.get("tape_audit", True),
                tape_ticker_cc=info.get("tape_ticker_cc") or f"{ticker}_{board}")


POLL_SECONDS = 50


async def collect(client, instruments, path, phase, target, deadline):
    slots = asyncio.Semaphore(8)

    async def capture(ticker, info):
        try:
            async with slots:
                book = await client.book(info["uid"], deadline)
                return _row(book, ticker, info, phase, target)
        except (BrokerError, KeyError, TypeError, ValueError) as error:
            reason = str(error) if isinstance(error, BrokerError) else type(error).__name__
            return dict(secid=ticker, phase=phase, scheduled_at_utc=target.isoformat(),
                        received_at_utc=utc_now().isoformat(), error=reason)

    rows = await asyncio.gather(*(capture(t, info) for t, info in instruments.items()))
    append_rows(path, rows)
    return sum(bool(row.get("valid")) for row in rows), sum("error" in row for row in rows)


def active_instruments(instruments, begin, end):
    return {ticker: info for ticker, info in instruments.items()
            if "windows_msk" not in info or [begin, end] in info["windows_msk"]}


async def run_windows(settings, day, instruments, once):
    rows = skipped = 0
    errors = int(coverage_error(instruments, settings.get("extra_instruments", [])))
    path = LIVE / "raw" / str(day) / "orderbook_l2.jsonl"
    clock = asyncio.get_running_loop().time
    if once:
        async with L2Client.from_env() as client:
            rows, failures = await collect(client, instruments, path, "smoke", utc_now(),
                                           clock() + POLL_SECONDS)
            return finish(rows, errors + failures, skipped_polls=0)

    interval = timedelta(seconds=settings["poll_seconds"])
    for begin, end in settings["windows_msk"]:
        active = active_instruments(instruments, begin, end)
        target = datetime.fromisoformat(f"{day}T{begin}").replace(tzinfo=MOSCOW)
        stop = datetime.fromisoformat(f"{day}T{end}").replace(tzinfo=MOSCOW)
        delay = (target - utc_now()).total_seconds()
        if delay > 0:
            await asyncio.sleep(delay)
        async with L2Client.from_env() as client:
            while target <= stop:
                delay = (target - utc_now()).total_seconds()
                if delay > 0:
                    await asyncio.sleep(delay)
                left = POLL_SECONDS - max(0, (utc_now() - target).total_seconds())
                if left <= 0:
                    skipped += 1
                else:
                    count, failures = await collect(client, active, path, begin, target,
                                                    clock() + left)
                    rows += count
                    errors += failures
                target += interval
    return finish(rows, errors + skipped, skipped_polls=skipped)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    settings = json.loads(CONFIG.read_text(encoding="utf-8"))
    day = session_day()
    with open_client("public_l2") as client:
        snapshot = session(client, day)
    if not snapshot["is_trading_day"]:
        return finish(0, status="non_trading_day", skipped_polls=0)
    return asyncio.run(run_windows(settings, day, snapshot["instruments"], args.once))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (BrokerError, OSError, ValueError, KeyError) as error:
        raise SystemExit(str(error) if isinstance(error, BrokerError) else type(error).__name__) from None
