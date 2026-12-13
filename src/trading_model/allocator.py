"""Convert ranked signals into lot-sized orders with shared exposure limits."""
from dataclasses import dataclass
from math import floor

from .types import OrderIntent


def known_sector(sectors, ticker):
    label = sectors.get(ticker)
    return label if label and label.strip().lower() not in {"", "unknown"} else None


@dataclass(frozen=True)
class AllocationConfig:
    position_weight: float = .1
    max_gross_exposure: float = 1.
    max_net_exposure: float = 1.
    max_sector_exposure: float = .3

    def __post_init__(self):
        if min(self.position_weight, self.max_gross_exposure, self.max_net_exposure,
               self.max_sector_exposure) <= 0:
            raise ValueError("Exposure limits must be positive")


class PortfolioAllocator:
    def __init__(self, config):
        self.config = config

    def orders(self, ctx, signals, ledger, specifications, reserved):
        cfg = self.config
        equity = ledger.equity()
        if equity <= 0:
            return []
        marks = ledger.marks
        held = {ticker: qty * marks[ticker] * specifications[ticker].multiplier
                for ticker, qty in ledger.quantities().items()}
        sectors = ctx.sectors()
        universe = set(ctx.universe())
        orders = []
        seen = set(reserved)
        for signal in sorted(signals, key=lambda row: (-abs(row.score), row.secid, row.side)):
            ticker = signal.secid
            if ticker in seen or ticker not in specifications:
                continue
            seen.add(ticker)
            current = ledger.quantity(ticker)
            if signal.side == 0:
                if current:
                    orders.append(OrderIntent(ctx.as_of, signal, 0))
                continue
            if current or ticker not in universe:
                continue
            bars = ctx.bars(ticker)
            if not bars or bars[-1].end != ctx.as_of:
                continue
            spec = specifications[ticker]
            sector = known_sector(sectors, ticker)
            sector_used = sum(abs(value) for key, value in held.items() if known_sector(sectors, key) == sector)
            budget = min(equity * cfg.position_weight,
                         equity * cfg.max_gross_exposure - sum(map(abs, held.values())),
                         equity * cfg.max_net_exposure - signal.side * sum(held.values()),
                         equity * cfg.max_sector_exposure - sector_used if sector is not None else float("inf"))
            unit = bars[-1].close * spec.multiplier
            qty = max(0, floor(budget / (unit * spec.lot)) * spec.lot)
            if signal.side < 0 and not spec.futures:
                qty = min(qty, ctx.short_limit(ticker) // spec.lot * spec.lot)
            if qty > 0:
                held[ticker] = signal.side * qty * unit
                orders.append(OrderIntent(ctx.as_of, signal, signal.side * qty))
        return orders
