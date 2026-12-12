import json
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from trading_model.accounting import AccountingConfig, PortfolioLedger
from trading_model.data_view import Dataset, MarketIndex, PointInTimeMarketView
from trading_model.engine import BacktestEngine, EngineConfig, assert_no_lookahead
from trading_model.execution import ExecutionConfig
from trading_model.experiment import ExperimentConfig, run_experiment
from trading_model.types import (
    MOSCOW,
    Bar,
    CashFundQuote,
    Dividend,
    Fill,
    Instrument,
    ShortLimit,
    Signal,
    Universe,
)

STAMP = datetime(2025, 1, 10, 10, tzinfo=MOSCOW)


def fill(qty, price, secid="A", ts=STAMP):
    return Fill(ts, ts, secid, qty, price, price, 0., abs(qty * price), "test")


def test_unknown_dividend_stays_in_nav_and_out_of_purchasing_power():
    day = STAMP.date()
    ledger = PortfolioLedger(AccountingConfig(), {"A": Instrument(1)})
    ledger.start_day(day, 0.)
    ledger.apply(fill(100, 100.))
    event = Dividend("A", day + timedelta(days=1), None, 10.)
    ledger.start_day(event.ex_date, 0., [event, event])
    ledger.apply(fill(-100, 90.))
    assert ledger.cash_rub == 999_000
    assert ledger.dividend_receivable_rub == 870
    assert ledger.equity() == 999_870
    assert not ledger.can_open(fill(1, 999_500.))


def test_confirmed_receipt_settles_after_position_is_closed():
    d = STAMP.date()
    event = Dividend("A", d + timedelta(days=1), STAMP, 10., payout_date=d + timedelta(days=3))
    visible, = PointInTimeMarketView(MarketIndex(Dataset((), dividends=(event,))), STAMP).corporate_actions_known()
    assert visible.known == STAMP and visible.payout_date is None
    ledger = PortfolioLedger(AccountingConfig(dividend_tax=0), {"A": Instrument(1)})
    ledger.start_day(d, 0.)
    ledger.apply(fill(100, 100.))
    ledger.start_day(event.ex_date, 0., [event, event])
    ledger.apply(fill(-100, 90.))
    assert ledger.dividend_receivable_rub == 1000
    ledger.start_day(event.payout_date, 0.)
    assert (ledger.cash_rub, ledger.dividend_receivable_rub, ledger.equity()) == (1e6, 0., 1e6)


@pytest.mark.parametrize(("deduct", "tax"), [(False, 130.), (True, 0.)])
def test_short_gap_records_expense_and_optional_tax_deduction(deduct, tax):
    day = STAMP.date()
    config = AccountingConfig(margin_mode="legacy", borrow_spread=0., short_dividend_tax_deductible=deduct,
                              short_dividend_tax_basis="fixture" if deduct else None)
    ledger = PortfolioLedger(config, {"A": Instrument(1)})
    ledger.start_day(day, 0.)
    ledger.apply(fill(-100, 100.))
    ex, paid = day + timedelta(days=1), day + timedelta(days=3)
    ledger.start_day(ex, 0., [Dividend("A", ex, None, 10., short_debit_date=paid)])
    ledger.apply(fill(100, 90.))
    assert ledger.cash_rub == 1_001_000
    assert ledger.dividend_payable_rub == 1000
    assert ledger.equity() == 1e6
    ledger.start_day(paid, 0.)
    assert ledger.dividend_payable_rub == 0.
    assert ledger.short_dividend_expense_rub == 1000
    assert ledger.cash_rub == 1e6
    assert ledger.tax_due() == tax


def test_statutory_lag_counts_business_days_and_waits_for_next_session():
    d = STAMP.date()
    calendar = [d + timedelta(days=i) for i in range(1, 60)
                if (d + timedelta(days=i)).weekday() < 5 and i != 3]
    book = PortfolioLedger(AccountingConfig(dividend_policy="statutory_lag"),
                           {"A": Instrument(1)}, business_days=calendar)
    book.start_day(d, 0.)
    book.apply(fill(10, 100.))
    ex = d + timedelta(days=1)
    book.start_day(ex, 0., [Dividend("A", ex, None, 10., d)])
    book.start_day(calendar[24], 0.)
    assert book.dividend_receivable_rub == 87.
    book.start_day(calendar[25], 0.)
    assert book.dividend_receivable_rub == 0.


def test_shared_tariff_uses_one_account_charge_across_weekend():
    from trading_model.margin_tariffs import load_margin_tariffs

    table = load_margin_tariffs()
    assert table.daily_fee("investor", 5000) == 0
    assert table.daily_fee("investor", 50_000) == 40
    assert table.daily_fee("investor", 50_001) == 80
    book = PortfolioLedger(AccountingConfig(margin_mode="tariff_scenario"),
                           {"A": Instrument(1), "B": Instrument(1)})
    d = STAMP.date()
    book.start_day(d, 0.)
    book.apply(fill(-300, 100.))
    book.apply(fill(-300, 100., "B"))
    book.start_day(d + timedelta(days=3), 0.)
    assert book.accrued_borrow_rub == 240
    assert len([r for r in book.cashflows if r[2] == "margin_fee"]) == 3


