"""Rubledenominated ledger for shared spot and futures capital."""
from dataclasses import dataclass, replace
from datetime import datetime, time
from math import isfinite

from .types import MOSCOW, Split


@dataclass(frozen=True)
class AccountingConfig:
    target_aum_rub: float = 1_000_000
    borrow_spread: float = .03
    short_margin_fraction: float = 1.
    dividend_tax: float = .13
    tax_low: float = .13
    tax_high: float = .15
    tax_threshold: float = 2_400_000
    ruble_buffer_fraction: float = .15
    lqdt_haircut: float = .12
    overdraft_spread: float = .10
    apply_income_tax: bool = True

    def __post_init__(self):
        if (self.target_aum_rub <= 0 or not .15 <= self.ruble_buffer_fraction <= .20
                or not 0 <= self.lqdt_haircut < 1 or not 0 <= self.tax_low <= self.tax_high < 1
                or not 0 <= self.dividend_tax < 1
                or min(self.borrow_spread, self.short_margin_fraction, self.tax_threshold,
                       self.overdraft_spread) < 0):
            raise ValueError("Invalid accounting settings")


@dataclass(slots=True)
class Position:
    qty: int
    basis: float
    entry_price: float


class PortfolioLedger:
    def __init__(self, settings, instruments):
        self.settings = settings
        self.instruments = dict(instruments)
        self.cash_rub = settings.target_aum_rub
        self.lqdt_rub = 0.
        self.benchmark = self.taxed_benchmark = self.cash_rub
        self.benchmark_taxable = 0.
        self.positions = {}
        self.marks = {}
        self.accrued_borrow_rub = self.accrued_rf_rub = self.total_fees_rub = 0.
        self.total_dividends_rub = self.realized_pnl_rub = self.taxable = self.tax_paid = 0.
        self.overdraft_rub = 0.
        self.margin_shortfall_rub = 0.
        self.cashflows = []
        self.day = None
        self.applied_splits = {}
        self.applied_dividends = {}

    def quantity(self, ticker):
        position = self.positions.get(ticker)
        return position.qty if position else 0

    def quantities(self):
        return {ticker: position.qty for ticker, position in self.positions.items()}

    def equity(self, overrides=None):
        overrides = overrides or {}
        value = self.cash_rub + self.lqdt_rub
        for ticker, position in self.positions.items():
            spec = self.instruments[ticker]
            mark = overrides.get(ticker, self.marks[ticker])
            value += position.qty * (mark - (position.basis if spec.futures else 0)) * spec.multiplier
        return value

    def margin(self, excluding=None):
        value = 0.
        for ticker, position in self.positions.items():
            if ticker == excluding:
                continue
            spec = self.instruments[ticker]
            if spec.futures:
                value += abs(position.qty) * spec.margin_per_unit
            elif position.qty < 0:
                # Reserve the short proceeds plus the broker collateral haircut.
                value += abs(position.qty) * self.marks[ticker] * (1 + self.settings.short_margin_fraction)
        return value

    def tax_for(self, pnl):
        taxable = max(0., pnl)
        threshold = self.settings.tax_threshold
        return (min(taxable, threshold) * self.settings.tax_low
                + max(0., taxable - threshold) * self.settings.tax_high
                if self.settings.apply_income_tax else 0.)

    def tax_due(self):
        return self.tax_for(self.taxable)

    def annual_tax(self):
        self.taxed_benchmark -= self.tax_for(self.benchmark_taxable)
        self.benchmark_taxable = 0.
        debit = self.tax_due()
        self.cash_rub -= debit
        self.tax_paid += debit
        self.taxable = 0.

    def apply_split(self, event: Split):
        key = event.secid, event.effective
        terms = event.new_shares, event.old_shares, event.lot_after
        if key in self.applied_splits:
            if self.applied_splits[key] != terms:
                raise ValueError(f"{event.secid} {event.effective}: conflicting split terms")
            return False
        spec = self.instruments[event.secid]
        if spec.futures:
            raise ValueError(f"{event.secid}: equity split on futures contract")
        position = self.positions.get(event.secid)
        if position is not None:
            qty, remainder = divmod(position.qty * event.new_shares, event.old_shares)
            if remainder:
                raise ValueError(f"{event.secid} {event.effective}: fractional split entitlement "
                                 f"for {position.qty} shares requires verified broker treatment")
            price_factor = event.old_shares / event.new_shares
            position.qty = qty
            position.basis *= price_factor
            position.entry_price *= price_factor
            self.marks[event.secid] *= price_factor
        if event.lot_after is not None:
            self.instruments[event.secid] = replace(spec, lot=event.lot_after)
        self.applied_splits[key] = terms
        return True

    def start_day(self, day, rate, dividends=()):
        if not isfinite(rate) or rate <= -1:
            raise ValueError("Invalid daily cash benchmark rate")
        opening = datetime.combine(day, time(), MOSCOW)
        if self.day is not None:
            days = (day - self.day).days
            if days <= 0:
                raise ValueError("Session dates must advance")
            if self.day.year != day.year:
                self.annual_tax()
            factor = (1 + rate) ** (days / 365) - 1
            futures = any(self.instruments[ticker].futures for ticker in self.positions)
            buffer = self.settings.ruble_buffer_fraction * self.settings.target_aum_rub if futures else 0.
            free = max(0., self.cash_rub - self.margin() - buffer)
            cash_income = free * factor
            lqdt_income = self.lqdt_rub * factor
            income = cash_income + lqdt_income
            self.benchmark *= 1 + factor
            benchmark_income = self.taxed_benchmark * factor
            self.benchmark_taxable += benchmark_income
            self.taxed_benchmark += benchmark_income
            self.cash_rub += cash_income
            self.lqdt_rub += lqdt_income
            self.accrued_rf_rub += income
            self.taxable += income
            if self.cash_rub < 0:
                charge = -self.cash_rub * max(0., rate + self.settings.overdraft_spread) * days / 365
                self.cash_rub -= charge
                self.overdraft_rub += charge
                self.taxable -= charge
            for ticker, position in self.positions.items():
                if position.qty < 0 and not self.instruments[ticker].futures:
                    debit = -position.qty * self.marks[ticker] * max(0., rate + self.settings.borrow_spread) * days / 365
                    self.cash_rub -= debit
                    self.accrued_borrow_rub += debit
                    self.taxable -= debit
                    self.cashflows.append((opening, ticker, "borrow", -debit))
        if not any(self.instruments[ticker].futures for ticker in self.positions):
            self.cash_rub += self.lqdt_rub
            self.lqdt_rub = 0.
        for event in dividends:
            if event.ex_date != day:
                raise ValueError(f"{event.secid}: dividend passed on a date other than ex-date")
            key = event.secid, event.record_date or event.ex_date
            terms = event.ex_date, event.amount
            if key in self.applied_dividends:
                if self.applied_dividends[key] != terms:
                    raise ValueError(f"{event.secid} {key[1]}: conflicting dividend terms")
                continue
            self.applied_dividends[key] = terms
            qty = self.quantity(event.secid)
            if qty and not self.instruments[event.secid].futures:
                cash = qty * event.amount * (1 - self.settings.dividend_tax if qty > 0 else 1)
                self.cash_rub += cash
                self.total_dividends_rub += cash
                self.cashflows.append((opening, event.secid, "dividend", cash))
        self.day = day

    def can_open(self, fill):
        spec = self.instruments[fill.secid]
        cash = self.cash_rub - fill.commission
        if spec.futures:
            buffer = self.settings.ruble_buffer_fraction * self.settings.target_aum_rub
            collateral = (self.lqdt_rub + max(0., cash - buffer)) * (1 - self.settings.lqdt_haircut)
            return cash > 0 and collateral >= self.margin() + abs(fill.qty) * spec.margin_per_unit
        reserve = (self.settings.ruble_buffer_fraction * self.settings.target_aum_rub
                   if self.lqdt_rub else 0.)
        usable = cash - max(reserve, self.margin())
        if fill.qty > 0:
            return usable >= fill.notional
        return usable >= fill.notional * self.settings.short_margin_fraction

    def apply(self, fill):
        ticker = fill.secid
        spec = self.instruments[ticker]
        previous = self.positions.get(ticker)
        old_qty = previous.qty if previous else 0
        new_qty = old_qty + fill.qty
        if (not fill.qty or fill.qty % spec.lot or not isfinite(fill.price) or fill.price <= 0
                or (old_qty * new_qty < 0)):
            raise ValueError("Invalid fill or reversal without closing leg")
        realized = 0.
        self.cash_rub -= fill.commission
        self.total_fees_rub += fill.commission
        self.marks[ticker] = fill.price
        if not spec.futures:
            self.cash_rub -= fill.qty * fill.price * spec.multiplier
        if old_qty * fill.qty < 0:
            realized = -fill.qty * (fill.price - previous.basis) * spec.multiplier
            if spec.futures:
                self.cash_rub += realized
            previous.qty = new_qty
        elif new_qty:
            basis = (old_qty * (previous.basis if previous else 0) + fill.qty * fill.price) / new_qty
            self.positions[ticker] = Position(new_qty, basis, basis)
        if not new_qty:
            self.positions.pop(ticker, None)
        if spec.futures and old_qty == 0 and self.lqdt_rub == 0:
            reserve = self.settings.ruble_buffer_fraction * self.settings.target_aum_rub
            parked = max(0., self.cash_rub - reserve)
            self.cash_rub -= parked
            self.lqdt_rub += parked
        self.realized_pnl_rub += realized
        self.taxable += realized - fill.commission
        return realized

    def settle(self, event):
        position = self.positions.get(event.secid)
        if position is None:
            return
        spec = self.instruments[event.secid]
        if not spec.futures or event.price <= 0:
            raise ValueError("Invalid clearing mark")
        variation = position.qty * (event.price - position.basis) * spec.multiplier
        funding = -position.qty * event.funding_per_unit
        self.cash_rub += variation + funding
        self.taxable += variation + funding
        self.realized_pnl_rub += variation
        position.basis = event.price
        self.marks[event.secid] = event.price
        self.margin_shortfall_rub = max(self.margin_shortfall_rub, max(0., -self.cash_rub))
        self.cashflows.append((event.ts, event.secid, "variation_margin", variation))
        if funding:
            self.cashflows.append((event.ts, event.secid, "funding", funding))
