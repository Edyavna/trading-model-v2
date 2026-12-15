"""Offline regression against the local 2021–2025 equity archive. Run from repo root."""
from datetime import date, datetime

import polars as pl
from download_moex_daily_universe import build_universe

from trading_model.data_view import PROCESSED, MarketIndex, _safe_parquet, load_dev
from trading_model.minute_units import normalize_minutes
from trading_model.types import MOSCOW

START, SWITCH, END = date(2024, 11, 1), date(2024, 11, 28), date(2025, 12, 30)
DAY = "session_date"
VOL, RUB = "volume_shares", "value_rub"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def check_daily(frame, daily):
    ref = daily.filter(
        pl.col("tradedate").is_between(pl.lit(str(START)), pl.lit(str(END))),
        pl.col("secid") == pl.when(pl.col("tradedate") < str(SWITCH)).then(pl.lit("TCSG")).otherwise(pl.lit("T")),
    ).with_columns(pl.col("tradedate").str.to_date().alias(DAY))
    # Retrospective reconciliation only. Never change the timestamps used by load_dev.
    extra = frame.select(DAY).unique().join(ref, on=DAY, how="anti")
    require(len(extra) == 62 and all(d.weekday() >= 5 for d in extra[DAY]), "Unexpected extra sessions")
    mapped = frame.join_asof(ref.select(DAY, "tradedate").sort(DAY), on=DAY, strategy="forward")
    totals = mapped.group_by("tradedate").agg(
        pl.col("open").first(), pl.col("close").last(), pl.col(VOL).sum(), pl.col(RUB).sum())
    pairs = totals.join(ref, on="tradedate", validate="1:1")
    require(len(pairs) == len(totals) == len(ref) == 297, "Incomplete trading-day coverage")
    for left, right, tolerance in (("open", "open_right", 1e-8), ("close", "close_right", 1e-8),
                                   (VOL, "volume", 0), (RUB, "value", 1e-5)):
        errors = (pairs[left] - pairs[right]).abs()
        print("daily", len(pairs), "weekend dates", len(extra), left, "max error", errors.max())
        require(not errors.null_count() and (errors <= tolerance).all(), left)


def main():
    bars = PROCESSED / "bars_1m"
    raw = pl.concat([_safe_parquet(bars / str(y) / "T.parquet") for y in (2024, 2025)])
    original = raw.sort("ts_utc").collect()
    fixed = normalize_minutes(original.lazy()).collect()
    cols = ["ts_utc", VOL, RUB]
    require(fixed.select(cols).equals(original.select(cols)), "Changed timestamp, volume or turnover")
    require(len(fixed) == 314938 and fixed[DAY].n_unique() == 359, "T archive coverage")
    require((fixed[VOL] > 0).all() and (fixed[RUB] > 0).all() and not fixed["is_synthesized"].any(),
            "Invalid T observations")
    for price in ("open", "high", "low", "close"):
        require((fixed[price] == original[price] * 10).all(), price)
    old = (_safe_parquet(bars / "2024/TCSG.parquet").filter(pl.col(DAY) >= START)
           .sort("ts_utc").collect())
    overlap = fixed.filter(pl.col(DAY) < SWITCH)
    require(len(overlap) == 15297 and overlap.select(cols).equals(old.select(cols)), "TCSG overlap")
    for price in ("open", "high", "low", "close"):
        require(((overlap[price] - old[price]).abs() < 1e-8).all(), price)
    print("normalized", len(fixed), "dates", fixed[DAY].n_unique(), "overlap", len(overlap))
    daily = _safe_parquet(PROCESSED / "stocks_daily.parquet").collect()
    check_daily(fixed.sort(DAY, "ts_utc"), daily)
    data = load_dev(START, END, ["T", "TCSG"], rank=50)
    require(len(data.bars) == len({b.start for b in data.bars}) == 184911, "Main session coverage")
    require(all(b.secid == ("T" if b.start.astimezone(MOSCOW).date() >= SWITCH else "TCSG")
                for b in data.bars), "Wrong trading code")
    index = MarketIndex(data)
    for day, expected in [(START, ("TCSG",)), (SWITCH, ("T",)), (date(2024, 12, 2), ("T",)),
                          (date(2025, 3, 3), ("T",))]:
        row = index.universe_at(datetime.combine(day, datetime.min.time(), MOSCOW))
        print("main", len(data.bars), day, row.tickers)
        require(row.tickers == expected, "Review PIT evidence and membership")
    universe = build_universe(daily, sorted(daily["tradedate"].unique()), size=daily["secid"].n_unique())
    hh = universe.filter(pl.col("secid") == "HHRU").sort("liquidity_rank")
    print("HHRU", len(hh), "best rank/date", hh.select("liquidity_rank", "effective_date").head(1).rows())
    require(len(hh) == 40 and hh["liquidity_rank"].min() == 52, "Review HHRU coverage")


if __name__ == "__main__":
    main()
