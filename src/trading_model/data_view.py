"""Point-in-time access to completed bars and published reference data."""
import re
from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from types import MappingProxyType

import polars as pl

from .types import (
    MOSCOW,
    Bar,
    Delisting,
    Dividend,
    Instrument,
    Roll,
    Settlement,
    ShortLimit,
    Universe,
)

DEV_START, DEV_END = date(2021, 1, 1), date(2025, 12, 31)
PROCESSED = Path("data/processed")


@dataclass(frozen=True)
class Dataset:
    bars: tuple[Bar, ...]
    universes: tuple[Universe, ...] = ()
    rates: tuple[tuple[date, float], ...] = ()
    dividends: tuple[Dividend, ...] = ()
    short_limits: tuple[ShortLimit, ...] = ()
    settlements: tuple[Settlement, ...] = ()
    rolls: tuple[Roll, ...] = ()
    delistings: tuple[Delisting, ...] = ()
    adv: tuple[tuple[str, date, float], ...] = ()
    _ordered_bars: bool = False

    def slice_until(self, cutoff):
        return replace(
            self, bars=tuple(bar for bar in self.bars if bar.end <= cutoff),
            universes=tuple(item for item in self.universes if item.known <= cutoff),
            rates=tuple(item for item in self.rates if item[0] < cutoff.astimezone(MOSCOW).date()),
            dividends=tuple(item for item in self.dividends if item.known <= cutoff),
            short_limits=tuple(item for item in self.short_limits if item.known <= cutoff),
            settlements=tuple(item for item in self.settlements if item.ts <= cutoff),
            rolls=tuple(item for item in self.rolls if item.ts <= cutoff),
            delistings=tuple(item for item in self.delistings if item.ts <= cutoff),
            adv=tuple(item for item in self.adv if item[1] <= cutoff.astimezone(MOSCOW).date()),
        )

    def corrupt_after(self, cutoff):
        prefix = self.slice_until(cutoff)
        return replace(prefix, bars=prefix.bars + tuple(
            replace(bar, open=bar.open * 10, high=bar.high * 10, low=bar.low * 10,
                    close=bar.close * 10, volume=0, value_rub=0, synthetic=True)
            for bar in self.bars if bar.end > cutoff))


class MarketIndex:
    def __init__(self, dataset, ordered_bars=None):
        by_ticker = defaultdict(list)
        if ordered_bars is None:
            ordered_bars = sorted(dataset.bars, key=lambda bar: (bar.end, bar.secid))
        for bar in ordered_bars:
            series = by_ticker[bar.secid]
            if series and bar.start < series[-1].end:
                raise ValueError(f"Overlapping candles for {bar.secid}")
            series.append(bar)
        self.series = {ticker: (tuple(bar.end for bar in bars), tuple(bars))
                       for ticker, bars in by_ticker.items()}
        self.universes = sorted(dataset.universes, key=lambda row: (row.effective, row.known))
        self.effective = [row.effective for row in self.universes]
        self.rates = sorted(dataset.rates)
        self.rate_days = [row[0] for row in self.rates]
        self.dividends = dataset.dividends
        self.short_limits = defaultdict(list)
        for row in sorted(dataset.short_limits, key=lambda row: row.known):
            self.short_limits[row.secid].append(row)

    def universe_at(self, as_of):
        stop = bisect_right(self.effective, as_of.astimezone(MOSCOW).date())
        for index in range(stop - 1, -1, -1):
            row = self.universes[index]
            if row.known <= as_of:
                return row
        return None

    def risk_free_before(self, day):
        index = bisect_left(self.rate_days, day) - 1
        return self.rates[index][1] if index >= 0 else None


class PointInTimeMarketView:
    __slots__ = ("__index", "__as_of")

    def __init__(self, index, as_of):
        self.__index = index
        self.__as_of = as_of

    @property
    def as_of(self):
        return self.__as_of

    def bars(self, secid, lookback_bars=1):
        if lookback_bars < 1:
            raise ValueError("lookback_bars must be positive")
        ends, bars = self.__index.series.get(secid, ((), ()))
        stop = bisect_right(ends, self.as_of)
        return bars[max(0, stop - lookback_bars):stop]

    def universe(self):
        row = self.__index.universe_at(self.as_of)
        return row.tickers if row else ()

    def sectors(self):
        row = self.__index.universe_at(self.as_of)
        return MappingProxyType(dict(row.sectors) if row else {})

    def corporate_actions_known(self):
        return tuple(row for row in self.__index.dividends if row.known <= self.as_of)

    def risk_free_rate(self):
        return self.__index.risk_free_before(self.as_of.astimezone(MOSCOW).date())

    def short_limit(self, secid):
        day = self.as_of.astimezone(MOSCOW).date()
        if date(2022, 2, 24) <= day <= date(2022, 5, 31):
            return 0
        for row in reversed(self.__index.short_limits.get(secid, ())):
            if row.known <= self.as_of:
                return row.quantity if self.as_of < row.expires else 0
        return 0


def _safe_parquet(path):
    if any(part.is_symlink() or part.is_junction() for part in (path, *path.parents)):
        raise ValueError(f"Linked research data path: {path}")
    return pl.scan_parquet(path)


