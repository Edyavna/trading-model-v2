"""Deterministic event loop shared by development backtests."""
from collections import Counter, defaultdict, deque
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import datetime, time
from itertools import groupby
from math import ceil, floor
from numbers import Integral
from statistics import median

from .accounting import AccountingConfig, PortfolioLedger
from .allocator import AllocationConfig, PortfolioAllocator, known_sector
from .data_view import MarketIndex, PointInTimeMarketView
from .execution import ExecutionConfig, ExecutionModel
from .opening import valid_open
from .types import MOSCOW, OrderIntent, Signal


@dataclass(frozen=True)
class EngineConfig:
    accounting: AccountingConfig = AccountingConfig()
    execution: ExecutionConfig = ExecutionConfig()
    allocation: AllocationConfig = AllocationConfig()


@dataclass(frozen=True)
class TargetRebalance:
    signal_ts: datetime
    quantities: Mapping[str, int]


@dataclass(frozen=True)
class EquityPoint:
    ts: datetime
    close: float
    worst: float
    benchmark: float
    taxed_benchmark: float
    after_tax: float
    cash_rub: float
    lqdt_rub: float
    gross_rub: float
    net_rub: float
    dividend_receivable_rub: float = 0.
    dividend_payable_rub: float = 0.
    tax_liability_rub: float = 0.
    lqdt_units: int = 0
    lqdt_pending_rub: float = 0.
    margin_deficit_rub: float = 0.


@dataclass
class BacktestResult:
    signals: list
    fills: list
    equity: list
    cashflows: list
    counters: dict
    unresolved: dict
    initial_capital: float
    accounting: dict = field(default_factory=dict)
    terminal_positions: dict = field(default_factory=dict)
    trade_splits: tuple = ()
    skips: list = field(default_factory=list)


@dataclass(slots=True)
class Protection:
    signal: Signal
    opened: int
    signal_ts: datetime


