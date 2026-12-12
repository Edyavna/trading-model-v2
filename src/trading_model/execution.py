"""Costs, price triggers and bounded execution on historical bars."""
from dataclasses import dataclass, replace
from math import floor, sqrt
from pathlib import Path

import polars as pl

from .types import MOSCOW, Fill


@dataclass(frozen=True)
class ExecutionConfig:
    signal_delay_bars: int = 1
    commission_bps: float = 4
    fixed_half_spread_bps: float = 8
    impact_coeff: float = .15
    max_participation_rate: float = .02
    spread_multiplier: float = 1
    extra_bps: float = 0

    def __post_init__(self):
        if (self.signal_delay_bars < 1 or not 0 < self.max_participation_rate <= 1
                or min(self.commission_bps, self.fixed_half_spread_bps, self.impact_coeff,
                       self.spread_multiplier, self.extra_bps) < 0):
            raise ValueError("Invalid execution settings")


class ExecutionModel:
    def __init__(self, config, profile=None, observed_spread=None, adv=None):
        self.config = config
        self.profile = profile or {}
        self.observed_spread = observed_spread or {}
        self.adv = adv or {}

    @staticmethod
    def load_profile(path=Path("configs/calibrated_execution_profile.parquet")):
        if not path.is_file():
            return {}
        result = {}
        for row in pl.read_parquet(path).iter_rows(named=True):
            key = row["secid"], row["hour_msk"], row["side"]
            result[key] = row
        return result

    def calibration(self, bar, side):
        local = bar.start.astimezone(MOSCOW)
        row = self.profile.get((bar.secid, local.hour, "buy" if side > 0 else "sell"))
        if row and str(row["last_session"]) < str(local.date()):
            return row
        return None

    def spread(self, bar, calibration):
        observed = self.observed_spread.get((bar.secid, bar.start))
        if observed is not None and observed[0] <= bar.start:
            return observed[1] / 2
        if calibration:
            return calibration["spread_bps_p50"] / 2
        adv = self.adv.get((bar.secid, bar.start.astimezone(MOSCOW).date()))
        if adv is None:
            return self.config.fixed_half_spread_bps
        base = 3 if adv > 5e9 else 6 if adv >= 1e9 else 12 if adv >= 3e8 else 25
        time = bar.start.astimezone(MOSCOW).time()
        return base * (2 if (time.hour == 10 and time.minute < 15) or time.hour >= 19 else 1)

    def market(self, bar, instrument, qty, signal_ts, *, reason="signal", reference=None,
               sigma=0., used_rub=0., at=None, opening_turnover_rub=0.):
        at = bar.start if at is None else at
        at_open = at == bar.start
        turnover = opening_turnover_rub if at_open else bar.value_rub
        if not qty or bar.synthetic or turnover <= 0 or (not at_open and not bar.tradable):
            return None
        cfg = self.config
        reference = bar.open if reference is None else reference
        side = 1 if qty > 0 else -1
        calibration = self.calibration(bar, side)
        unit = reference * instrument.multiplier
        cap = cfg.max_participation_rate * turnover - used_rub
        if calibration:
            cap = min(cap, calibration["max_order_rub_l2"] - used_rub)
        requested_lots = abs(qty) // instrument.lot
        actual = min(requested_lots, max(0, floor(cap / (unit * instrument.lot))))
        while actual > 0:
            filled = actual * instrument.lot
            participation = filled * unit / turnover
            adjustment = cfg.spread_multiplier * (
                self.spread(bar, calibration) / 10_000 + cfg.impact_coeff * sigma * sqrt(participation))
            adjustment += cfg.extra_bps / 10_000
            price = reference * (1 + side * adjustment)
            if price <= 0:
                raise ValueError("Execution cost exceeds price")
            notional = filled * price * instrument.multiplier
            if notional <= cap + 1e-8:
                return Fill(at, signal_ts, bar.secid, side * filled, price, reference,
                            notional * cfg.commission_bps / 10_000, notional, reason)
            actual = min(actual - 1, floor(cap / (price * instrument.multiplier * instrument.lot)))
        return None

    def forced(self, ts, ticker, instrument, qty, reference, reason):
        side = 1 if qty > 0 else -1
        bps = self.config.fixed_half_spread_bps * self.config.spread_multiplier + self.config.extra_bps
        price = reference * (1 + side * bps / 10_000)
        if price <= 0 or not qty:
            raise ValueError("Invalid forced order")
        notional = abs(qty) * price * instrument.multiplier
        return Fill(ts, ts, ticker, qty, price, reference,
                    notional * self.config.commission_bps / 10_000, notional, reason)

    @staticmethod
    def stop_or_take(bar, qty, entry, stop_pct, take_pct):
        side = 1 if qty > 0 else -1
        stop = entry * (1 - side * stop_pct) if stop_pct is not None else None
        take = entry * (1 + side * take_pct) if take_pct is not None else None
        adverse, favorable = (bar.low, bar.high) if qty > 0 else (bar.high, bar.low)
        if stop is not None and side * (adverse - stop) <= 0:
            price = bar.open if side * (bar.open - stop) < 0 else stop
            return "stop", price, price == bar.open
        if take is not None and side * (favorable - take) >= 0:
            return "take", take, False
        return None


def scenarios(base):
    return {
        label: (replace(base, commission_bps=fee, spread_multiplier=mult), borrow)
        for label, fee, mult, borrow in (
            ("OPTIMISTIC", 2, .5, .01), ("BASE_REALISTIC", 4, 1, .03), ("STRESS_2X", 6, 2, .06)
        )
    }