def load_dev(start, end, tickers, *, minutes=1, rank=40):
    """Load development bars only. Larger bars keep incomplete buckets out."""
    if not DEV_START <= start <= end <= DEV_END or minutes not in (1, 5, 15, 60):
        raise ValueError("Invalid development range or interval")
    tickers = tuple(sorted(set(tickers)))
    if not tickers or any(not re.fullmatch(r"[A-Z0-9_]+", ticker) for ticker in tickers):
        raise ValueError("Invalid ticker selection")
    paths = [PROCESSED / "bars_1m" / str(year) / f"{ticker}.parquet"
             for year in range(start.year, end.year + 1) for ticker in tickers]
    scans = [_safe_parquet(path) for path in paths if path.is_file()]
    if not scans:
        raise ValueError("No matching development bars")
    source = pl.concat(scans).filter(
        pl.col("session_date").is_between(start, end), pl.col("session_phase") == "main",
    ).select("secid", "ts_utc", "open", "high", "low", "close", "volume_shares",
             "value_rub", "is_synthesized")
    if minutes > 1:
        # Each ticker/year shard is ordered by the downloader and validated in the manifest build.
        # A bucket belongs to one shard, so first/last preserve its open/close without a global sort.
        source = (source.with_columns(pl.col("ts_utc").dt.truncate(f"{minutes}m"))
            .group_by("secid", "ts_utc")
            .agg(pl.col("open").first(), pl.col("high").max(), pl.col("low").min(),
                 pl.col("close").last(), pl.col("volume_shares").sum(), pl.col("value_rub").sum(),
                 pl.col("is_synthesized").any(), pl.len().alias("sample_count"))
            .filter(pl.col("sample_count") == minutes).drop("sample_count"))
    span = timedelta(minutes=minutes)
    bars = tuple(Bar(ticker, ts, ts + span, *values)
                 for ticker, ts, *values in source.sort("ts_utc", "secid").collect().iter_rows())
    universe = _safe_parquet(PROCESSED / "universe_pit_top50.parquet").collect()
    groups = defaultdict(list)
    sector_history = defaultdict(list)
    memberships = _safe_parquet(PROCESSED / "sector_membership.parquet").collect()
    for row in memberships.sort("tradedate", "indexid").iter_rows(named=True):
        sector_history[row["secid"]].append((str(row["tradedate"]), row["indexid"]))
    daily = (_safe_parquet(PROCESSED / "stocks_daily.parquet")
             .filter(pl.col("secid").is_in(tickers)).select("secid", "tradedate", "value")
             .sort("secid", "tradedate")
             .with_columns(pl.col("value").shift(1).rolling_mean(60, min_samples=20)
                           .over("secid").alias("adv")).drop_nulls("adv"))
    adv = tuple((ticker, date.fromisoformat(str(day)), value)
                for ticker, day, value in daily.select("secid", "tradedate", "adv").collect().iter_rows()
                if value > 0)
    for row in universe.filter(pl.col("liquidity_rank") <= rank).iter_rows(named=True):
        groups[str(row["effective_date"]), str(row["asof"])].append(row["secid"])
    snapshots = tuple(Universe(date.fromisoformat(day),
                               datetime.fromisoformat(asof).replace(tzinfo=MOSCOW) + timedelta(days=1),
                               tuple(sorted(set(group) & set(tickers))),
                               tuple((ticker, next((sector for ts, sector in reversed(sector_history[ticker])
                                                    if ts <= asof), "unknown"))
                                     for ticker in sorted(set(group) & set(tickers))))
                      for (day, asof), group in sorted(groups.items()))
    risk_free = _safe_parquet(PROCESSED / "risk_free_daily.parquet").select(
        "tradedate", "close").collect()
    rates = tuple((date.fromisoformat(str(day)), value / 100)
                  for day, value in risk_free.iter_rows() if value is not None)
    actions = _safe_parquet(PROCESSED / "dividends.parquet").collect()
    dividends = tuple(Dividend(
        row["secid"], date.fromisoformat(str(row["ex_div_date"])),
        (datetime.fromisoformat(row["published_at"]) if row.get("published_at")
         and datetime.fromisoformat(row["published_at"]).utcoffset() is not None
         else datetime.fromisoformat(row["published_date"]).replace(tzinfo=MOSCOW) + timedelta(days=1)),
        row["dividend_gross_rub"],
    ) for row in actions.iter_rows(named=True)
        if row.get("published_date") and row.get("ex_div_date") and row["currency"].upper() == "RUB"
        and row["secid"] in tickers)
    return Dataset(bars, snapshots, rates, dividends, adv=adv, _ordered_bars=True)


def load_forts_specs(tickers, path=PROCESSED / "forts_contracts.parquet"):
    """Build execution specifications only for contracts with populated archival fields."""
    requested = set(tickers)
    if not requested:
        return {}
    rows = (_safe_parquet(path).filter(pl.col("secid").is_in(sorted(requested))).collect()).to_dicts()
    specs = {}
    for row in rows:
        ticker = row["secid"]
        values = row["minstep"], row["stepprice"], row["initial_margin"]
        if ticker in specs or row["last_trade_date"] is None or any(
            value is None or value <= 0 for value in values
        ):
            raise ValueError(f"Unverified FORTS price step, margin or expiry: {ticker}")
        tick_size, tick_rub, margin = values
        specs[ticker] = Instrument(1, tick_rub / tick_size, True, margin)
    if specs.keys() != requested:
        raise ValueError("Missing requested FORTS contracts")
    return specs
