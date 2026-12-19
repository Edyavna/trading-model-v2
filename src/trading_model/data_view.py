"""Point-in-time access to completed bars and published reference data."""
import json
import re
from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from fractions import Fraction
from math import isfinite
from pathlib import Path
from types import MappingProxyType

import polars as pl

from .minute_units import normalize_minutes, split_evidence, ticker_switch
from .types import (
    MOSCOW,
    Bar,
    CashFundQuote,
    Delisting,
    Dividend,
    Instrument,
    LotChange,
    Roll,
    Settlement,
    ShortLimit,
    Split,
    Universe,
)

DEV_START, DEV_END = date(2021, 1, 1), date(2025, 12, 31)
PROCESSED = Path("data/processed")


@dataclass(frozen=True)
class OpeningPlan:
    signal_ts: datetime
    day: date
    ranking: tuple[str, ...]
    prior: dict[str, tuple[float, float]]
    quotes: tuple[Bar, ...]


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
    splits: tuple[Split, ...] = ()
    cash_fund_quotes: tuple[CashFundQuote, ...] = ()
    business_days: tuple[date, ...] = ()
    forts_tickers: tuple[str, ...] = ()

    equity_lot_required: tuple[str, ...] = ()
    lot_changes: tuple[LotChange, ...] = ()

    openings: tuple[OpeningPlan, ...] = ()
    ticker_transfer: tuple[str, str, date, datetime] | None = None
    opening_audit: tuple = ()

    def slice_until(self, cutoff):
        local_day = cutoff.astimezone(MOSCOW).date()
        return replace(
            self, cash_fund_quotes=tuple(q for q in self.cash_fund_quotes if q.ts <= cutoff),
            openings=tuple(replace(p, quotes=tuple(q for q in p.quotes if q.start <= cutoff))
                                 for p in self.openings if p.day <= local_day),
            opening_audit=tuple(row for row in self.opening_audit
                                if datetime.fromisoformat(row["observed_at"]) <= cutoff),
            ticker_transfer=(self.ticker_transfer if self.ticker_transfer and
                             self.ticker_transfer[3] is not None and self.ticker_transfer[3] <= cutoff else None),
            bars=tuple(bar for bar in self.bars if bar.end <= cutoff),
            universes=tuple(item for item in self.universes if item.known <= cutoff),
            rates=tuple(item for item in self.rates if item[0] < cutoff.astimezone(MOSCOW).date()),
            dividends=tuple(item for item in self.dividends
                            if item.ex_date <= local_day or item.known is not None and item.known <= cutoff),
            lot_changes=tuple(event for event in self.lot_changes if event.effective <= local_day),
            splits=tuple(item for item in self.splits
                         if item.effective <= local_day or item.known is not None and item.known <= cutoff),
            short_limits=tuple(item for item in self.short_limits if item.known <= cutoff),
            settlements=tuple(item for item in self.settlements if item.ts <= cutoff),
            rolls=tuple(item for item in self.rolls if item.ts <= cutoff),
            delistings=tuple(item for item in self.delistings if item.ts <= cutoff),
            adv=tuple(item for item in self.adv if item[1] <= cutoff.astimezone(MOSCOW).date()),
        )

    def corrupt_after(self, cutoff):
        prefix = self.slice_until(cutoff)
        plans = tuple(replace(plan, quotes=tuple(
            q if q.start <= cutoff else replace(q, volume=0, synthetic=True)
            for q in plan.quotes)) for plan in self.openings)
        fund = tuple(q if q.ts <= cutoff else replace(q, volume=0, close=None)
                     for q in self.cash_fund_quotes)
        return replace(prefix, openings=plans, cash_fund_quotes=fund, bars=prefix.bars + tuple(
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
        self.splits = dataset.splits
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
        visible_dividends = (replace(row, payout_date=None, short_debit_date=None) for row in self.__index.dividends
                             if row.known is not None and row.known <= self.as_of)
        visible_splits = (row for row in self.__index.splits if row.known is not None and row.known <= self.as_of)
        return (*visible_dividends, *visible_splits)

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


def _published_at(row):
    if row.get("published_at"):
        timestamp = datetime.fromisoformat(row["published_at"])
        if timestamp.utcoffset() is not None:
            return timestamp
    if row.get("published_date"):
        return datetime.fromisoformat(row["published_date"]).replace(tzinfo=MOSCOW) + timedelta(days=1)
    return None


def load_dev_dividends(processed, start, end, tickers):
    actions = (_safe_parquet(processed / "dividends_reconciled.parquet")
               .filter(pl.col("secid").is_in(tickers)).collect())
    dividends = []
    keys = set()
    for row in actions.iter_rows(named=True):
        key = row["secid"], row["record_date"]
        if (key in keys or row["currency"] != "RUB"
                or row["evidence"] not in {"issuer", "two_public_sources"}):
            raise ValueError(f"Unverified or duplicate execution dividend: {key}")
        keys.add(key)
        ex_date, known = date.fromisoformat(row["ex_div_date"]), _published_at(row)
        if start <= ex_date <= end or known is not None and known.astimezone(MOSCOW).date() <= end:
            payout = row.get("payout_date")
            short_debit = row.get("short_debit_date")
            dividends.append(Dividend(row["secid"], ex_date, known, row["amount"],
                                      date.fromisoformat(row["record_date"]),
                                      date.fromisoformat(payout) if payout else None,
                                      date.fromisoformat(short_debit) if short_debit else None))
    return tuple(dividends)


def _load_dev_splits(end, tickers):
    splits = []
    for row in split_evidence():
        day, known = date.fromisoformat(row["date"]), _published_at(row)
        if row["secid"] in tickers and (day <= end or known is not None and known.astimezone(MOSCOW).date() <= end):
            ratio = Fraction(str(row["new_per_old"]))
            splits.append(Split(row["secid"], day, ratio.numerator, ratio.denominator,
                                known, row.get("lot_after")))
    return tuple(splits)


def _load_cash_fund(start, end):
    path = PROCESSED / "lqdt_daily.parquet"
    if not path.is_file():
        return ()
    rows = (_safe_parquet(path).filter(pl.col("tradedate").str.to_date().is_between(start, end))
            .select("tradedate", "close", "volume", "source_secid", "boardid").sort("tradedate").collect())
    if (rows["tradedate"].n_unique() != rows.height
            or rows.filter((pl.col("boardid") != "TQTF") | ~pl.col("source_secid").is_in(["VTBM", "LQDT"])).height):
        raise ValueError("Unexpected Dev cash-fund market, ticker or duplicate date")
    return tuple(CashFundQuote(date.fromisoformat(day), close, volume, ticker)
                 for day, close, volume, ticker, _ in rows.iter_rows())


LOT_PATH = Path(__file__).resolve().parents[2] / "configs" / "dev_equity_lots.json"


def read_lots(path=None):
    payload = json.loads((path or LOT_PATH).read_text(encoding="utf-8"))
    if payload.get("schema_version") != 2 or not isinstance(payload.get("events"), list):
        raise ValueError("Invalid equity lot catalog")
    events = []
    before = {}
    required = {"secid", "board", "effective_from", "source", "lot", "evidence_tier"}
    tiers = {"direct_publication", "verified_stationary_baseline"}
    anchors = {"moex_lot_before", "moex_dra_2025", "stationary_volume_gcd"}
    for row in payload["events"]:
        fields = set(row)
        if (not required <= fields or fields - required - {"lot_before", "published_at", "published_date", "anchor_type"}
                or len(fields & {"published_at", "published_date"}) != 1
                or not re.fullmatch(r"[A-Z0-9_]+", row["secid"] or "")
                or not re.fullmatch(r"(?:https://www[.]moex[.]com/n[0-9]+|https://iss[.]moex[.]com/iss/archives/files/stock_dra_trade_params_archive[.]json|dev_volume_gcd_2021_2025)", row["source"] or "")
                or row["evidence_tier"] not in tiers
                or row["evidence_tier"] == "direct_publication" and "anchor_type" in fields
                or row["evidence_tier"] == "verified_stationary_baseline" and row.get("anchor_type") not in anchors
                or row["evidence_tier"] == "direct_publication" and not re.fullmatch(r"https://www[.]moex[.]com/n[0-9]+", row["source"])
                or row.get("anchor_type") == "moex_lot_before" and not re.fullmatch(r"https://www[.]moex[.]com/n[0-9]+", row["source"])
                or row.get("anchor_type") == "moex_dra_2025" and row["source"] != "https://iss.moex.com/iss/archives/files/stock_dra_trade_params_archive.json"
                or row.get("anchor_type") == "stationary_volume_gcd" and row["source"] != "dev_volume_gcd_2021_2025"):

            raise ValueError("Invalid equity lot evidence")
        if "published_date" in row and not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", row["published_date"] or ""):
            raise ValueError("Invalid lot publication date")
        known = _published_at(row)
        prior = row.get("lot_before", 1)
        if known is None or type(prior) is not int or prior <= 0:
            raise ValueError("Invalid publication or previous lot")
        event = LotChange(row["secid"], row["board"], date.fromisoformat(row["effective_from"]),
                          known, row["lot"], row["source"], row["evidence_tier"], row.get("anchor_type"))
        events.append(event)
        before[event] = row.get("lot_before")
    # Each event ends the previous interval, even if its publication is late.
    events.sort(key=lambda e: (e.effective, e.secid))
    previous = {}
    seen = set()
    for event in events:
        prior = previous.get(event.secid)
        if event.evidence_tier == "verified_stationary_baseline" and event.secid in seen:
            raise ValueError(f"{event.secid}: stationary baseline must be first")
        if prior and (prior.effective == event.effective or before[event] not in (None, prior.lot)):
            raise ValueError(f"{event.secid}: duplicate or inconsistent lot history")
        if prior and prior.evidence_tier == "verified_stationary_baseline" and before[event] is not None and before[event] != prior.lot:
            raise ValueError(f"{event.secid}: baseline lot mismatch")
        previous[event.secid] = event
        seen.add(event.secid)
    return tuple(events)


def dev_lots(end, tickers, splits):
    # Retain earlier rows for decisions preceding the first execution bar.
    events = tuple(e for e in read_lots() if e.secid in tickers and e.effective <= end)
    for split in splits:
        at_split = next((e for e in reversed(events)
                         if e.secid == split.secid and e.effective <= split.effective), None)
        if at_split and split.lot_after is not None and at_split.lot != split.lot_after:
            raise ValueError(f"{split.secid}: inconsistent split lot")
    return events


def _dev_universes(tickers, rank, end):
    event = ticker_switch()
    old, new = event["old"], event["new"]
    switch = date.fromisoformat(event["effective_date"])
    published = _published_at(event)
    universe = _safe_parquet(PROCESSED / "universe_pit_top50.parquet").collect()
    groups = defaultdict(list)
    sector_history = defaultdict(list)
    memberships = _safe_parquet(PROCESSED / "sector_membership.parquet").collect()
    for row in memberships.sort("tradedate", "indexid").iter_rows(named=True):
        sector_history[row["secid"]].append((str(row["tradedate"]), row["indexid"]))
    for row in universe.filter(pl.col("liquidity_rank") <= rank).iter_rows(named=True):
        groups[str(row["effective_date"]), str(row["asof"])].append(row["secid"])
    snapshots = []
    boundary = datetime.combine(switch, datetime.min.time(), MOSCOW)
    ordered = sorted(groups.items())
    for i, ((day, asof), group) in enumerate(ordered):
        effective = date.fromisoformat(day)
        known = datetime.fromisoformat(asof).replace(tzinfo=MOSCOW) + timedelta(days=1)
        dates = [effective]
        if (old in group and (old in tickers or new in tickers) and effective < switch <= end
                and (i + 1 == len(ordered) or switch < date.fromisoformat(ordered[i + 1][0][0]))):
            dates.append(switch)
        for current in dates:
            members = set(group).intersection(tickers)
            versions = [(known, members)]
            if current < switch:
                members.discard(new)
            elif old in group and (old in tickers or new in tickers):
                members.discard(old)
                # A pre-switch snapshot cannot independently qualify the new code.
                if effective < switch:
                    members.discard(new)
                cutoff = max(known, boundary)
                # Retire the old code immediately, even when the link is unknown.
                versions = [(cutoff, members)]
                if new in tickers and new not in members and published is not None:
                    available = max(cutoff, published)
                    if available == cutoff:
                        versions.clear()
                    versions.append((available, members | {new}))
            for available, codes in versions:
                selected = tuple(sorted(codes))
                sectors = tuple((ticker, next((sector for ts, sector in reversed(sector_history[ticker])
                                               if ts <= asof), "unknown")) for ticker in selected)
                snapshots.append(Universe(current, available, selected, sectors))
    return tuple(snapshots)


def load_dev(start, end, tickers, *, minutes=1, rank=40, business_days=()):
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
    minutes_source = pl.concat(scans).filter(pl.col("session_date").is_between(start, end))
    event = ticker_switch()
    old, new = event["old"], event["new"]
    switch = date.fromisoformat(event["effective_date"])
    code, session = pl.col("secid"), pl.col("session_date")
    minutes_source = minutes_source.filter(
        ((code != new) | (session >= switch)) & ((code != old) | (session < switch)))
    source = normalize_minutes(minutes_source).filter(pl.col("session_phase") == "main").select("secid", "ts_utc", "open", "high", "low", "close", "volume_shares",
             "value_rub", "is_synthesized")
    if minutes > 1:
        source = (source.sort("secid", "ts_utc")
            .with_columns(pl.col("ts_utc").dt.truncate(f"{minutes}m"))
            .group_by("secid", "ts_utc")
            .agg(pl.col("open").first(), pl.col("high").max(), pl.col("low").min(),
                 pl.col("close").last(), pl.col("volume_shares").sum(), pl.col("value_rub").sum(),
                 pl.col("is_synthesized").any(), pl.len().alias("sample_count"))
            .filter(pl.col("sample_count") == minutes).drop("sample_count"))
    span = timedelta(minutes=minutes)
    bars = tuple(Bar(ticker, ts, ts + span, *values)
                 for ticker, ts, *values in source.sort("ts_utc", "secid").collect().iter_rows())
    daily = (_safe_parquet(PROCESSED / "stocks_daily.parquet")
             .filter(pl.col("secid").is_in(tickers)).select("secid", "tradedate", "value")
             .sort("secid", "tradedate")
             .with_columns(pl.col("value").shift(1).rolling_mean(60, min_samples=20)
                           .over("secid").alias("adv")).drop_nulls("adv"))
    adv = tuple((ticker, date.fromisoformat(str(day)), value)
                for ticker, day, value in daily.select("secid", "tradedate", "adv").collect().iter_rows()
                if value > 0)
    snapshots = _dev_universes(tickers, rank, end)
    risk_free = _safe_parquet(PROCESSED / "risk_free_daily.parquet").select(
        "tradedate", "close").collect()
    rates = tuple((date.fromisoformat(str(day)), value / 100)
                  for day, value in risk_free.iter_rows() if value is not None)
    dividends = load_dev_dividends(PROCESSED, start, end, tickers)
    splits = _load_dev_splits(end, tickers)
    return Dataset(bars, tuple(snapshots), rates, dividends, adv=adv, _ordered_bars=True, splits=splits,
                   equity_lot_required=tickers, lot_changes=dev_lots(end, tickers, splits),
                   cash_fund_quotes=_load_cash_fund(start, end), business_days=tuple(business_days))


def opening_schedule(calendar, first, *, step=10):
    i = calendar.index(first)
    if i < 61 or calendar != sorted(set(calendar)):
        raise ValueError("Invalid calendar or insufficient warmup")
    return calendar[i::step]


def _opening_quotes(days, codes, switch, archive):
    from .opening import opening_quotes

    rules = json.loads(Path("configs/dev_minute_units.json").read_text(encoding="utf-8-sig"))
    factors = {}
    ratios = {row["secid"]: row["new_per_old"] for row in split_evidence()}
    for t, (start, end) in rules["split_price_units"].items():
        factors.update({(t, d): ratios[t] for d in days if start <= str(d) <= end})
    for t, rule in rules["archive_price_units"].items():
        factors.update({(t, d): rule["multiply"] for d in days if rule["start"] <= str(d) <= rule["end"]})
    quotes = defaultdict(list)
    for year in sorted({d.year for d in days}):
        paths = [PROCESSED / "bars_1m" / str(year) / f"{t}.parquet" for t in sorted(codes)]
        frames = [_safe_parquet(p) for p in paths if p.is_file()]
        code, day = pl.col("secid"), pl.col("session_date")
        source = (pl.concat(frames).filter(day.is_in(days), ((code != "T") | (day >= switch)),
                                       ((code != "TCSG") | (day < switch)))
                 )
        rows = (source.select("secid", "ts_utc", "session_date", "open", "volume_shares",
                        "session_phase", "is_synthesized").collect())
        if rows.select("secid", "ts_utc").is_duplicated().any():
            raise ValueError("Duplicate opening inputs")
        # Separate retrospective measurements, never passed to execution.
        from .opening import first_opening_minutes
        archive_rows = normalize_minutes(source).with_columns(pl.col("session_date").alias("day")).collect()
        for row in first_opening_minutes(archive_rows).iter_rows(named=True):
            archive[row["day"], row["secid"]] = (row["open"], row["close"], row["value_rub"]/row["volume_shares"])
        for quote in opening_quotes(rows, factors):
            quotes[quote.start.astimezone(MOSCOW).date()].append(quote)
    return quotes


def opening_business_days():
    """Russian five-day production calendar over the frozen window, incl. working Saturdays."""
    holidays = {
        2022: {1104},
        2023: {223, 224, 308, 501, 508, 509, 612, 1106},
        2024: {223, 308, 429, 430, 501, 509, 510, 612, 1104, 1230, 1231},
        2025: {501, 502, 508, 509, 612, 613, 1103, 1104, 1231},
    }
    working = {date(2024, 4, 27), date(2024, 11, 2), date(2024, 12, 28), date(2025, 11, 1)}
    day = date(2022, 8, 26)
    while day <= date(2025, 12, 30):
        key = day.month*100 + day.day
        if day in working or (day.weekday() < 5 and key > 108 and key not in holidays[day.year]):
            yield day
        day += timedelta(days=1)


def load_opening_dev(rank_signal, *, daily_lqdt=False):
    """Build closing marks and scheduled first prints without minute Bar history."""
    def rows(name, columns):
        frame = _safe_parquet(PROCESSED / (name + ".parquet")).select(*columns).collect()
        if frame.select("secid", "tradedate").is_duplicated().any():
            raise ValueError(f"Duplicate daily key: {name}")
        return frame.iter_rows()

    start, end = date(2022, 8, 26), date(2025, 12, 30)
    benchmark = {date.fromisoformat(d): (o, c) for t, d, o, c in
                 rows("indices_daily", ["secid", "tradedate", "open", "close"])
                 if t == "MCFTR" and d <= str(end)}
    calendar = sorted(benchmark)
    days = opening_schedule(calendar, start)
    sessions = calendar[calendar.index(start):]
    if daily_lqdt:
        days = sessions
    if len(sessions) != 854 or sessions[-1] != end:
        raise ValueError("Unexpected MCFTR coverage")
    switch = ticker_switch()
    boundary = date.fromisoformat(switch["effective_date"])
    known = _published_at(switch)
    if known is None or known.date() > boundary or switch["source"] != "https://www.moex.com/n74886":
        raise ValueError("Unverified ticker publication")
    codes = {e.secid for e in read_lots()}
    universes = _dev_universes(codes, 40, end)
    index = MarketIndex(Dataset((), universes))
    signals = {d: datetime.combine(calendar[calendar.index(d)-1], datetime.max.time(), MOSCOW) for d in days}
    members = {d: index.universe_at(ts).tickers for d, ts in signals.items()}
    if any(len(group) != 40 for group in members.values()):
        raise ValueError("Incomplete PIT universe")
    codes = tuple(sorted(set().union(*members.values())))
    rates = tuple((date.fromisoformat(d), c/100) for t, d, c in
                  rows("risk_free_daily", ["secid", "tradedate", "close"]) if t == "RUSFAR" and (c or daily_lqdt and c is not None))
    business = tuple(opening_business_days())
    adjusted = {(t, date.fromisoformat(d)): c for t, d, c in
                rows("stocks_daily_adjusted", ["secid", "tradedate", "close"]) if t in codes and c and c > 0}
    daily = defaultdict(dict)
    for t, d, c, value in rows("stocks_daily", ["secid", "tradedate", "close", "value"]):
        day = date.fromisoformat(d)
        if t in codes and c and c > 0 and not (t == "T" and day < boundary or t == "TCSG" and day >= boundary):
            daily[day][t] = (c, value or 0.)
    archive = {}
    quotes = defaultdict(list)
    for offset in range(0, len(days), 50):
        quotes.update(_opening_quotes(days[offset:offset+50], codes, boundary, archive))
    dividends = load_dev_dividends(PROCESSED, start, end, codes)
    splits = _load_dev_splits(end, codes)
    audit = []
    from .opening import audit_first_print
    bars, plans, prior = [], [], {}
    for d in calendar:
        if d in signals:
            ranking = rank_signal(adjusted, calendar, calendar.index(d), members[d])
            for q in quotes[d]:
                if q.secid not in prior:
                    continue
                close = prior[q.secid][0]
                for split in splits:
                    if split.secid == q.secid and split.effective == d:
                        close *= split.old_shares / split.new_shares
                div = sum(e.amount for e in dividends if e.ex_date == d and e.secid == q.secid)
                price, last, vwap = archive[d, q.secid]
                ok = price == q.open and audit_first_print(price, last, vwap, close, div)
                if div or not ok:
                    audit.append(dict(day=str(d), secid=q.secid, ex_div_amount=div, valid=ok,
                                      observed_at=q.end.isoformat()))
            plans.append(OpeningPlan(signals[d], d, ranking, prior.copy(), tuple(quotes[d])))
        if d >= start:
            if not daily[d]:
                raise ValueError(f"Missing valuation session {d}")
            ts = datetime.combine(d, datetime.max.time(), MOSCOW)
            bars.extend(Bar(t, ts-timedelta(minutes=1), ts, c, c, c, c, 0, 0., True)
                        for t, (c, _) in sorted(daily[d].items()))
        if daily_lqdt:
            prior.clear()
        prior.update(daily[d])
    dataset = Dataset(tuple(bars), universes, rates, dividends, opening_audit=tuple(audit),
                      splits=splits, business_days=business, equity_lot_required=codes,
                      lot_changes=dev_lots(end, codes, splits), openings=tuple(plans),
                      ticker_transfer=("TCSG", "T", boundary, known), _ordered_bars=True)
    if daily_lqdt:
        fund = tuple(q for q in _load_cash_fund(start, end) if q.day in signals)
        if not fund:
            raise ValueError("Missing cash fund")
        return replace(dataset, cash_fund_quotes=fund), benchmark
    return dataset, {d: benchmark[d] for d in sessions}


FORTS_FROZEN = "FORTS track frozen pending a verified dated historical source"
FORTS_FIELDS = ("minstep", "stepprice", "initial_margin")


def load_forts_specs(tickers, path=PROCESSED / "forts_contracts.parquet", *, start=None, end=None):
    """Require verified, gap-free coverage and constant execution terms for this run."""
    requested = sorted(set(tickers))
    if not requested:
        return {}

    def reject(ticker, reason):
        raise ValueError(f"{FORTS_FROZEN}: {ticker}, {start}..{end}: {reason}")

    if start is None or end is None or not DEV_START <= start <= end <= DEV_END:
        reject(", ".join(requested), "explicit Dev period required")
    if not path.is_file():
        reject(", ".join(requested), f"missing inventory for {', '.join(FORTS_FIELDS)}")
    rows = (_safe_parquet(path).filter(pl.col("secid").is_in(requested)).collect()).to_dicts()
    by_ticker = defaultdict(list)
    for row in rows:
        by_ticker[row["secid"]].append(row)

    specs = {}
    for ticker in requested:
        intervals = []
        problems = set()
        for row in by_ticker[ticker]:
            values = tuple(row.get(field) for field in FORTS_FIELDS)
            missing = [field for field, value in zip(FORTS_FIELDS, values, strict=True)
                       if not isinstance(value, (int, float)) or not isfinite(value) or value <= 0]
            if missing:
                problems.update(missing)
                continue
            if row.get("spec_status") != "historical_verified" or not str(row.get("source") or "").strip():
                problems.add("verification/source")
                continue
            try:
                first, last, expiry = (date.fromisoformat(str(row.get(field)))
                                       for field in ("effective_from", "effective_to", "last_trade_date"))
            except ValueError:
                problems.add("dated coverage/last_trade_date")
                continue
            if first > last:
                problems.add("invalid dated coverage")
            elif first <= end and min(last, expiry) >= start:
                intervals.append((first, min(last, expiry), values))
        if not intervals or problems:
            reject(ticker, ", ".join(sorted(problems)) or f"no coverage for {', '.join(FORTS_FIELDS)}")
        cursor = start
        reference = intervals[0][2]
        for first, last, values in sorted(intervals):
            if first > cursor:
                reject(ticker, f"coverage gap from {cursor} for {', '.join(FORTS_FIELDS)}")
            if values != reference:
                reject(ticker, "changing tick or margin terms require a dated ledger")
            cursor = max(cursor, last + timedelta(days=1))
        if cursor <= end:
            reject(ticker, f"coverage gap from {cursor} for {', '.join(FORTS_FIELDS)}")
        tick, tick_rub, margin = reference
        specs[ticker] = Instrument(1, tick_rub / tick, True, margin)
    return specs