class BacktestEngine:
    def __init__(self, config, instruments, execution_model=None):
        self.config = config
        self.instruments = dict(instruments)
        self.execution = execution_model or ExecutionModel(config.execution)
        self.allocator = PortfolioAllocator(config.allocation)

    def run(self, strategy, dataset):
        return self._run(strategy, dataset, {})

    def run_target_rebalances(self, dataset, rebalances: Mapping[datetime, TargetRebalance]):
        """Execute explicit long-only spot targets on named completed bars.

        This mode uses the observed close and completed-bar turnover. It models
        neither an order placed at the open nor a claim on opening liquidity.
        """
        for ts, rebalance in rebalances.items():
            if ts.utcoffset() is None or rebalance.signal_ts.utcoffset() is None or rebalance.signal_ts >= ts:
                raise ValueError("Target decision must precede its timezone-aware execution timestamp")
            for ticker, target in rebalance.quantities.items():
                spec = self.instruments.get(ticker)
                strict = ticker in dataset.equity_lot_required
                if ((spec is None and not strict) or (spec is not None and spec.futures) or not isinstance(target, Integral)
                        or isinstance(target, bool) or target < 0
                        or not strict and not dataset.splits and target % spec.lot):
                    raise ValueError(f"Invalid long-only spot target for {ticker}: {target}")
        return self._run(None, dataset, rebalances)

    def run_openings(self, dataset, *, candidate=False, regimes=None):
        """Long-only spot. One valuation batch per day, first prints separate from marks."""
        if (not dataset.openings or not dataset.equity_lot_required
                or any(i.futures or i.multiplier != 1 for i in self.instruments.values())
                or self.execution.profile or self.execution.adv or self.execution.observed_spread):
            raise ValueError("Expected dated spot lots and fixed opening spread")
        return self._run(None, dataset, {}, opening_candidate=candidate, regimes=regimes)

    def run_daily_targets(self, dataset, policy, sessions, im_fraction, *, all_in=False, with_pending=False):
        """Close decisions, next eligible close execution, daily clearing even between decisions."""
        if not 0 < im_fraction <= 1 or self.config.execution.signal_delay_bars != 1:
            raise ValueError("Invalid daily margin or delay")
        return self._run(None, dataset, {}, daily=(policy, frozenset(sessions), im_fraction, all_in, with_pending))

    def _run(self, strategy, dataset, rebalances, *, opening_candidate=None, regimes=None, daily=None):
        target = None
        ledger = PortfolioLedger(self.config.accounting, self.instruments, business_days=dataset.business_days)
        funded = bool(daily and not daily[3] and ledger.settings.cash_mode == "lqdt"
                      and all(not spec.futures for spec in ledger.instruments.values()))
        timeline = dataset.bars if dataset._ordered_bars else sorted(
            dataset.bars, key=lambda bar: (bar.end, bar.secid))
        index = MarketIndex(dataset, timeline)
        if not timeline:
            raise ValueError("Backtest requires bars")
        events = sorted((*dataset.settlements, *dataset.rolls, *dataset.delistings),
                        key=lambda row: row.ts)
        dividends = defaultdict(list)
        for event in dataset.dividends:
            dividends[event.ex_date].append(event)
        book = _Simulation(self, ledger, events)
        book.lots = {ticker: [] for ticker in dataset.equity_lot_required}
        lot_days = defaultdict(list)
        for event in sorted(dataset.lot_changes, key=lambda e: (e.effective, e.secid)):
            if event.secid in book.lots:
                book.lots[event.secid].append(event)
                lot_days[event.effective].append(event)
        splits = defaultdict(list)
        for event in dataset.splits:
            if event.secid in ledger.instruments or event.secid in book.lots:
                splits[event.effective].append(event)
        action_days = deque(sorted(splits.keys() | dividends.keys() | lot_days.keys()))

        def actions(day):
            for event in splits[day]:
                # In strict mode only the dated catalog can grant an executable lot.
                if event.secid in ledger.instruments:
                    book.apply_split(replace(event, lot_after=None) if event.secid in book.lots else event)
                else:
                    book.split_dates[event.secid] = event.effective
            for event in lot_days[day]:
                book.change_lot(event)

        def start_day(day, *, market_session):
            actions(day)
            rate_day = book.equity[-1].ts.astimezone(MOSCOW).date() if opening_candidate is not None and book.equity else day
            risk_free = index.risk_free_before(rate_day)
            book.counters["missing_rusfar_sessions"] += int(risk_free is None)
            ledger.start_day(day, risk_free or 0., dividends[day], market_session=market_session)

        def advance_day(day, *, market_session=True):
            if day == ledger.day:
                return
            while action_days and action_days[0] <= day:
                effective = action_days.popleft()
                if ledger.day is None and effective < day:
                    actions(effective)
                else:
                    start_day(effective, market_session=market_session and effective == day)
            if ledger.day != day:
                start_day(day, market_session=market_session)

        def snapshot(ts, worst=None):
            gross, net = book.exposures()
            close = ledger.equity()
            book.equity.append(EquityPoint(ts, close, min(close, worst) if worst is not None else close,
                                           ledger.benchmark,
                                           ledger.taxed_benchmark - ledger.tax_for(ledger.benchmark_taxable),
                                           close - ledger.tax_due(), ledger.cash_rub, ledger.lqdt_rub, gross, net,
                                           ledger.dividend_receivable_rub, ledger.dividend_payable_rub,
                                           ledger.tax_liability_rub, ledger.lqdt_units, ledger.lqdt_pending_rub,
                                           ledger.maintenance_shortfall()))

        first_day = timeline[0].start.astimezone(MOSCOW).date()
        cash_quotes = deque(sorted((q for q in dataset.cash_fund_quotes if q.day >= first_day),
                                   key=lambda quote: quote.ts)) if ledger.settings.cash_mode == "lqdt" else deque()

        def apply_cash_quotes(through, number):
            while cash_quotes and cash_quotes[0].ts <= through:
                quote = cash_quotes.popleft()
                advance_day(quote.day, market_session=quote.tradable)
                book.apply_events(quote.ts, number)
                ledger.observe_lqdt(quote)
                book.counters["cash_fund_quotes_observed"] += 1
                book.counters["cash_fund_untradable_quotes"] += int(not quote.tradable)
                book.refresh_margin(quote.ts)
                if not opening_mode:
                    snapshot(quote.ts)

        opening_mode = opening_candidate is not None
        plans = {p.day: p for p in dataset.openings} if opening_mode else {}
        if opening_mode:
            for split in dataset.splits:
                if split.known is None or split.known > datetime.combine(split.effective, time.min, MOSCOW):
                    raise ValueError(f"{split.secid}: missing or late split publication")
            if len(plans) != len(dataset.openings):
                raise ValueError("Duplicate opening plan")
            for key in ("lot_tier1_fills", "lot_tier2_fills", "lot_unverified",
                        "lot_not_yet_published", "lot_stale_orders_cancelled"):
                book.counters[key] = 0
        transfer = dataset.ticker_transfer if opening_mode else None
        risk_on = None
        waiting = False
        if regimes is not None and (ledger.settings.cash_mode != "lqdt" or opening_candidate
                                    or not regimes or not regimes.keys() <= plans.keys()):
            raise ValueError("Expected scheduled LQDT regime decisions")
        remaining_rebalances = set(rebalances)
        for number, (ts, group) in enumerate(groupby(timeline, key=lambda bar: bar.end)):
            bars = {bar.secid: bar for bar in group}
            start = min(bar.start for bar in bars.values())
            day = start.astimezone(MOSCOW).date()
            if opening_mode:
                if ledger.day is not None and ledger.day >= day:
                    raise ValueError("Expected a single closing batch per day")
                capital = ledger.equity()
                if transfer and day >= transfer[2]:
                    old, new, effective, known = transfer
                    if known is None or known > datetime.combine(effective, time.min, MOSCOW):
                        raise ValueError("Missing or late ticker publication")
                    book.counters["ticker_transfers"] += int(ledger.transfer_ticker(old, new))
                    transfer = None
                advance_day(day)
                if regimes is not None:
                    plan = plans.pop(day, None)
                    scheduled = day in regimes
                    if scheduled:
                        new = regimes[day]
                        if type(new) is not bool:
                            raise ValueError("Expected boolean risk regime")
                        book.counters["switches"] += int(risk_on is not None and new != risk_on)
                        if new != risk_on:
                            waiting = new
                            ledger.lqdt_cash_target = 0.
                            ledger.lqdt_order = 0
                        risk_on = new
                    if risk_on is None or plan is None:
                        raise ValueError("Missing daily plan or initial regime")
                    if waiting and (ledger.lqdt_units or ledger.lqdt_pending_sales):
                        ledger.request_lqdt_cash(ledger.cash_rub + ledger.lqdt_pending_rub + ledger.lqdt_rub)
                        book.counters["transition_days"] += 1
                    else:
                        book.counters["risk_on_days" if risk_on else "risk_off_days"] += 1
                        if scheduled or waiting or (not risk_on and ledger.positions):
                            ledger.lqdt_cash_target = 0.
                            waiting = False
                            budget = max(0., capital - ledger.cash_reserve())
                            target = plan if risk_on else replace(plan, ranking=())
                            book.execute_opening(target, index, budget, False, dividends[day])
                elif day in plans:
                    book.execute_opening(plans.pop(day), index, capital, opening_candidate, dividends[day])
                for ticker in ledger.positions:
                    if ticker in bars:
                        ledger.marks[ticker] = bars[ticker].close
                    else:
                        book.counters["stale_marks"] += 1
                        book.skip(day, ticker, "stale_mark", abs(ledger.quantity(ticker))*ledger.marks[ticker])
                if ledger.settings.cash_mode == "lqdt":
                    if cash_quotes and cash_quotes[0].day < day:
                        raise ValueError("Cash quote outside opening calendar")
                    ts = datetime.combine(day, time.max, MOSCOW)
                    apply_cash_quotes(ts, number)
                snapshot(ts)
                continue
            apply_cash_quotes(start, number)
            advance_day(day)
            book.apply_events(start, number)
            for ticker, bar in bars.items():
                if not daily and ledger.quantity(ticker) and bar.tradable and bar.start == start:
                    ledger.marks[ticker] = bar.open
            book.bar_numbers.update(bars.keys())
            book.refresh_margin(start)
            book.execute_pending(bars, index)
            worst = book.mark_and_exit(bars)
            if daily:
                policy, sessions, fraction, all_in, with_pending = daily
                for ticker, bar in bars.items():
                    spec = ledger.instruments[ticker]
                    if spec.futures:
                        ledger.instruments[ticker] = replace(
                            spec, margin_per_unit=fraction * bar.close * spec.multiplier)
                # Clear yesterday's inventory before closing it, including forced exits.
                book.apply_events(ts, number)
                book.refresh_margin(ts)
                if book.margin_call_ts or day in book.deficit_days:
                    target = None
            book.reduce_margin(bars)
            book.apply_events(ts, number)
            if daily and day in sessions and target:
                retry = book.execute_daily(target, bars, all_in, funded)
                if not retry:
                    target = None
            book.refresh_margin(ts)
            if ts in rebalances:
                rebalance = rebalances[ts]
                book.execute_targets(rebalance, bars, index)
                book.refresh_margin(ts)
                remaining_rebalances.remove(ts)
            if strategy is not None:
                ctx = PointInTimeMarketView(index, ts)
                signals = sorted(strategy.on_bar(ctx), key=lambda row: (-abs(row.score), row.secid, row.side))
                book.signals.extend((ts, signal) for signal in signals)
                signals = [s for s in signals if book.lot_ready(s.secid, ts)]
                for order in self.allocator.orders(ctx, signals, ledger, ledger.instruments, book.pending):
                    if order.signal.secid not in book.delisted:
                        book.pending[order.signal.secid] = book.bar_numbers[order.signal.secid] + self.config.execution.signal_delay_bars, order
            book.observe_bars(bars.values())
            snapshot(ts, worst)
            if daily and day in sessions:
                decision = datetime.combine(day, time.max, MOSCOW)
                apply_cash_quotes(decision, number)
                if book.release_fund:
                    if ledger.lqdt_units:
                        ledger.request_lqdt_cash(ledger.cash_rub + ledger.lqdt_rub)
                    book.release_fund = False
                if not book.margin_call_ts and ledger.equity() > 0:
                    quantities = (policy(day, bars, ledger, target is not None) if with_pending
                                  else policy(day, bars, ledger))
                    if quantities:
                        target = TargetRebalance(decision, dict(quantities))
                if funded:
                    book.reserve_spot_cash(target, bars)
        apply_cash_quotes(datetime.combine(ledger.day, time.max, MOSCOW), number)
        if plans:
            raise ValueError("Missing valuation day for opening")
        if remaining_rebalances:
            book.counters["missing_target_rebalances"] = len(remaining_rebalances)
        if ledger.settings.cash_mode == "lqdt":
            book.counters["cash_fund_quotes_missing"] = int(not book.counters["cash_fund_quotes_observed"])
        counters = dict(book.counters, margin_shortfall_rub=ledger.margin_shortfall_rub,
                        borrow_rub=ledger.accrued_borrow_rub, interest_rub=ledger.accrued_rf_rub,
                        dividends_rub=ledger.total_dividends_rub, fees_rub=ledger.total_fees_rub,
                        dividend_cash_rub=ledger.dividend_cash_rub,
                        dividend_receivable_rub=ledger.dividend_receivable_rub,
                        dividend_payable_rub=ledger.dividend_payable_rub,
                        short_dividend_expense_rub=ledger.short_dividend_expense_rub,
                        undated_dividend_receivable_rub=sum(claim.amount for claim in ledger.dividend_claims
                                                            if claim.amount > 0 and claim.payment_day is None),
                        undated_dividend_payable_rub=-sum(claim.amount for claim in ledger.dividend_claims
                                                        if claim.amount < 0 and claim.payment_day is None),
                        tax_liability_rub=ledger.tax_liability_rub,
                        tax_paid_rub=ledger.tax_paid,
                        pending_lqdt_rub=ledger.lqdt_pending_rub,
                        lqdt_units=ledger.lqdt_units, lqdt_basis_rub=ledger.lqdt_basis_rub,
                        lqdt_realized_rub=ledger.lqdt_realized_rub, lqdt_fees_rub=ledger.lqdt_fees_rub,
                        final_margin_shortfall_rub=ledger.maintenance_shortfall(),
                        pending_orders=len(book.pending))
        if daily:
            counters.update(margin_deficit_days=len(book.deficit_days),
                            fund_turnover=ledger.fund_turnover, fund_spread=ledger.fund_spread)
        sectors = PointInTimeMarketView(index, book.equity[-1].ts).sectors()
        terminal = {}
        for ticker, position in ledger.positions.items():
            spec, mark = ledger.instruments[ticker], ledger.marks[ticker]
            terminal[ticker] = dict(quantity=position.qty, price=mark,
                                    unrealized_rub=position.qty * (mark - position.basis) * spec.multiplier)
        if daily and ledger.settings.cash_mode == "lqdt":
            gain = sum(row["unrealized_rub"] for t, row in terminal.items()
                       if not ledger.instruments[t].futures)
            counters["liquidation_tax_increment"] = ledger.liquidation_tax_increment(gain)
        counters["unknown_sector_exposure"] = sum(
            abs(row["quantity"] * row["price"] * ledger.instruments[t].multiplier)
            for t, row in terminal.items() if known_sector(sectors, t) is None)
        return BacktestResult(book.signals, book.fills, book.equity, ledger.cashflows, counters,
                              ledger.quantities(), self.config.accounting.target_aum_rub, ledger.tariff_summary(), terminal, tuple(book.trade_splits), book.skips)