def test_historical_margin_fails_closed_without_a_dated_rate():
    d = STAMP.date()
    book = PortfolioLedger(AccountingConfig(), {"A": Instrument(1)})
    book.start_day(d, 0.)
    book.apply(fill(-100, 100.))
    with pytest.raises(ValueError, match="dated.*tariff"):
        book.start_day(d + timedelta(days=1), 0.)


def test_idle_broker_cash_pays_zero_while_benchmark_accrues():
    book = PortfolioLedger(AccountingConfig(), {})
    book.start_day(STAMP.date(), .16)
    book.start_day(STAMP.date() + timedelta(days=3), .16)
    assert book.cash_rub == 1e6
    assert book.benchmark > book.cash_rub


def test_lqdt_empty_rows_and_sale_proceeds_stay_unsettled():
    config = AccountingConfig(cash_mode="lqdt", lqdt_commission_bps=10., lqdt_half_spread_bps=10.)
    book = PortfolioLedger(config, {})
    d = STAMP.date()
    book.start_day(d, 0.)
    book.observe_lqdt(CashFundQuote(d, 1., 1_000_000))
    book.start_day(d + timedelta(days=1), 0.)
    book.observe_lqdt(CashFundQuote(d + timedelta(days=1), 1., 1_000_000))
    assert book.lqdt_units > 0
    units, value = book.lqdt_units, book.lqdt_rub
    for i in range(2, 23):
        day = d + timedelta(days=i)
        book.start_day(day, 0.)
        book.observe_lqdt(CashFundQuote(day, None, 0))
        assert (book.lqdt_units, book.lqdt_rub) == (units, value)
    book.request_lqdt_cash(1e6)
    book.start_day(d + timedelta(days=23), 0.)
    book.observe_lqdt(CashFundQuote(d + timedelta(days=23), 1.1, 1_000_000))
    assert book.lqdt_units == 0
    assert book.lqdt_pending_rub > 0
    assert book.cash_rub < book.equity()
    assert book.tax_due() > 0
    book.start_day(d + timedelta(days=24), 0.)
    assert book.lqdt_pending_rub == 0


def test_year_end_tax_retains_unpaid_balance_without_creating_cash_debt():
    book = PortfolioLedger(AccountingConfig(target_aum_rub=100_000), {"A": Instrument(1)})
    book.start_day(STAMP.date(), 0.)
    book.apply(fill(1000, 100.))
    book.apply(fill(-1000, 200.))
    book.apply(fill(1000, 200.))
    book.start_day(STAMP.date().replace(year=2026), 0.)
    assert (book.cash_rub, book.tax_liability_rub, book.tax_paid, book.overdraft_rub) == (0., 13000., 0., 0.)
    book.apply(fill(-100, 200.))
    assert (book.cash_rub, book.tax_liability_rub, book.tax_paid) == (7000., 0., 13000.)


def test_cash_reserve_and_margin_earmark_are_separate():
    book = PortfolioLedger(AccountingConfig(target_aum_rub=100_000, cash_mode="lqdt"),
                           {"A": Instrument(1), "F": Instrument(1, 1., True, 30_000.)})
    book.cash_rub = 60_000
    book.lqdt_units = 40_000
    book.lqdt_mark = 1.
    book.lqdt_rub = 40_000
    book.apply(fill(1, 100., "F"))
    assert book.available_cash() == pytest.approx(45_000.)
    book.lqdt_rub = 10_000
    assert book.available_cash() == pytest.approx(23_800.)


def test_margin_call_waits_for_a_tradable_bar_and_pays_execution_costs():
    def bar(i, price, volume=10_000):
        ts = STAMP + timedelta(minutes=i)
        return Bar("A", ts, ts + timedelta(minutes=1), price, price, price, price, volume,
                   float(volume * price))

    gap = replace(bar(2, 6000.), open=100., low=100.)
    bars = (bar(0, 100.), bar(1, 100.), gap, bar(3, 6000., 0), bar(4, 6000.), bar(5, 6000.))
    data = Dataset(bars, (Universe(STAMP.date(), STAMP, ("A",)),))
    data = replace(data, short_limits=(ShortLimit("A", STAMP, bars[-1].end, 100_000),))

    class Short:
        def on_bar(self, ctx):
            if ctx.as_of == bars[0].end:
                return [Signal("A", -1, 1., 20)]
            return []
    cfg = EngineConfig(execution=ExecutionConfig(commission_bps=4, fixed_half_spread_bps=8))
    result = BacktestEngine(cfg, {"A": Instrument(1)}).run(Short(), data)
    margin_fills = [f for _, f, _ in result.fills if f.reason == "margin_call"]
    assert margin_fills and margin_fills[0].ts >= bars[4].start
    assert all(f.commission > 0 and f.price > f.reference for f in margin_fills)
    assert result.counters["margin_shortfall_rub"] > 0



