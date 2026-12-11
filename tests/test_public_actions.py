import runpy
from pathlib import Path

import polars as pl
import pytest


@pytest.fixture
def reconciler(monkeypatch):
    folder = Path(__file__).parents[1] / "scripts" / "collectors"
    monkeypatch.syspath_prepend(str(folder))
    return runpy.run_path(str(folder / "reconcile_public_actions.py"))


def test_split_and_dividend_preserve_close_return_and_intraday_entry(reconciler):
    days = ["2025-01-09", "2025-01-10", "2025-01-13"]
    prices = pl.DataFrame({"secid": ["X"] * 3, "tradedate": days,
                           "open": [100.0, 10.0, 8.0], "close": [100.0, 10.0, 9.0]})
    cash = pl.DataFrame({"secid": ["X"], "tradedate": [days[2]], "cash": [1.0]})
    split = pl.DataFrame({"secid": ["X"], "tradedate": [days[1]], "new_per_old": [10]})
    result = reconciler["adjust"](prices, cash, split)
    assert result["close"].to_list() == pytest.approx([100, 100, 100])
    assert result["close"][-1] / result["open"][-1] == pytest.approx(9 / 8)


def test_matching_aggregators_do_not_prove_pre_split_amount_units(reconciler):
    days = ["2025-01-09", "2025-01-10", "2025-01-13"]
    candidates = [dict(secid="X", record_date=days[1], source=source,
                       url=source, amount=1.0, last_buy_source=None)
                  for source in ("smartlab", "dohod")]
    accepted, unresolved = reconciler["reconcile"](candidates, [], {("X", days[2]): 10}, days)
    assert accepted == []
    assert unresolved == [("X", days[1], "possible_split_adjusted_amount")]
