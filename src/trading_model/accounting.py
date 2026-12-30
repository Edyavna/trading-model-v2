"""Rubledenominated ledger for shared spot and futures capital."""
from bisect import bisect_right
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from math import ceil, floor, isfinite

from .margin_tariffs import load_historical_tariffs, load_margin_tariffs
from .types import MOSCOW, Instrument, Split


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
    dividend_policy: str = "strict_confirmed"
    short_dividend_tax_deductible: bool = False
    short_dividend_tax_basis: str | None = None
    margin_mode: str = "historical"
    margin_plan: str = "investor"
    historical_tariff_path: str | None = None
    maintenance_margin_fraction: float = .75
    spot_long_initial_margin: float | None = None
    cash_mode: str = "zero"
    lqdt_commission_bps: float = 4.
    lqdt_half_spread_bps: float = 8.
    lqdt_tax_rate: float = .13
    lqdt_settlement_sessions: int = 1
    lqdt_participation: float = .02
    require_workday_for_estimate: bool = False

    segregated_im: bool = False

    def __post_init__(self):
        if (self.target_aum_rub <= 0 or not .15 <= self.ruble_buffer_fraction <= .20
                or not 0 <= self.lqdt_haircut < 1 or not 0 <= self.tax_low <= self.tax_high < 1
                or not 0 <= self.dividend_tax < 1
                or self.dividend_policy not in {"strict_confirmed", "statutory_lag"}
                or self.short_dividend_tax_deductible and not (self.short_dividend_tax_basis or "").strip()
                or self.margin_mode not in {"historical", "tariff_scenario", "legacy"}
                or self.margin_plan not in {"investor", "trader", "premium"}
                or self.cash_mode not in {"cash_zero", "zero", "lqdt", "legacy_rusfar"}
                or not 0 < self.maintenance_margin_fraction <= 1
                or self.spot_long_initial_margin is not None and not 0 < self.spot_long_initial_margin <= 1
                or not 0 <= self.lqdt_tax_rate < 1
                or not 0 < self.lqdt_participation <= 1
                or type(self.lqdt_settlement_sessions) is not int or self.lqdt_settlement_sessions < 1
                or any(not isfinite(x) or not 0 <= x < 10_000
                       for x in (self.lqdt_commission_bps, self.lqdt_half_spread_bps))
                or min(self.borrow_spread, self.short_margin_fraction, self.tax_threshold,
                       self.overdraft_spread) < 0):
            raise ValueError("Invalid accounting settings")


@dataclass(slots=True)
class Position:
    qty: int
    basis: float
    entry_price: float


@dataclass(frozen=True)
class DividendClaim:
    secid: str
    amount: float
    payment_day: date | None
    estimated: bool = False


