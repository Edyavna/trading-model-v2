"""Immutable contracts shared by the simulator and strategies."""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from math import isfinite

MOSCOW = timezone(timedelta(hours=3))


@dataclass(frozen=True, slots=True)
class Bar:
    secid: str
    start: datetime
    end: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int
    value_rub: float
    synthetic: bool = False

    def __post_init__(self):
        if (self.start.utcoffset() is None or self.end.utcoffset() is None
                or self.start >= self.end
                or not 0 < self.low <= min(self.open, self.close)
                <= max(self.open, self.close) <= self.high
                or not isfinite(self.high) or not isfinite(self.value_rub)
                or self.volume < 0 or self.value_rub < 0):
            raise ValueError("Invalid OHLCV interval")

    @property
    def tradable(self):
        return not self.synthetic and self.volume > 0 and self.value_rub > 0


@dataclass(frozen=True, slots=True)
class LotChange:
    secid: str
    board: str
    effective: date
    known: datetime
    lot: int
    source: str
    evidence_tier: str = "direct_publication"
    anchor_type: str | None = None

    def __post_init__(self):
        if (type(self.lot) is not int or self.lot <= 0 or self.board != "TQBR"
                or self.known.utcoffset() is None
                or self.evidence_tier not in {"direct_publication", "verified_stationary_baseline"}
                or self.evidence_tier == "direct_publication" and self.anchor_type is not None
                or self.evidence_tier == "verified_stationary_baseline"
                and self.anchor_type not in {"moex_lot_before", "moex_dra_2025", "stationary_volume_gcd"}):
            raise ValueError("Invalid equity lot event")


@dataclass(frozen=True, slots=True)
class Instrument:
    lot: int
    multiplier: float = 1.0
    futures: bool = False
    margin_per_unit: float = 0.0

    def __post_init__(self):
        if (type(self.lot) is not int or self.lot < 1 or self.multiplier <= 0 or self.margin_per_unit < 0
                or not isfinite(self.multiplier) or not isfinite(self.margin_per_unit)
                or (self.futures and self.margin_per_unit == 0)):
            raise ValueError("Invalid lot, multiplier or margin")


@dataclass(frozen=True, slots=True)
class Universe:
    effective: date
    known: datetime
    tickers: tuple[str, ...]
    sectors: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class Dividend:
    secid: str
    ex_date: date
    known: datetime | None
    amount: float
    record_date: date | None = None
    payout_date: date | None = None
    short_debit_date: date | None = None

    def __post_init__(self):
        if (not isfinite(self.amount) or self.amount <= 0
                or self.known is not None and self.known.utcoffset() is None
                or any(d is not None and d < self.ex_date for d in (self.payout_date, self.short_debit_date))):
            raise ValueError("Invalid dividend amount, publication or settlement date")


@dataclass(frozen=True, slots=True)
class CashFundQuote:
    day: date
    close: float | None
    volume: int
    source_secid: str = "LQDT"

    def __post_init__(self):
        if (self.volume < 0 or self.close is None and self.volume
                or self.close is not None and (not isfinite(self.close) or self.close <= 0)):
            raise ValueError("Invalid cash-fund daily quote")

    @property
    def ts(self):
        return datetime.combine(self.day, time.max, MOSCOW)

    @property
    def tradable(self):
        return self.close is not None and self.volume > 0


@dataclass(frozen=True, slots=True)
class Split:
    secid: str
    effective: date
    new_shares: int
    old_shares: int
    known: datetime | None = None
    lot_after: int | None = None

    def __post_init__(self):
        if (type(self.new_shares) is not int or type(self.old_shares) is not int
                or min(self.new_shares, self.old_shares) <= 0
                or self.lot_after is not None and (type(self.lot_after) is not int or self.lot_after <= 0)
                or self.known is not None and self.known.utcoffset() is None):
            raise ValueError("Invalid split ratio, lot or publication timestamp")


@dataclass(frozen=True, slots=True)
class ShortLimit:
    secid: str
    known: datetime
    expires: datetime
    quantity: int


@dataclass(frozen=True, slots=True)
class Settlement:
    ts: datetime
    secid: str
    price: float
    funding_per_unit: float = 0.0


@dataclass(frozen=True, slots=True)
class Roll:
    ts: datetime
    old: str
    new: str
    old_price: float
    new_price: float


@dataclass(frozen=True, slots=True)
class Delisting:
    ts: datetime
    secid: str
    haircut: float


@dataclass(frozen=True, slots=True)
class Signal:
    secid: str
    side: int
    score: float
    horizon_bars: int
    stop_pct: float | None = None
    take_pct: float | None = None

    def __post_init__(self):
        if self.side not in (-1, 0, 1) or not isfinite(self.score) or self.horizon_bars < 1:
            raise ValueError("Invalid signal")
        if any(value is not None and not 0 < value < 1
               for value in (self.stop_pct, self.take_pct)):
            raise ValueError("Stop and take must be positive fractions below one")


@dataclass(frozen=True, slots=True)
class OrderIntent:
    ts: datetime
    signal: Signal
    target_qty: int


@dataclass(frozen=True, slots=True)
class Fill:
    ts: datetime
    signal_ts: datetime
    secid: str
    qty: int
    price: float
    reference: float
    commission: float
    notional: float
    reason: str
    execution_source: str = "unknown"