def test_historical_margin_switches_grid_at_the_calendar_boundary(tmp_path):
    d = STAMP.date()
    path = tmp_path / "historical.json"
    ranges = [(d + timedelta(days=1), d + timedelta(days=1), 10),
              (d + timedelta(days=2), d + timedelta(days=3), 20)]
    path.write_text(json.dumps({"schedules": [
        {"source": "fixture", "effective_from": str(first), "effective_through": str(last),
         "plans": {"investor": [{"maximum_rub": None, "fee_rub": fee}]}}
        for first, last, fee in ranges
    ]}))
    book = PortfolioLedger(AccountingConfig(historical_tariff_path=str(path)), {"A": Instrument(1)})
    book.start_day(d, 0.)
    book.apply(fill(-100, 100.))
    book.start_day(d + timedelta(days=3), 0.)
    assert book.accrued_borrow_rub == 50.
    assert [r[3] for r in book.cashflows if r[2] == "margin_fee"] == [-10., -20., -20.]


def test_cash_fund_runs_through_engine_and_experiment_without_historical_price_leakage(tmp_path):
    d = STAMP.date()
    bars = tuple(Bar("A", STAMP + timedelta(days=i), STAMP + timedelta(days=i, minutes=1),
                     100., 100., 100., 100., 100_000, 10_000_000.) for i in range(3))
    data = Dataset(bars, (Universe(d, STAMP, ("A",)),), cash_fund_quotes=(
        CashFundQuote(d, 1., 1_000_000),
        CashFundQuote(d + timedelta(days=1), 1.1, 1_000_000),
        CashFundQuote(d + timedelta(days=2), None, 0),
    ))
    settings = EngineConfig(accounting=AccountingConfig(cash_mode="lqdt"))
    specs = {"A": Instrument(1)}

    class Cash:
        def on_bar(self, ctx):
            return []

    engine = BacktestEngine(settings, specs)
    assert_no_lookahead(engine, Cash, data, [bars[1].end])
    result = engine.run(Cash(), data)
    assert result.equity[-1].lqdt_units == 20_000
    assert result.equity[-1].lqdt_rub == pytest.approx(22_000)
    assert result.counters["cash_fund_untradable_quotes"] == 1
    assert result.counters["lqdt_fees_rub"] > 0
    report = run_experiment(ExperimentConfig("fund", settings, robustness=False), Cash,
                            data, specs, profile={}, output_root=tmp_path)
    base = report["scenarios"]["BASE_REALISTIC"]
    assert base["accounting"]["cash_mode"] == "lqdt"
    assert base["accounting"]["margin_mode"] == "historical"
    assert base["counters"]["lqdt_units"] == 20_000



def test_spot_leverage_is_opt_in_and_charges_the_cash_debit():
    d = STAMP.date()
    order = fill(1500, 100.)
    cash_only = PortfolioLedger(AccountingConfig(target_aum_rub=100_000), {"A": Instrument(1)})
    assert not cash_only.can_open(order)
    leveraged = PortfolioLedger(AccountingConfig(target_aum_rub=100_000, margin_mode="tariff_scenario",
                                                spot_long_initial_margin=.50), {"A": Instrument(1)})
    leveraged.start_day(d, 0.)
    assert leveraged.can_open(order)
    leveraged.apply(order)
    assert leveraged.cash_rub == -50_000.
    assert leveraged.maintenance_shortfall() == 0.
    leveraged.start_day(d + timedelta(days=3), 0.)
    assert leveraged.accrued_borrow_rub == 120.
    leveraged.marks["A"] = 20.
    assert leveraged.maintenance_shortfall() > 0.



def test_lqdt_cash_request_preserves_pledged_collateral():
    config = AccountingConfig(target_aum_rub=100_000, cash_mode="lqdt", lqdt_participation=1.)
    book = PortfolioLedger(config, {"F": Instrument(1, 1., True, 50_000.)})
    d = STAMP.date()
    book.start_day(d, 0.)
    book.observe_lqdt(CashFundQuote(d, 1., 1_000_000))
    book.start_day(d + timedelta(days=1), 0.)
    book.observe_lqdt(CashFundQuote(d + timedelta(days=1), 1., 1_000_000))
    book.apply(fill(1, 100., "F"))
    units = book.lqdt_units
    book.request_lqdt_cash(100_000.)
    book.start_day(d + timedelta(days=2), 0.)
    book.observe_lqdt(CashFundQuote(d + timedelta(days=2), 1., 1_000_000))
    assert 0 < book.lqdt_units < units
    assert book.lqdt_rub * (1 - config.lqdt_haircut) >= book.margin()