class _Simulation:
    def __init__(self, engine, ledger, events):
        self.engine, self.ledger = engine, ledger
        self.deficit_days = set()
        self.release_fund = False
        self.events = iter(events)
        self.next_event = next(self.events, None)
        self.margin_call_ts = None
        self.pending = {}
        self.protection = {}
        self.split_dates = {}
        self.bar_numbers = Counter()
        self.ranges = {}
        self.trade_splits = []
        self.skips = []
        self.last_bar = {}
        self.last_tradable = {}
        self.opening_samples = {}
        self.used = {}
        self.delisted = set()
        self.counters = defaultdict(int)
        self.fills, self.signals, self.equity = [], [], []

    def record(self, fill, observed):
        realized = self.ledger.apply(fill)
        self.fills.append((observed, fill, realized))

    def refresh_margin(self, ts):
        if self.ledger.check_margin() > 0:
            self.deficit_days.add(ts.astimezone(MOSCOW).date())
            if self.margin_call_ts is None:
                self.margin_call_ts = ts
                self.counters["margin_calls"] += 1
        else:
            self.margin_call_ts = None

    def reduce_margin(self, bars):
        called = self.margin_call_ts
        if called is None:
            return
        positions = self.ledger.positions
        ordered = sorted(positions, key=lambda ticker: (
            not (positions[ticker].qty < 0 or self.ledger.instruments[ticker].futures), ticker))
        for ticker in ordered:
            bar = bars.get(ticker)
            if bar is None or not bar.tradable or bar.start < called:
                continue
            if self.ledger.maintenance_shortfall() <= 0:
                return
            qty = -self.ledger.quantity(ticker)
            fill = self.fill_bar(bar, qty, called, "margin_call", reference=bar.close, at=bar.end)
            if fill is None:
                continue
            self.book_fill(fill, bar, qty)
            self.ledger.marks[ticker] = bar.close
            self.counters["margin_call_fills"] += 1
            if not self.ledger.quantity(ticker):
                self.pending.pop(ticker, None)
                self.protection.pop(ticker, None)

    def change_lot(self, event):
        ticker = event.secid
        spec = self.ledger.instruments.get(ticker)
        published = event.known <= datetime.combine(event.effective, time.min, MOSCOW)
        if not published or (spec and spec.lot != event.lot):
            if self.pending.pop(ticker, None) is not None:
                self.counters["lot_stale_orders_cancelled"] += 1
                if not published:
                    self.counters["lot_not_yet_published"] += 1
        if published:
            self.ledger.apply_lot_change(event)

    def _lot_event_at(self, ticker, ts):
        day = ts.astimezone(MOSCOW).date()
        return next((e for e in reversed(self.lots[ticker]) if e.effective <= day), None)

    def lot_at(self, ticker, ts):
        event = self._lot_event_at(ticker, ts)
        if event is None:
            self.counters["lot_unverified"] += 1
        elif event.known > ts:
            self.counters["lot_not_yet_published"] += 1
        else:
            return event
        return None

    def lot_ready(self, ticker, ts, decision=None):
        if ticker not in self.lots:
            return True
        prior = self.lot_at(ticker, decision) if decision else None
        if decision and prior is None:
            return False
        event = self.lot_at(ticker, ts)
        if event is None:
            return False
        if prior and prior.lot != event.lot:
            self.counters["lot_stale_orders_cancelled"] += 1
            return False
        self.ledger.apply_lot_change(event)
        return True

    def apply_split(self, event):
        if not self.ledger.apply_split(event):
            return
        ticker = event.secid
        self.split_dates[ticker] = event.effective
        self.trade_splits.append(event)
        if self.pending.pop(ticker, None) is not None:
            self.counters["split_stale_orders_cancelled"] += 1
        self.counters["splits_applied"] += 1

    def apply_events(self, ts, number):
        from .types import Delisting, Roll

        while self.next_event and self.next_event.ts <= ts:
            row = self.next_event
            self.next_event = next(self.events, None)
            if isinstance(row, Delisting):
                self.delisted.add(row.secid)
                self.pending.pop(row.secid, None)
                qty = self.ledger.quantity(row.secid)
                if qty:
                    if not 0 <= row.haircut < 1:
                        raise ValueError("Invalid delisting haircut")
                    price = self.ledger.marks[row.secid] * (1 - row.haircut if qty > 0 else 1 + row.haircut)
                    self.force(row.ts, row.secid, -qty, price, "delisting")
                    self.protection.pop(row.secid, None)
            elif isinstance(row, Roll):
                self.roll(row, number)
            else:
                self.ledger.settle(row)

    def roll(self, row, number):
        qty = self.ledger.quantity(row.old)
        if not qty:
            return
        old, new = (self.ledger.instruments[ticker] for ticker in (row.old, row.new))
        if not old.futures or not new.futures or row.old == row.new:
            raise ValueError("Roll requires two listed futures contracts")
        old_protection = self.protection.pop(row.old, None)
        self.force(row.ts, row.old, -qty, row.old_price, "roll_close")
        self.pending.pop(row.old, None)
        lots = round(abs(qty) * old.multiplier / (new.lot * new.multiplier))
        if not lots or self.ledger.quantity(row.new):
            self.counters["roll_open_rejected"] += 1
            return
        fill = self.engine.execution.forced(row.ts, row.new, new, lots * new.lot * (1 if qty > 0 else -1),
                                            row.new_price, "roll_open")
        if not self.ledger.can_open(fill):
            self.counters["roll_open_rejected"] += 1
            return
        self.record(fill, row.ts)
        if old_protection:
            self.protection[row.new] = Protection(old_protection.signal, self.bar_numbers[row.new] -
                (self.bar_numbers[row.old] - old_protection.opened), old_protection.signal_ts)
        else:
            self.protection[row.new] = Protection(Signal(row.new, 1 if qty > 0 else -1, 0, 1),
                                                  self.bar_numbers[row.new], row.ts)

    def force(self, ts, ticker, qty, price, reason):
        if not self.lot_ready(ticker, ts):
            return
        self.record(self.engine.execution.forced(
            ts, ticker, self.ledger.instruments[ticker], qty, price, reason), ts)

    def starts_session(self, bar):
        previous = self.last_bar.get(bar.secid)
        return (previous is None or previous.start.astimezone(MOSCOW).date() != bar.start.astimezone(MOSCOW).date()
                or bar.start - previous.end > bar.end - bar.start)

    @staticmethod
    def opening_slot(bar):
        return bar.secid, bar.start.astimezone(MOSCOW).time(), bar.end - bar.start

    def observe_bars(self, bars):
        lookback = self.engine.execution.config.opening_lookback_sessions
        for bar in bars:
            if self.starts_session(bar):
                self.ranges.pop(bar.secid, None)
                self.last_tradable.pop(bar.secid, None)
                if bar.tradable:
                    samples = self.opening_samples.setdefault(self.opening_slot(bar), deque(maxlen=lookback))
                    samples.append(bar)
            self.last_bar[bar.secid] = bar
            if bar.tradable:
                self.last_tradable[bar.secid] = bar
                ranges = self.ranges.setdefault(bar.secid, deque(maxlen=20))
                ranges.append((bar.high - bar.low) / bar.open)

    def opening_reference(self, bar):
        if self.starts_session(bar):
            samples = self.opening_samples.get(self.opening_slot(bar), ())
            if len(samples) >= self.engine.execution.config.opening_min_sessions:
                return (median(row.value_rub for row in samples),
                        median((row.high - row.low) / row.open for row in samples))
        elif previous := self.last_tradable.get(bar.secid):
            return previous.value_rub, (previous.high - previous.low) / previous.open
        return None

    def intraday_sigma(self, bar):
        if self.starts_session(bar):
            return 0.
        ranges = self.ranges.get(bar.secid, ())
        return median(ranges) if len(ranges) >= 5 else ranges[-1] if ranges else 0.

    def fill_bar(self, bar, qty, signal_ts, reason, reference=None, at=None):
        ticker = bar.secid
        if not self.lot_ready(ticker, at or bar.start):
            return None
        spec = self.ledger.instruments[ticker]
        turnover = 0.
        sigma = self.intraday_sigma(bar)
        if qty and bar.tradable and (at is None or at == bar.start):
            opening = self.opening_reference(bar)
            if opening is None:
                self.counters["missing_opening_reference_orders"] += 1
                return None
            turnover, prior_range = opening
            if self.starts_session(bar):
                sigma = prior_range
        return self.engine.execution.market(
            bar, spec, qty, signal_ts, reason=reason, reference=reference,
            sigma=sigma, used_rub=self.used.get(ticker, 0.), at=at,
            opening_turnover_rub=turnover)

    def book_fill(self, fill, bar, requested):
        self.record(fill, bar.end)
        if bar.secid in self.lots:
            active_lot = self._lot_event_at(bar.secid, bar.end)
            if active_lot is not None:
                self.counters["lot_tier2_fills" if active_lot.evidence_tier == "verified_stationary_baseline"
                               else "lot_tier1_fills"] += 1
        self.used[bar.secid] = self.used.get(bar.secid, 0.) + fill.notional
        self.counters["liquidity_clipped_orders"] += int(abs(fill.qty) < abs(requested))

    def exposures(self):
        ledger = self.ledger
        values = [qty * ledger.marks[ticker] * self.ledger.instruments[ticker].multiplier
                  for ticker, qty in ledger.quantities().items()]
        return sum(map(abs, values)), sum(values)

    def within_exposure(self, fill, ctx):
        equity = self.ledger.equity()
        cfg = self.engine.config.allocation
        gross, net = self.exposures()
        signed = fill.notional if fill.qty > 0 else -fill.notional
        sectors = ctx.sectors()
        sector = known_sector(sectors, fill.secid)
        used = sum(abs(qty) * self.ledger.marks[ticker] * self.ledger.instruments[ticker].multiplier
                   for ticker, qty in self.ledger.quantities().items() if known_sector(sectors, ticker) == sector)
        limits_ok = (gross + fill.notional <= equity * cfg.max_gross_exposure
                     and abs(net + signed) <= equity * cfg.max_net_exposure
                     and (sector is None or used + fill.notional <= equity * cfg.max_sector_exposure))
        if not limits_ok:
            return False
        if self.ledger.can_open(fill):
            return True
        if fill.qty > 0:
            self.ledger.request_lqdt_cash(fill.notional + fill.commission + self.ledger.cash_reserve())
        return False

    def execute_pending(self, bars, index):
        self.used.clear()
        for ticker, state in list(self.protection.items()):
            clock = self.bar_numbers[ticker]
            if ticker in bars and clock >= state.opened + state.signal.horizon_bars and ticker not in self.pending:
                self.pending[ticker] = clock, OrderIntent(state.signal_ts, state.signal, 0)
        orders = sorted(self.pending.items(), key=lambda item: (
            item[1][1].target_qty != 0, -abs(item[1][1].signal.score), item[0]))
        for ticker, (due, order) in orders:
            if ticker not in bars or self.bar_numbers[ticker] < due:
                continue
            current = self.ledger.quantity(ticker)
            qty = order.target_qty - current
            bar = bars.get(ticker)
            closing = order.target_qty == 0
            if not qty or ticker in self.delisted:
                self.pending.pop(ticker)
                continue
            if bar is None or not bar.tradable or bar.start < order.ts:
                self.counters["delayed_exits_count" if closing else "skipped_entries"] += 1
                if not closing:
                    self.pending.pop(ticker)
                continue
            ctx = PointInTimeMarketView(index, bar.start)
            if not closing:
                self.pending.pop(ticker)
                if ticker not in ctx.universe():
                    self.counters["universe_rejections"] += 1
                    continue
                spec = self.ledger.instruments[ticker]
                if qty < 0 and not spec.futures:
                    qty = -min(-qty, ctx.short_limit(ticker) // spec.lot * spec.lot)
            fill = self.fill_bar(bar, qty, order.ts, "exit" if closing else "entry")
            if fill is None:
                self.counters["delayed_exits_count" if closing else "skipped_entries"] += 1
                continue
            if not closing and not self.within_exposure(fill, ctx):
                self.counters["capital_rejections"] += 1
                continue
            self.book_fill(fill, bar, qty)
            if not closing:
                self.protection[ticker] = Protection(order.signal, self.bar_numbers[ticker], order.ts)
            elif not self.ledger.quantity(ticker):
                self.pending.pop(ticker)
                self.protection.pop(ticker, None)

    def skip(self, day, ticker, reason, amount):
        self.skips.append(dict(day=str(day), secid=ticker, reason=reason, amount_rub=amount))

    def execute_opening(self, plan, index, capital, candidate, dividends):
        signal, day = plan.signal_ts, plan.day
        decision = signal.astimezone(MOSCOW).date()
        if decision >= day or len(set(plan.ranking)) != len(plan.ranking):
            raise ValueError("Invalid opening decision")
        quotes = {q.secid: q for q in plan.quotes}
        if len(quotes) != len(plan.quotes) or any(
                q.start.astimezone(MOSCOW).date() != day for q in quotes.values()):
            raise ValueError("Invalid opening quotes")
        ctx = PointInTimeMarketView(index, signal)
        universe = set(ctx.universe())
        # Admission precedes selection. Neither quote availability nor price determines weights.
        eligible = []
        blocked = set()
        lots = {}
        for t in dict.fromkeys((*plan.ranking, *sorted(self.ledger.positions))):
            if t not in self.lots:
                raise ValueError("Missing strict opening lot contract")
            prior = self.lot_at(t, signal)
            current = self._lot_event_at(t, datetime.combine(day, time.min, MOSCOW))
            if current is None or prior is None or current.known > signal:
                if prior is not None:
                    self.counters["lot_unverified" if current is None else "lot_not_yet_published"] += 1
                blocked.add(t)
            elif self.split_dates.get(t, decision) > decision or prior.lot != current.lot:
                self.counters["lot_stale_orders_cancelled"] += 1
                blocked.add(t)
            else:
                lots[t] = current.lot
                if t in universe and t in plan.ranking:
                    eligible.append(t)
        selected = eligible[:ceil(len(eligible)/5)] if candidate else eligible
        weight = capital / len(selected) if selected else 0.
        orders = []
        for t in sorted(set(selected) | set(self.ledger.positions) | blocked):
            held = self.ledger.quantity(t)
            close, turnover = plan.prior.get(t, (0., 0.))
            if t in blocked:
                self.skip(day, t, "lot_or_split", held*self.ledger.marks.get(t, 0.))
                continue
            if close <= 0 or turnover <= 0:
                self.skip(day, t, "missing_prior", abs((weight if t in selected else 0.) -
                                                       held*self.ledger.marks.get(t, 0.)))
                continue
            target = floor(weight / close / lots[t])*lots[t] if t in selected else 0
            qty = target - held
            if not qty:
                continue
            q = quotes.get(t)
            if q is None or q.synthetic or q.volume <= 0:
                self.skip(day, t, "missing_open", abs(qty)*close)
                continue
            adjustment = sum(e.amount for e in dividends if e.secid == t
                             and e.known is not None and e.known <= q.start)
            if not valid_open(q.open, close, adjustment):
                self.skip(day, t, "price_scale", abs(qty)*close)
                continue
            orders.append((q.start, qty > 0, t, qty, turnover))
        self.used.clear()
        for ts, buy, t, qty, turnover in sorted(orders):
            q = quotes[t]
            if not self.lot_ready(t, ts, signal):
                self.skip(day, t, "lot_unavailable", abs(qty)*q.open)
                continue
            spec = self.ledger.instruments[t]
            def attempt(size, quote=q, instrument=spec, limit=turnover):
                return self.engine.execution.market(quote, instrument, size, signal, reason="opening_target",
                                                    opening_turnover_rub=limit, sigma=0.)
            fill = attempt(qty)
            reason = "participation_or_lot"
            if buy and fill and fill.notional + fill.commission > self.ledger.available_cash():
                unit = (fill.notional + fill.commission)/fill.qty
                affordable = floor(self.ledger.available_cash()/(unit*spec.lot))*spec.lot
                fill = attempt(affordable)
                reason = "cash"
            if buy and fill and not self.within_exposure(fill, ctx):
                fill, reason = None, "exposure"
            if fill:
                self.book_fill(fill, q, qty)
                self.ledger.marks[t] = q.open
            remaining = qty - (fill.qty if fill else 0)
            if remaining:
                self.skip(day, t, reason, abs(remaining)*q.open)

    def reserve_spot_cash(self, target, bars):
        """Refresh only after today's fund print. Orders first trade tomorrow."""
        ledger = self.ledger
        ledger.lqdt_cash_target = 0.
        if target:
            net = 0.
            cfg = self.engine.execution.config
            for t, qty in target.quantities.items():
                delta = qty - ledger.quantity(t)
                if delta:
                    side = 1 if delta > 0 else -1
                    spread = cfg.spread_multiplier * self.engine.execution.spread(bars[t]) + cfg.extra_bps
                    mark = bars[t].close * ledger.instruments[t].multiplier
                    net += delta * mark * (1 + side * spread / 10000) * (1 + side * cfg.commission_bps / 10000)
            reserved = ledger.cash_rub - ledger.available_cash()
            required = min(ledger.cash_rub + ledger.lqdt_rub, max(0., net) * 1.05 + reserved)
            if required > 0:
                ledger.request_lqdt_cash(required)
                return
            # A sale-funded basket still needs protection from the automatic sweep.
            if ledger.cash_rub > 0:
                ledger.request_lqdt_cash(ledger.cash_rub)
                return
        ledger._schedule_lqdt()

    def execute_daily(self, target, bars, all_in, funded=False):
        """Only unhedged spot orders may span sessions. Keep the original target."""
        trial = deepcopy(self.ledger)
        fills = []
        retry = False
        waiting_sale = False
        if set(target.quantities) != set(bars):
            raise ValueError("Incomplete daily basket")
        for ticker in sorted(bars, key=lambda t: (abs(target.quantities[t]) > abs(trial.quantity(t)), t)):
            bar, desired = bars[ticker], target.quantities[ticker]
            spec = trial.instruments[ticker]
            if (type(desired) is not int or (desired > 0 if spec.futures else desired < 0)
                    or target.signal_ts >= bar.start):
                raise ValueError("Invalid daily order")
            if all_in:
                if len(bars) != 1 or spec.futures or desired != 1 or trial.quantity(ticker):
                    raise ValueError("Expected one spot entry")
                unit = self.fill_bar(bar, spec.lot, target.signal_ts, "daily", bar.close, bar.end)
                if unit is None:
                    return self.skip(trial.day, ticker, "capacity", trial.available_cash())
                desired = floor(trial.available_cash() / (unit.notional + unit.commission)) * spec.lot
            qty = desired - trial.quantity(ticker)
            if not qty:
                continue
            fill = self.fill_bar(bar, qty, target.signal_ts, "daily", bar.close, bar.end)
            if fill is None or (not funded and fill.qty != qty):
                self.skip(trial.day, ticker, "capacity", abs(qty) * bar.close * spec.multiplier)
                return funded
            partial = fill.qty != qty
            if partial:
                self.skip(trial.day, ticker, "capacity", abs(qty - fill.qty) * bar.close * spec.multiplier)
                waiting_sale |= qty < 0
            if funded and qty > 0 and not trial.can_open(fill):
                if trial.lqdt_units or trial.lqdt_pending_sales or waiting_sale:
                    reason = "capacity_wait" if waiting_sale else "fund_settlement"
                    self.skip(trial.day, ticker, reason, fill.notional)
                    retry = True
                    continue
                lot = spec.lot
                unit = (fill.notional + fill.commission) / fill.qty
                affordable = min(fill.qty, floor(trial.available_cash() / (unit * lot)) * lot)
                limited = fill.qty
                while affordable > 0:
                    fill = self.fill_bar(bar, affordable, target.signal_ts, "daily", bar.close, bar.end)
                    if fill is not None and trial.can_open(fill):
                        break
                    affordable -= lot
                self.skip(trial.day, ticker, "cash_limit", (limited - affordable) * bar.close * spec.multiplier)
                if not affordable:
                    continue
            else:
                retry |= partial
            if abs(desired) > abs(trial.quantity(ticker)) and not trial.can_open(fill):
                self.release_fund = True
                return self.skip(trial.day, ticker, "cash_or_im", fill.notional)
            trial.apply(fill)
            trial.marks[ticker] = bar.close
            fills.append((fill, bar, qty if partial else fill.qty))
        for fill, bar, requested in fills:
            self.book_fill(fill, bar, requested)
            self.ledger.marks[bar.secid] = bar.close
        if fills:
            self.counters["rebalances"] += 1
        return retry

    def execute_targets(self, rebalance, bars, index):
        deltas = []
        decision_day = rebalance.signal_ts.astimezone(MOSCOW).date()
        for ticker, target in rebalance.quantities.items():
            effective = self.split_dates.get(ticker)
            if effective is not None and decision_day < effective:
                self.counters["split_stale_orders_cancelled"] += 1
                continue
            if ticker in self.lots:
                if ticker not in bars:
                    self.counters["unavailable_target_orders"] += 1
                    continue
                if not self.lot_ready(ticker, bars[ticker].end, rebalance.signal_ts):
                    continue
            if target % self.ledger.instruments[ticker].lot:
                raise ValueError(f"Target for {ticker} is not a multiple of the effective lot")
            deltas.append((target - self.ledger.quantity(ticker), ticker))
        for qty, ticker in sorted(deltas, key=lambda row: (row[0] > 0, row[1])):
            if not qty:
                continue
            bar = bars.get(ticker)
            if (bar is None or not bar.tradable or ticker in self.delisted
                    or rebalance.signal_ts > bar.start):
                self.counters["unavailable_target_orders"] += 1
                continue
            ctx = PointInTimeMarketView(index, rebalance.signal_ts)
            if qty > 0 and ticker not in ctx.universe():
                self.counters["universe_rejections"] += 1
                continue
            fill = self.fill_bar(bar, qty, rebalance.signal_ts, "target_rebalance",
                                 reference=bar.close, at=bar.end)
            if fill is None:
                self.counters["unfilled_target_orders"] += 1
                continue
            if qty > 0 and not self.ledger.can_open(fill):
                spec = self.ledger.instruments[ticker]
                unit_cost = (fill.notional + fill.commission) / abs(fill.qty)
                self.ledger.request_lqdt_cash(fill.notional + fill.commission + self.ledger.cash_reserve())
                affordable = floor(self.ledger.available_cash() / (unit_cost * spec.lot)) * spec.lot
                fill = self.fill_bar(bar, min(qty, max(0, affordable)), rebalance.signal_ts,
                                     "target_rebalance", reference=bar.close, at=bar.end)
            if fill is None or (qty > 0 and not self.within_exposure(fill, ctx)):
                self.counters["capital_rejections"] += 1
                continue
            self.book_fill(fill, bar, qty)
            self.ledger.marks[ticker] = bar.close

    def mark_and_exit(self, bars):
        ledger = self.ledger
        stops = []
        adverse = {}
        for ticker, position in sorted(ledger.positions.items()):
            bar = bars.get(ticker)
            if bar is None or not bar.tradable:
                continue
            state = self.protection.get(ticker)
            adverse[ticker] = bar.low if position.qty > 0 else bar.high
            if state is None:
                continue
            trigger = self.engine.execution.stop_or_take(
                bar, position.qty, position.entry_price, state.signal.stop_pct, state.signal.take_pct)
            if trigger is None:
                continue
            reason, price, gap = trigger
            fill = self.fill_bar(bar, -position.qty, state.signal_ts, reason, price,
                                 bar.start if gap else bar.end)
            if fill:
                stops.append((fill, bar, -position.qty, state))
        # Measure the simultaneous adverse portfolio, applying the stop cap to the executed
        # portion only. A take-profit touched later in the interval does not erase its adverse path.
        worst = ledger.equity(adverse)
        for fill, bar, requested, state in stops:
            spec = self.ledger.instruments[bar.secid]
            if fill.reason == "stop":
                worst += -fill.qty * (fill.price - adverse[bar.secid]) * spec.multiplier - fill.commission
            self.book_fill(fill, bar, requested)
            if not ledger.quantity(bar.secid):
                self.protection.pop(bar.secid, None)
                self.pending.pop(bar.secid, None)
            elif fill.reason == "stop":
                self.pending[bar.secid] = self.bar_numbers[bar.secid] + 1, OrderIntent(state.signal_ts, state.signal, 0)
        for ticker, bar in bars.items():
            if bar.tradable:
                ledger.marks[ticker] = bar.close
        return worst


def assert_no_lookahead(engine, strategy_factory, full_dataset, split_timestamps, *, prepare=None):
    """Compare past outcomes across fresh instances and altered input histories."""
    def run(dataset):
        strategy = prepare(dataset) if prepare is not None else strategy_factory()
        return engine.run(strategy, dataset)

    baseline = run(full_dataset)
    for cutoff in split_timestamps:
        for label, dataset in (
            ("prefix", full_dataset.slice_until(cutoff)),
            ("perturbation", full_dataset.corrupt_after(cutoff)),
        ):
            candidate = run(dataset)
            assert ([row for row in baseline.signals if row[0] <= cutoff]
                    == [row for row in candidate.signals if row[0] <= cutoff]), f"{label}: signals at {cutoff}"
            assert ([row for row in baseline.fills if row[0] <= cutoff]
                    == [row for row in candidate.fills if row[0] <= cutoff]), f"{label}: fills at {cutoff}"
