from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest

from trading_model.accounting import AccountingConfig, PortfolioLedger
from trading_model.data_view import Dataset
from trading_model.engine import BacktestEngine, EngineConfig
from trading_model.execution import ExecutionConfig
from trading_model.types import (
    Bar,
    Dividend,
    Fill,
    Instrument,
    Roll,
    Settlement,
    ShortLimit,
    Signal,
    Universe,
)

STAMP = datetime(2025, 1, 10, 7, tzinfo=UTC)


def fill(ticker, qty, price, fee=0):
    return Fill(STAMP, STAMP, ticker, qty, price, price, fee, abs(qty * price), "test")


def settings(**overrides):
    return replace(AccountingConfig(apply_income_tax=False), **overrides)


@pytest.mark.parametrize("rate", [0., .15])
def test_cash_only_annual_rate(rate):
    ledger = PortfolioLedger(settings(cash_mode="legacy_rusfar"), {})
    ledger.start_day(date(2025, 1, 1), rate)
    ledger.start_day(date(2026, 1, 1), rate)
    assert ledger.equity() == pytest.approx(1_000_000 * (1 + rate), abs=.01)
    assert ledger.equity() == pytest.approx(ledger.benchmark)


@pytest.mark.parametrize(("day", "n"), [(date(2025, 1, 13), 3), (date(2025, 1, 20), 10)])
def test_short_borrow_uses_calendar_days(day, n):
    ledger = PortfolioLedger(settings(margin_mode="legacy", borrow_spread=.1825), {"A": Instrument(1)})
    ledger.start_day(STAMP.date(), 0.)
    ledger.apply(fill("A", -100, 100))
    ledger.start_day(day, 0.)
    assert ledger.accrued_borrow_rub == pytest.approx(5 * n)
    assert ledger.equity() == pytest.approx(1_000_000 - 5 * n)


@pytest.mark.parametrize(("qty", "pnl"), [(-100, 0.), (100, -130.)])
def test_dividend_gap(qty, pnl):
    ledger = PortfolioLedger(settings(margin_mode="legacy", borrow_spread=0), {"A": Instrument(1)})
    ledger.start_day(STAMP.date(), 0.)
    ledger.apply(fill("A", qty, 100))
    day = STAMP.date() + timedelta(days=1)
    ledger.start_day(day, 0., [Dividend("A", day, STAMP, 10, payout_date=day, short_debit_date=day)])
    ledger.marks["A"] = 90
    assert ledger.equity() == 1_000_000 + pnl
    assert ledger.equity() == ledger.cash_rub + qty * 90


def test_tax_and_variation_margin():
    cfg = AccountingConfig(target_aum_rub=100_000, cash_mode="legacy_rusfar")
    ledger = PortfolioLedger(cfg, {"F": Instrument(1, 10, True, 2_000)})
    ledger.start_day(STAMP.date(), 0.)
    ledger.apply(fill("F", 10, 1_000))
    ledger.settle(Settlement(STAMP, "F", 900, 2))
    assert ledger.cash_rub == 4_980
    assert ledger.lqdt_rub == 85_000
    assert ledger.positions["F"].basis == 900
    assert ledger.equity() == ledger.cash_rub + ledger.lqdt_rub
    assert not ledger.can_open(fill("F", 50, 900))
    ledger.taxable = 3_000_000
    assert ledger.tax_due() == 2_400_000 * .13 + 600_000 * .15


class Pair:
    def on_bar(self, ctx):
        if ctx.as_of == STAMP + timedelta(minutes=1):
            return [Signal("A", 1, 1., 10), Signal("B", -1, 1., 10)]
        return []


def test_simultaneous_worst_mark():
    bars = tuple(Bar(ticker, STAMP + timedelta(minutes=i), STAMP + timedelta(minutes=i+1),
                     100, 120 if i else 100, 80 if i else 100, 100, 10**6, 10**8)
                 for i in range(2) for ticker in ("A", "B"))
    universe = Universe(STAMP.date(), STAMP, ("A", "B"))
    data = Dataset(bars, (universe,), short_limits=(ShortLimit("B", STAMP, bars[-1].end, 10000),))
    engine = BacktestEngine(
        EngineConfig(execution=ExecutionConfig(commission_bps=0, fixed_half_spread_bps=0)),
        {"A": Instrument(1), "B": Instrument(1)})
    outcome = engine.run(Pair(), data)
    assert len(outcome.fills) == 2
    assert outcome.equity[-1].close == 1_000_000
    assert outcome.equity[-1].worst == 960_000


def test_roll_uses_both_legs_and_real_contracts():
    a = Bar("F1", STAMP, STAMP + timedelta(minutes=1), 100, 100, 100, 100, 1000, 100_000_000)
    b = replace(a, start=a.end, end=a.end + timedelta(minutes=1))
    c = replace(b, secid="F2", open=105, close=105, high=105, low=105)
    data = Dataset((a, b, c), (Universe(STAMP.date(), STAMP, ("F1", "F2")),),
                   rolls=(Roll(b.end, "F1", "F2", 100, 105),))
    spec = Instrument(1, 10, True, 100)
    engine = BacktestEngine(EngineConfig(), {"F1": spec, "F2": spec})

    class Front:
        def on_bar(self, ctx):
            return [Signal("F1", 1, 1., 10)] if ctx.as_of == a.end else []

    result = engine.run(Front(), data)
    assert [row[1].reason for row in result.fills] == ["entry", "roll_close", "roll_open"]
    assert sum(row[1].commission for row in result.fills[1:]) > 0
    assert list(result.unresolved) == ["F2"]


def test_variation_margin_cannot_draw_from_parked_lqdt():
    ledger = PortfolioLedger(settings(target_aum_rub=100_000, cash_mode="legacy_rusfar", margin_mode="legacy"),
                             {"F": Instrument(1, 10, True, 2_000)})
    ledger.start_day(STAMP.date(), 0.)
    ledger.apply(fill("F", 10, 1_000))
    ledger.settle(Settlement(STAMP, "F", 800))
    assert ledger.equity() == 80_000
    assert ledger.cash_rub == -5_000
    assert ledger.lqdt_rub == 85_000
    assert ledger.margin_shortfall_rub == 20_000
    assert ledger.maintenance_shortfall() == -ledger.cash_rub + ledger.cash_reserve()
    ledger.start_day(STAMP.date() + timedelta(days=3), 0.)
    assert ledger.overdraft_rub == pytest.approx(5_000 * .10 * 3 / 365)