class PortfolioLedger:
    def __init__(self, settings, instruments, *, business_days=()):
        self.settings = settings
        self.instruments = dict(instruments)
        self.cash_rub = settings.target_aum_rub
        self.lqdt_rub = 0.
        self.fund_turnover = self.fund_spread = 0.
        self.lqdt_units = 0
        self.lqdt_mark = 0.
        self.lqdt_basis_rub = 0.
        self.lqdt_realized_year_rub = 0.
        self.lqdt_realized_rub = self.lqdt_fees_rub = 0.
        self.lqdt_pending_sales = []
        self.lqdt_order = 0
        self.lqdt_cash_target = 0.
        self.lqdt_last_quote = None
        self.cash_session_number = 0
        self.tax_liability_rub = 0.
        self.dividend_receivable_rub = self.dividend_payable_rub = 0.
        self.short_dividend_expense_rub = 0.
        self.dividend_cash_rub = 0.
        self.dividend_claims = []
        self.business_days = tuple(sorted(set(business_days)))
        if settings.dividend_policy == "statutory_lag" and not self.business_days:
            raise ValueError("Statutory dividend lag requires an explicit Russian business-day calendar")
        self.tariffs = ()
        if settings.margin_mode == "tariff_scenario":
            self.tariffs = (load_margin_tariffs(),)
        elif settings.margin_mode == "historical":
            self.tariffs = load_historical_tariffs(settings.historical_tariff_path)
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
        value = (self.cash_rub + self.lqdt_rub + self.lqdt_pending_rub
                 + self.dividend_receivable_rub - self.dividend_payable_rub - self.tax_liability_rub)
        for ticker, position in self.positions.items():
            spec = self.instruments[ticker]
            mark = overrides.get(ticker, self.marks[ticker])
            value += position.qty * (mark - (position.basis if spec.futures else 0)) * spec.multiplier
        return value

    def margin(self, excluding=None, *, maintenance=False):
        value = 0.
        fraction = self.settings.maintenance_margin_fraction if maintenance else 1.
        for ticker, position in self.positions.items():
            if ticker == excluding:
                continue
            spec = self.instruments[ticker]
            if spec.futures:
                value += abs(position.qty) * spec.margin_per_unit * fraction
            elif position.qty < 0:
                # Reserve the short proceeds plus the broker collateral haircut.
                value += abs(position.qty) * self.marks[ticker] * (1 + self.settings.short_margin_fraction * fraction)
        return value

    def tax_for(self, pnl):
        taxable = max(0., pnl)
        threshold = self.settings.tax_threshold
        return (min(taxable, threshold) * self.settings.tax_low
                + max(0., taxable - threshold) * self.settings.tax_high
                if self.settings.apply_income_tax else 0.)

    def liquidation_tax_increment(self, spot_gain):
        """Additional progressive tax only, leaving settled years and booked tax intact."""
        base = self.taxable + max(0., self.lqdt_realized_year_rub)
        gain = spot_gain + self.lqdt_rub - self.lqdt_basis_rub
        return max(0., self.tax_for(base + gain) - self.tax_for(base))

    def tax_due(self):
        fund = (max(0., self.lqdt_realized_year_rub) * self.settings.lqdt_tax_rate
                if self.settings.apply_income_tax else 0.)
        return self.tax_for(self.taxable) + fund

    def _pay_tax_liability(self):
        paid = min(self.tax_liability_rub, max(0., self.cash_rub - self.dividend_payable_rub))
        self.tax_liability_rub -= paid
        self.cash_rub -= paid
        self.tax_paid += paid

    def annual_tax(self):
        self.taxed_benchmark -= self.tax_for(self.benchmark_taxable)
        self.benchmark_taxable = 0.
        self.tax_liability_rub += self.tax_due()
        self.taxable = self.lqdt_realized_year_rub = 0.
        self._pay_tax_liability()

    @property
    def lqdt_pending_rub(self):
        return sum(amount for _, amount in self.lqdt_pending_sales)

    def cash_reserve(self, *, futures_order=False):
        if self.settings.segregated_im:
            return 0.  # Cash sleeve includes full IM, no second reserve.
        active = (futures_order or self.settings.cash_mode == "lqdt" or self.lqdt_rub > 0
                  or any(self.instruments[ticker].futures for ticker in self.positions))
        return self.settings.ruble_buffer_fraction * self.settings.target_aum_rub if active else 0.

    def _cash_committed(self, margin, *, futures_order=False):
        collateral = 0. if self.settings.segregated_im else self.lqdt_rub * (1 - self.settings.lqdt_haircut)
        return (self.cash_reserve(futures_order=futures_order) + self.dividend_payable_rub
                + self.tax_liability_rub + self.tax_due() + max(0., margin - collateral))

    def available_cash(self):
        return max(0., self.cash_rub - self._cash_committed(self.margin()))

    def _spot_long_credit(self, *, maintenance=False, extra_value=0.):
        required = self.settings.spot_long_initial_margin
        if required is None:
            return 0.
        if maintenance:
            required *= self.settings.maintenance_margin_fraction
        value = sum(p.qty * self.marks[t] * self.instruments[t].multiplier
                    for t, p in self.positions.items() if p.qty > 0 and not self.instruments[t].futures)
        return (value + extra_value) * (1 - required)

    def maintenance_shortfall(self):
        margin = self.margin(maintenance=True)
        if margin <= 0. and self.cash_rub >= 0.:
            return 0.
        return max(0., self._cash_committed(margin) - self.cash_rub - self._spot_long_credit(maintenance=True))

    def check_margin(self):
        shortfall = self.maintenance_shortfall()
        self.margin_shortfall_rub = max(self.margin_shortfall_rub, shortfall)
        return shortfall

    def _daily_margin_fees(self, day):
        if self.day is None or self.settings.margin_mode == "legacy":
            return []
        short_notional = sum(-p.qty * self.marks[t] * self.instruments[t].multiplier
                             for t, p in self.positions.items() if p.qty < 0 and not self.instruments[t].futures)
        uncovered = max(0., -self.cash_rub) + short_notional
        if not uncovered:
            return []
        charges = []
        for offset in range(1, (day - self.day).days + 1):
            charge_day = self.day + timedelta(days=offset)
            if self.settings.margin_mode == "tariff_scenario":
                table = self.tariffs[0]
            else:
                table = next((t for t in self.tariffs if t.effective_from <= charge_day <= t.effective_through), None)
                if table is None:
                    raise ValueError(f"{charge_day}: uncovered position requires a dated margin tariff")
            charges.append((charge_day, table.daily_fee(self.settings.margin_plan, uncovered)))
        return charges

    def _apply_margin_fee(self, day, debit):
        if debit:
            self.cash_rub -= debit
            self.accrued_borrow_rub += debit
            self.taxable -= debit
            self.cashflows.append((datetime.combine(day, time(), MOSCOW), "", "margin_fee", -debit))

    def tariff_summary(self):
        return dict(margin_mode=self.settings.margin_mode, margin_plan=self.settings.margin_plan,
                    tariff_sources=[dict(source=row.source, as_of=row.as_of,
                                         effective_from=str(row.effective_from) if row.effective_from else None,
                                         effective_through=str(row.effective_through) if row.effective_through else None)
                                    for row in self.tariffs],
                    tariff_scope={
                        "historical": "dated broker schedule required for uncovered overnight balances",
                        "tariff_scenario": "published snapshot sensitivity, not a historical broker statement",
                        "legacy": "synthetic legacy funding for control fixtures",
                    }[self.settings.margin_mode],
                    borrowing_basis=("prior balance cash debit plus gross marked spot shorts, calendar days"
                                     if self.settings.margin_mode != "legacy" else "legacy RUSFAR plus spread"),
                    dividend_policy=self.settings.dividend_policy,
                    short_dividend_tax_deductible=self.settings.short_dividend_tax_deductible,
                    short_dividend_tax_basis=self.settings.short_dividend_tax_basis,
                    cash_mode=self.settings.cash_mode,
                    spot_long_initial_margin=self.settings.spot_long_initial_margin,
                    maintenance_basis="configured fraction of initial margin, cash reserves kept separate",
                    cash_fund_settlement_sessions=self.settings.lqdt_settlement_sessions)

    def apply_lot_change(self, event):
        spec = self.instruments.get(event.secid)
        if spec is not None and spec.futures:
            raise ValueError("Equity lot on futures contract")
        self.instruments[event.secid] = (replace(spec, lot=event.lot) if spec else Instrument(event.lot))

    def transfer_ticker(self, old, new):
        """A dated 1:1 code change carries basis and mark, without a fill."""
        if old not in self.positions:
            return False
        if new in self.positions or any(self.instruments[t].futures for t in (old, new)):
            raise ValueError("Ambiguous ticker transfer")
        self.positions[new] = self.positions.pop(old)
        self.marks[new] = self.marks.pop(old)
        return True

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

    def start_day(self, day, rate, dividends=(), *, market_session=True):
        if not isfinite(rate) or rate <= -1:
            raise ValueError("Invalid daily cash benchmark rate")
        opening = datetime.combine(day, time(), MOSCOW)
        if self.day is not None:
            days = (day - self.day).days
            if days <= 0:
                raise ValueError("Session dates must advance")
            fees = self._daily_margin_fees(day)
            tax_year = self.day.year
            for charge_day, debit in fees:
                if charge_day.year != tax_year:
                    self.annual_tax()
                    tax_year = charge_day.year
                self._apply_margin_fee(charge_day, debit)
            if day.year != tax_year:
                self.annual_tax()
            factor = (1 + rate) ** (days / 365) - 1
            benchmark_income = self.taxed_benchmark * factor
            self.benchmark *= 1 + factor
            self.benchmark_taxable += benchmark_income
            self.taxed_benchmark += benchmark_income
            if self.settings.cash_mode == "legacy_rusfar":
                free = max(0., self.cash_rub - self.margin() - self.cash_reserve())
                cash_income, fund_income = free * factor, self.lqdt_rub * factor
                self.cash_rub += cash_income
                self.lqdt_rub += fund_income
                self.accrued_rf_rub += cash_income + fund_income
                self.taxable += cash_income + fund_income
            if self.settings.margin_mode == "legacy":
                self._legacy_borrow(opening, rate, days)
        self.day = day
        if market_session:
            self.cash_session_number += 1
            settled, self.lqdt_pending_sales = (
                [row for row in self.lqdt_pending_sales if row[0] <= self.cash_session_number],
                [row for row in self.lqdt_pending_sales if row[0] > self.cash_session_number],
            )
            self.cash_rub += sum(amount for _, amount in settled)
        if (self.settings.cash_mode == "legacy_rusfar"
                and not any(self.instruments[ticker].futures for ticker in self.positions)):
            self.cash_rub += self.lqdt_rub
            self.lqdt_rub = 0.
        self._accrue_dividends(day, opening, dividends)
        self._settle_dividends(day, opening, market_session)
        self._pay_tax_liability()
        self.check_margin()

    def _legacy_borrow(self, opening, rate, days):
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

    def _accrue_dividends(self, day, opening, dividends):
        for event in dividends:
            if event.ex_date != day:
                raise ValueError(f"{event.secid}: dividend passed on a date other than ex-date")
            key = event.secid, event.record_date or event.ex_date
            terms = event.ex_date, event.amount, event.payout_date, event.short_debit_date
            if key in self.applied_dividends:
                if self.applied_dividends[key] != terms:
                    raise ValueError(f"{event.secid} {key[1]}: conflicting dividend terms")
                continue
            self.applied_dividends[key] = terms
            qty = self.quantity(event.secid)
            if not qty or self.instruments[event.secid].futures:
                continue
            amount = qty * event.amount * (1 - self.settings.dividend_tax if qty > 0 else 1.)
            due = event.payout_date if qty > 0 else event.short_debit_date
            estimated = False
            if qty > 0:
                self.dividend_receivable_rub += amount
                if due is None and self.settings.dividend_policy == "statutory_lag" and event.record_date:
                    stop = bisect_right(self.business_days, event.record_date) + (25 if self.settings.require_workday_for_estimate else 24)
                    if stop < len(self.business_days):
                        due, estimated = self.business_days[stop], True
            else:
                self.dividend_payable_rub -= amount
                self.short_dividend_expense_rub -= amount
            self.dividend_claims.append(DividendClaim(event.secid, amount, due, estimated))
            self.total_dividends_rub += amount
            self.cashflows.append((opening, event.secid, "dividend", amount))

    def _settle_dividends(self, day, opening, market_session):
        unsettled = []
        for claim in self.dividend_claims:
            due = claim.payment_day
            wait = not market_session or (not self.settings.require_workday_for_estimate and due == day)
            if due is None or due > day or claim.estimated and wait:
                unsettled.append(claim)
                continue
            if claim.amount < 0 and self.settings.short_dividend_tax_deductible:
                self.taxable += claim.amount
            self.cash_rub += claim.amount
            self.dividend_cash_rub += claim.amount
            self.cashflows.append((opening, claim.secid, "dividend_cash", claim.amount))
        self.dividend_claims = unsettled
        self.dividend_receivable_rub = sum(claim.amount for claim in unsettled if claim.amount > 0)
        self.dividend_payable_rub = -sum(claim.amount for claim in unsettled if claim.amount < 0)

    def can_open(self, fill):
        if self.maintenance_shortfall() or self.tax_liability_rub:
            return False
        spec = self.instruments[fill.secid]
        cash = self.cash_rub - fill.commission
        margin = self.margin()
        if spec.futures:
            required = margin + abs(fill.qty) * spec.margin_per_unit
            return cash >= self._cash_committed(required, futures_order=True)
        usable = cash - self._cash_committed(margin)
        if fill.qty > 0:
            return usable + self._spot_long_credit(extra_value=fill.notional) >= fill.notional
        return usable >= fill.notional * self.settings.short_margin_fraction

    def request_lqdt_cash(self, amount):
        if self.settings.cash_mode == "lqdt":
            self.lqdt_cash_target = max(self.lqdt_cash_target, amount)
            self._schedule_lqdt()

    def _schedule_lqdt(self):
        if not self.lqdt_mark:
            return
        floor_cash = self._cash_committed(self.margin())
        deficit = max(floor_cash, self.lqdt_cash_target) - self.cash_rub - self.lqdt_pending_rub
        if deficit > 0:
            net_sale = self.lqdt_mark * (1 - self.settings.lqdt_half_spread_bps / 10_000)
            net_sale *= 1 - self.settings.lqdt_commission_bps / 10_000
            self.lqdt_order = -min(self.lqdt_units, ceil(deficit / net_sale))
        elif self.lqdt_cash_target or self.lqdt_pending_sales:
            self.lqdt_order = 0
        else:
            gross_buy = self.lqdt_mark * (1 + self.settings.lqdt_half_spread_bps / 10_000)
            gross_buy *= 1 + self.settings.lqdt_commission_bps / 10_000
            self.lqdt_order = max(0, floor(-deficit / gross_buy))

    def _sellable_lqdt_units(self):
        if self.settings.segregated_im:
            return self.lqdt_units
        cash_collateral = max(0., self.cash_rub - self.cash_reserve() - self.dividend_payable_rub
                              - self.tax_liability_rub - self.tax_due())
        required_fund_collateral = max(0., self.margin() - cash_collateral)
        pledged = ceil(required_fund_collateral / (self.lqdt_mark * (1 - self.settings.lqdt_haircut)))
        return max(0, self.lqdt_units - pledged)

    def observe_lqdt(self, quote):
        if self.settings.cash_mode != "lqdt":
            return
        if self.lqdt_last_quote is not None and quote.day <= self.lqdt_last_quote:
            raise ValueError("Cash-fund quotes must advance in time")
        self.lqdt_last_quote = quote.day
        if not quote.tradable:
            return
        self.lqdt_mark = quote.close
        cap = floor(quote.volume * self.settings.lqdt_participation)
        if self.lqdt_order > 0 and self.cash_rub >= self.lqdt_cash_target:
            price = quote.close * (1 + self.settings.lqdt_half_spread_bps / 10_000)
            unit_fee = price * self.settings.lqdt_commission_bps / 10_000
            qty = min(self.lqdt_order, cap, floor(self.available_cash() / (price + unit_fee)))
            if qty:
                cost = qty * (price + unit_fee)
                self.lqdt_units += qty
                self.fund_turnover += qty * price
                self.fund_spread += qty * abs(price - quote.close)
                self.lqdt_basis_rub += cost
                self.cash_rub -= cost
                self.total_fees_rub += qty * unit_fee
                self.lqdt_fees_rub += qty * unit_fee
                self.cashflows.append((quote.ts, quote.source_secid, "lqdt_buy", -cost))
        elif self.lqdt_order < 0:
            qty = min(-self.lqdt_order, cap, self._sellable_lqdt_units())
            if qty:
                price = quote.close * (1 - self.settings.lqdt_half_spread_bps / 10_000)
                fee = qty * price * self.settings.lqdt_commission_bps / 10_000
                basis = self.lqdt_basis_rub * qty / self.lqdt_units
                proceeds = qty * price - fee
                self.lqdt_units -= qty
                self.fund_turnover += qty * price
                self.fund_spread += qty * abs(price - quote.close)
                self.lqdt_basis_rub -= basis
                pnl = proceeds - basis
                self.lqdt_realized_year_rub += pnl
                self.realized_pnl_rub += pnl
                self.lqdt_realized_rub += pnl
                self.total_fees_rub += fee
                self.lqdt_fees_rub += fee
                self.lqdt_pending_sales.append(
                    (self.cash_session_number + self.settings.lqdt_settlement_sessions, proceeds))
                self.cashflows.append((quote.ts, quote.source_secid, "lqdt_sale_pending", proceeds))
        if self.settings.segregated_im and not self.lqdt_units:
            self.lqdt_cash_target = 0.
        self.lqdt_rub = self.lqdt_units * quote.close
        self._schedule_lqdt()
        self.check_margin()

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
        if (self.settings.cash_mode == "legacy_rusfar" and spec.futures
                and old_qty == 0 and self.lqdt_rub == 0):
            reserve = self.settings.ruble_buffer_fraction * self.settings.target_aum_rub
            parked = max(0., self.cash_rub - reserve)
            self.cash_rub -= parked
            self.lqdt_rub += parked
        self.realized_pnl_rub += realized
        self.taxable += realized - fill.commission
        self._pay_tax_liability()
        if self.cash_rub >= self.lqdt_cash_target:
            self.lqdt_cash_target = 0.
        self.check_margin()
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
        self._pay_tax_liability()
        self.check_margin()
        self.cashflows.append((event.ts, event.secid, "variation_margin", variation))
        if funding:
            self.cashflows.append((event.ts, event.secid, "funding", funding))
