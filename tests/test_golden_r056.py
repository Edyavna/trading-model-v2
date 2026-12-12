"""Analytical compatibility fixture for the accounting component of the R056 bridge."""
import pytest

from trading_model.accounting import AccountingConfig, PortfolioLedger
from trading_model.execution import ExecutionConfig, ExecutionModel


def test_flat_cashflow_compatibility_fixture(sample):
    data, instruments = sample
    book = PortfolioLedger(AccountingConfig(apply_income_tax=False, borrow_spread=0), instruments)
    model = ExecutionModel(ExecutionConfig(commission_bps=25, fixed_half_spread_bps=0, impact_coeff=0))
    opening, closing = data.bars[0], data.bars[-1]
    book.start_day(opening.start.date(), 0.)
    book.apply(model.market(opening, instruments["A"], 100, opening.start,
                           opening_turnover_rub=10_000_000))
    book.apply(model.market(closing, instruments["A"], -100, opening.start,
                           opening_turnover_rub=10_000_000))
    expected = 1_000_000 + 100 * (110 - 100) - .0025 * 100 * (110 + 100)
    assert book.equity() == pytest.approx(expected, abs=1e-8)

