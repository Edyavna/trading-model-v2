"""Costs, price triggers and bounded execution on historical bars."""
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date
from math import floor, isfinite, sqrt
from pathlib import Path

import polars as pl

from .types import MOSCOW, Fill

DEFAULT_PROFILE_PATH = Path("configs/calibrated_execution_profile.parquet")
HISTORICAL_STRICT = "historical_strict"
STRESS_CALIBRATION = "stress_calibration"


@dataclass(frozen=True)
class ExecutionConfig:
    signal_delay_bars: int = 1
    commission_bps: float = 4
    fixed_half_spread_bps: float = 8
    impact_coeff: float = .15
    max_participation_rate: float = .02
    spread_multiplier: float = 1
    extra_bps: float = 0
    opening_lookback_sessions: int = 20
    opening_min_sessions: int = 5
    l2_slippage_quantile: str = "p50"

    def __post_init__(self):
        if (self.signal_delay_bars < 1 or not 0 < self.max_participation_rate <= 1
                or type(self.opening_min_sessions) is not int or type(self.opening_lookback_sessions) is not int
                or not 1 <= self.opening_min_sessions <= self.opening_lookback_sessions
                or self.l2_slippage_quantile not in {"p50", "p90"}
                or min(self.commission_bps, self.fixed_half_spread_bps, self.impact_coeff,
                       self.spread_multiplier, self.extra_bps) < 0):
            raise ValueError("Invalid execution settings")


class ExecutionModel:
    def __init__(self, config, profile=None, observed_spread=None, adv=None, *,
                 calibration_mode=HISTORICAL_STRICT):
        if calibration_mode not in (HISTORICAL_STRICT, STRESS_CALIBRATION):
            raise ValueError(f"Unknown L2 calibration mode: {calibration_mode}")
        self.config = config
        self.calibration_mode = calibration_mode
        self.profile = profile or {}
        self.observed_spread = observed_spread or {}
        self.adv = adv or {}
        buckets = defaultdict(list)
        for key, row in self.profile.items():
            if len(key) == 4:
                buckets[key[:3]].append((key[3], row))
        self.buckets = {key: sorted(rows, key=lambda bucket: bucket[0]) for key, rows in buckets.items()}

    @staticmethod
    def load_profile(path=DEFAULT_PROFILE_PATH):
        if not path.is_file():
            return {}
        result = {}
        for row in pl.read_parquet(path).iter_rows(named=True):
            amount = row["amount_rub"]
            key = row["secid"], row["hour_msk"], row["side"], amount
            first, last = date.fromisoformat(str(row["first_session"])), date.fromisoformat(str(row["last_session"]))
            if (key in result or type(amount) is not int or amount <= 0 or first > last
                    or not 0 <= key[1] <= 23 or key[2] not in {"buy", "sell"}):
                raise ValueError(f"Invalid or duplicate L2 bucket: {key}")
            result[key] = row
        return result

    def select_calibration(self, secid, ts, side, order_notional_rub):
        local = ts.astimezone(MOSCOW)
        key = secid, local.hour, "buy" if side > 0 else "sell"
        if not self.profile:
            return None, "profile_missing"
        rows = self.buckets.get(key, ())
        if not rows:
            return None, "ticker_hour_side_uncovered"
        row = next((row for amount, row in rows if amount >= order_notional_rub), None)
        if row is None:
            return None, "above_max_order_bucket"
        if (self.calibration_mode == HISTORICAL_STRICT
                and date.fromisoformat(str(row["last_session"])) >= local.date()):
            return None, "profile_not_yet_available"
        slippage = row.get(f"slippage_bps_{self.config.l2_slippage_quantile}")
        if slippage is None or not isfinite(slippage) or slippage < 0:
            return None, "slippage_quantile_unavailable"
        depth = row.get("max_order_rub_l2")
        if depth is None or not isfinite(depth) or depth <= 0:
            return None, "depth_unavailable"
        return row, None

    def calibration(self, bar, side, order_notional_rub=None):
        if order_notional_rub is None:
            # Keep the no-size lookup for legacy callers with three-part keys.
            local = bar.start.astimezone(MOSCOW)
            row = self.profile.get((bar.secid, local.hour, "buy" if side > 0 else "sell"))
            if row:
                return row if date.fromisoformat(str(row["last_session"])) < local.date() else None
            order_notional_rub = 0.
        return self.select_calibration(bar.secid, bar.start, side, order_notional_rub)[0]

    def spread(self, bar, calibration=None):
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
        if not qty or not bar.tradable or turnover <= 0:
            return None
        cfg = self.config
        reference = bar.open if reference is None else reference
        side = 1 if qty > 0 else -1
        unit = reference * instrument.multiplier
        calibration, calibration_reason = self.select_calibration(
            bar.secid, at, side, abs(qty) * unit
        )
        cap = cfg.max_participation_rate * turnover - used_rub
        if calibration:
            cap = min(cap, calibration["max_order_rub_l2"] - used_rub)
        requested_lots = abs(qty) // instrument.lot
        actual = min(requested_lots, max(0, floor(cap / (unit * instrument.lot))))
        while actual > 0:
            filled = actual * instrument.lot
            participation = filled * unit / turnover
            if calibration:
                execution_source = (
                    "l2_profile" if self.calibration_mode == HISTORICAL_STRICT else "l2_profile_stress"
                )
                adjustment = calibration[f"slippage_bps_{cfg.l2_slippage_quantile}"] / 10_000
            else:
                execution_source = f"heuristic_fallback:{calibration_reason}"
                adjustment = cfg.spread_multiplier * (
                    self.spread(bar) / 10_000 + cfg.impact_coeff * sigma * sqrt(participation))
            adjustment += cfg.extra_bps / 10_000
            price = reference * (1 + side * adjustment)
            if price <= 0:
                raise ValueError("Execution cost exceeds price")
            notional = filled * price * instrument.multiplier
            if notional <= cap + 1e-8:
                return Fill(at, signal_ts, bar.secid, side * filled, price, reference,
                            notional * cfg.commission_bps / 10_000, notional, reason,
                            execution_source)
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
                    notional * self.config.commission_bps / 10_000, notional, reason,
                    execution_source="forced_fixed_spread")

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
        label: (replace(base, commission_bps=fee, spread_multiplier=mult,
                        l2_slippage_quantile="p90" if label == "STRESS_2X" else "p50"), borrow)
        for label, fee, mult, borrow in (
            ("OPTIMISTIC", 2, .5, .01), ("BASE_REALISTIC", 4, 1, .03), ("STRESS_2X", 6, 2, .06)
        )
    }
