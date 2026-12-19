"""Input guards for observed TQBR opening candles."""
from datetime import timedelta
from math import isfinite

import polars as pl

from .types import Bar

MAX_PRICE_RATIO = 1.25


def valid_open(price, prior_close, ex_div_amount=0.):
    """Causal price guard. No trade-minute close, range, size or VWAP."""
    reference = prior_close - ex_div_amount
    return (isfinite(price) and isfinite(reference) and reference > 0
            and 1 / MAX_PRICE_RATIO <= price / reference <= MAX_PRICE_RATIO)


def compatible_price_units(*, opening_price, volume, value_rub, daily_reference):
    """Require the minute and an independently priced raw daily mark to agree in scale."""
    if any(v is None or not isfinite(v) or v <= 0
           for v in (opening_price, volume, value_rub, daily_reference)):
        return False
    return all(1 / MAX_PRICE_RATIO <= opening_price / reference <= MAX_PRICE_RATIO
               for reference in (value_rub / volume, daily_reference))


def first_opening_minutes(rows):
    """First observed trading minute per security and day, in timestamp order."""
    keys = ["day", "secid"]
    eligible = rows.filter(
        ~pl.col("is_synthesized"), pl.col("volume_shares") > 0, pl.col("value_rub") > 0,
        pl.col("session_phase").is_in(["open_auction", "main"]),
    ).sort([*keys, "ts_utc"])
    if eligible.select([*keys, "ts_utc"]).is_duplicated().any():
        raise ValueError("Duplicate opening-minute timestamp")
    return eligible.unique(subset=keys, keep="first", maintain_order=True)


def checked_opening_bars(rows, daily_references):
    bars, rejected = [], {}
    for row in first_opening_minutes(rows).iter_rows(named=True):
        ticker, day = row["secid"], row["day"]
        ts = row["ts_utc"]
        daily = daily_references.get(ticker)
        volume, value = row["volume_shares"], row["value_rub"]
        if not all(compatible_price_units(opening_price=row[price], volume=volume, value_rub=value,
                                          daily_reference=daily) for price in ("open", "close")):
            rejected[ticker] = {"day": day, "bar_start": ts.isoformat(),
                                "open": row["open"], "close": row["close"],
                                "minute_vwap": value / volume, "prior_daily_close": daily}
            continue
        bars.append(Bar(ticker, ts, ts + timedelta(minutes=1), row["open"], row["high"],
                        row["low"], row["close"], volume, value))
    return bars, rejected


def opening_quotes(rows, factors):
    """Archive scale is fixed by ticker and day before observing the bar."""
    keys = ["session_date", "secid"]
    first = (rows.filter(~pl.col("is_synthesized"), pl.col("volume_shares") > 0,
                         pl.col("session_phase").is_in(["open_auction", "main"]))
             .sort("ts_utc").unique(keys, keep="first", maintain_order=True))
    for day, code, ts, price in first.select(*keys, "ts_utc", "open").iter_rows():
        price *= factors.get((code, day), 1.)
        # A unit observation flag, not a liquidity estimate. market() uses prior turnover.
        yield Bar(code, ts, ts + timedelta(minutes=1), price, price, price, price, 1, 1.)


def audit_first_print(price, close, vwap, prior_close, ex_div_amount=0.):
    """Retrospective integrity test only. Never used to pick orders."""
    return all(valid_open(p, vwap) and valid_open(p, prior_close, ex_div_amount)
               for p in (price, close))
