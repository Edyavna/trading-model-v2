"""Compare causally available L2 and optional model signals to exchange prints."""
import argparse
import csv
import gzip
import io
import statistics
from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import date, timedelta
from zipfile import ZipFile, is_zipfile

from .common import LIVE, MOSCOW, atomic_json, finish, read_rows, session_day, timestamp
from .preflight import open_client
from .tinvest_client import BrokerError


def parse_tape(payload, ticker, day, class_code="TQBR", ticker_cc=None):
    expected_cc = ticker_cc or f"{ticker}_{class_code}"
    if payload.startswith(bytes((31, 139))):
        payload = gzip.decompress(payload)
    elif is_zipfile(io.BytesIO(payload)):
        with ZipFile(io.BytesIO(payload)) as archive:
            members = [name for name in archive.namelist() if name.lower().endswith(".csv")]
            if len(members) != 1:
                raise ValueError("Expected one trade CSV")
            payload = archive.read(members[0])
    rows = csv.DictReader(io.StringIO(payload.decode("utf-8-sig")))
    trades = []
    for row in rows:
        if row["TICKER_CC"] != expected_cc or row["TRADE_SOURCE"] != "EXCHANGE":
            continue
        stamp = timestamp(row["TRADE_TS"])
        price, lots = float(row["PRICE"]), int(row["QUANTITY"])
        if stamp.astimezone(MOSCOW).date() == day and price > 0 and lots > 0:
            trades.append((stamp, price, lots))
    return sorted(trades)


def compare(signal, book, trades, times):
    stamp = timestamp(signal["signal_ts_utc"])
    side = signal["side"]
    sign = {"buy": 1, "sell": -1}[side]
    benchmark = signal.get("decision_price") or (book["mid_price"] if book else None)
    model = signal.get("model_fill_price")
    l2 = book.get(f"{side}_vwap_200k") if book else None

    def shortfall(price):
        return sign * (price / benchmark - 1) * 1e4 if price and benchmark else None

    result = []
    start = bisect_left(times, stamp)
    for minutes in (1, 2, 5):
        cut = bisect_left(times, stamp + timedelta(minutes=minutes), lo=start)
        sample = trades[start:cut]
        vwap = sum(p * q for _, p, q in sample) / sum(q for _, _, q in sample) if sample else None
        adverse = (max if sign == 1 else min)(p for _, p, _ in sample) if sample else None
        model_is, tape_is = shortfall(model), shortfall(vwap)
        result.append(dict(
            secid=signal["secid"], signal_ts_utc=signal["signal_ts_utc"], side=side,
            source=signal.get("source", "model"), minutes=minutes, tape_prints=len(sample),
            model_fill_price=model, live_l2_vwap_fill_200k=l2, tape_vwap=vwap, tape_adverse=adverse,
            model_shortfall_bps=model_is, l2_shortfall_bps=shortfall(l2),
            tape_shortfall_bps=tape_is, adverse_shortfall_bps=shortfall(adverse),
            model_minus_tape_bps=None if model_is is None or tape_is is None else model_is - tape_is,
        ))
    return result


def tape_identity(row, ticker):
    board = row.get("class_code", "TQBR")
    return (row["uid"], board, row.get("instrument_type", "share"),
            row.get("tape_ticker_cc") or f"{ticker}_{board}", row.get("tape_audit", True))


def audit(client, day, instruments, root=LIVE):
    raw = root / "raw" / str(day)
    books, signals = defaultdict(list), defaultdict(list)
    for book in read_rows(raw / "orderbook_l2.jsonl"):
        if book.get("valid") and book["phase"] != "smoke":
            books[book["secid"]].append(book)
    for row in read_rows(root / "signals" / f"{day}.jsonl"):
        if timestamp(row["signal_ts_utc"]).astimezone(MOSCOW).date() == day:
            signals[row["secid"]].append(row)
    report, failures = [], {}
    skipped = []
    expected = sum(map(len, signals.values()))
    covered = 0
    for ticker in sorted(books.keys() | signals.keys()):
        series = sorted(books[ticker], key=lambda row: row["received_at_utc"])
        times = [timestamp(book["received_at_utc"]) for book in series]
        matches = []
        for signal in signals[ticker]:
            stamp = timestamp(signal["signal_ts_utc"])
            idx = bisect_right(times, stamp) - 1
            book = series[idx] if idx >= 0 else None
            if book and stamp - timestamp(book["orderbook_ts_utc"]) > timedelta(seconds=5):
                book = None
            covered += int(book is not None)
            matches.append((signal, book))
        if not signals[ticker]:
            matches = [(dict(secid=ticker, signal_ts_utc=book["received_at_utc"], side=side,
                             source="l2_observation"), book)
                       for book in series for side in ("buy", "sell")]
        try:
            info = instruments.get(ticker, {})
            first = series[0] if series else {}
            if len({tape_identity(row, ticker) for row in series}) > 1:
                raise ValueError("Conflicting tape identities")
            if first and (info.get("uid", first["uid"]) != first["uid"] or
                          info.get("class_code", first.get("class_code", "TQBR"))
                          != first.get("class_code", "TQBR")):
                info = {}
            meta = {**first, **info}
            if meta.get("tape_audit", True) is False:
                skipped.append(ticker)
                continue
            trades = parse_tape(client.history(day, meta["uid"]), ticker, day,
                                meta.get("class_code", "TQBR"), meta.get("tape_ticker_cc"))
            if not trades:
                raise ValueError("Empty exchange tape")
            tape_times = [item[0] for item in trades]
            for signal, book in matches:
                report.extend(compare(signal, book, trades, tape_times))
        except (BrokerError, OSError, KeyError, TypeError, ValueError) as error:
            failures[ticker] = str(error) if isinstance(error, BrokerError) else type(error).__name__
    deviations = [row["model_minus_tape_bps"] for row in report
                  if row["minutes"] == 1 and row["model_minus_tape_bps"] is not None]
    atomic_json(root / "execution_audit" / f"{day}.json", dict(
        day=str(day), model_signals=expected, fresh_model_signals=covered,
        signal_coverage_pct=100 * covered / expected if expected else None,
        matched_model_1m=len(deviations), median_model_minus_tape_1m_bps=(
            statistics.median(deviations) if deviations else None),
        observations=report, failures=failures, skipped_tape_audit=sorted(skipped)))
    return len(report), len(failures)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", type=date.fromisoformat, default=session_day())
    args = parser.parse_args()
    with open_client("public_l2") as client:
        return finish(*audit(client, args.date, {}))


if __name__ == "__main__":
    raise SystemExit(main())
