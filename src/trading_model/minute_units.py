"""Normalize documented Dev minute units before any session filter or aggregation."""
import json
from datetime import date, datetime
from pathlib import Path

import polars as pl

CONFIG_DIR = Path(__file__).resolve().parents[2] / "configs"
PRICE_COLUMNS = ("open", "high", "low", "close")
# Only compensate float representation of prices and turnover in the raw archive.
TOLERANCE = 1e-6


def ticker_switch():
    evidence = json.loads((CONFIG_DIR / "equity_action_evidence.json").read_text(encoding="utf-8-sig"))
    event, = (row for row in evidence["lineage"] if row["kind"] == "ticker_only"
              and (row["old"], row["new"]) == ("TCSG", "T"))
    return event


def split_evidence():
    return json.loads((CONFIG_DIR / "equity_action_evidence.json").read_text(
        encoding="utf-8-sig"))["splits"]


def _compatible(low, high, volume):
    value = pl.col("value_rub")
    return value.is_between(low * volume * (1 - TOLERANCE), high * volume * (1 + TOLERANCE))


def normalize_minutes(frame):
    rules = json.loads((CONFIG_DIR / "dev_minute_units.json").read_text(encoding="utf-8-sig"))
    if rules.get("version") != 1:
        raise ValueError("Unsupported Dev minute-unit rules version")
    ticker, stamp, day = pl.col("secid"), pl.col("ts_utc"), pl.col("session_date")
    volume = pl.col("volume_shares")
    low, high = pl.col("low"), pl.col("high")
    tradable = ~pl.col("is_synthesized") & (volume > 0) & (pl.col("value_rub") > 0)
    incompatible = tradable & ~_compatible(low, high, volume)

    split_ratios = {row["secid"]: row for row in split_evidence()}
    price_terms = []
    for secid, interval in rules["split_price_units"].items():
        row = split_ratios[secid]
        start, end = map(date.fromisoformat, interval)
        if not start <= end < date.fromisoformat(row["date"]):
            raise ValueError(f"{secid}: invalid documented minute price-unit window")
        price_terms.append(pl.when((ticker == secid) & day.is_between(start, end))
                           .then(pl.lit(row["new_per_old"], dtype=pl.Float64)))
    for secid, window in rules["archive_price_units"].items():
        start, end = date.fromisoformat(window["start"]), date.fromisoformat(window["end"])
        factor = window["multiply"]
        if start > end or type(factor) is not int or factor <= 1 or secid in split_ratios:
            raise ValueError(f"{secid}: invalid archive price units")
        price_terms.append(pl.when((ticker == secid) & day.is_between(start, end))
                           .then(pl.lit(factor, dtype=pl.Float64)))
    price_factor = pl.coalesce(*price_terms, pl.lit(1.))
    volume_terms = []
    for window in rules["volume_windows"]:
        during = stamp.is_between(datetime.fromisoformat(window["start_msk"]),
                                  datetime.fromisoformat(window["end_msk"]))
        for factor, tickers in window["multiply"].items():
            volume_terms.append(pl.when(during & ticker.is_in(tickers)).then(volume * int(factor)))
        for factor, tickers in window["divide"].items():
            n = int(factor)
            volume_terms.append(pl.when(during & ticker.is_in(tickers) & (volume % n == 0)).then(volume // n))
    corrected_volume = pl.coalesce(*volume_terms, volume)
    frame = frame.with_columns(price_factor.alias("_price_factor"), corrected_volume.alias("_corrected_volume"))
    price_factor, corrected_volume = pl.col("_price_factor"), pl.col("_corrected_volume")
    volume_ok = incompatible & (volume != corrected_volume) & _compatible(low, high, corrected_volume)
    price_ok = incompatible & (price_factor != 1) & _compatible(low * price_factor, high * price_factor, volume)
    frame = frame.with_columns(
        [pl.when(price_ok & ~volume_ok).then(pl.col(name) * price_factor)
         .otherwise(pl.col(name)).alias(name) for name in PRICE_COLUMNS]
        + [pl.when(volume_ok & ~price_ok).then(corrected_volume).otherwise(volume).alias("volume_shares")]
    ).drop("_price_factor", "_corrected_volume")

    impossible = (volume == 0) & (pl.col("value_rub") > 0)
    problem = (frame.filter(incompatible | impossible).select("secid", "ts_utc", "low", "high", "volume_shares", "value_rub")
               .limit(1).collect(engine="streaming"))
    if problem.height:
        row = problem.row(0, named=True)
        raise ValueError(f"{row['secid']} {row['ts_utc'].isoformat()}: unexplained minute price/volume units "
                         f"(OHLC range {row['low']}..{row['high']}, volume {row['volume_shares']}, "
                         f"turnover RUB {row['value_rub']})")
    return frame
