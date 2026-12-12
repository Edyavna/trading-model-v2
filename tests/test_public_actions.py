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


def test_verified_weekend_settlement_survives_aggregator_conflict(reconciler):
    days = ["2025-07-17", "2025-07-18", "2025-07-21"]
    record = "2025-07-20"
    candidate = dict(secid="ROSN", record_date=record, source="smartlab", url="aggregator",
                     amount=14.68, last_buy_source=days[1])
    official = dict(secid="ROSN", record_date=record, source="issuer", dividend_gross_rub=14.68,
                    cum_div_date=days[0], ex_div_date=days[1], settlement_source="broker")
    accepted, unresolved = reconciler["reconcile"]([candidate], [official], {}, days)
    assert len(accepted) == 1
    assert accepted[0]["ex_div_date"] == days[1]
    assert accepted[0]["amount"] == 14.68
    assert "broker" in accepted[0]["sources"]
    assert unresolved == [("ROSN", record, "calendar_conflict")]


def test_single_calendar_requires_unambiguous_amount_and_date(reconciler):
    sessions = ["2024-06-11", "2024-06-13", "2024-06-14"]
    row = dict(secid="X", record_date=sessions[2], source="smartlab", url="calendar",
               amount=17.35, last_buy_source=sessions[1])
    reconcile = reconciler["reconcile"]
    accepted, unresolved = reconcile([row], [], {}, sessions)
    assert not unresolved
    assert accepted[0]["evidence"] == "single_public_source"
    assert accepted[0]["amount"] == 17.35
    assert not reconcile([row, dict(row, amount=20.0)], [], {}, sessions)[0]
    assert not reconcile([dict(row, last_buy_source=sessions[0])], [], {}, sessions)[0]


@pytest.mark.parametrize(
    ("sessions", "record", "buy", "ex"),
    [
        (["2021-07-07", "2021-07-08", "2021-07-09", "2021-07-12"],
         "2021-07-10", "2021-07-07", "2021-07-08"),
        (["2025-11-03", "2025-11-04", "2025-11-05"],
         "2025-11-05", "2025-11-03", "2025-11-04"),
    ],
)
def test_settlement_deadline_uses_only_clearing_days(reconciler, sessions, record, buy, ex):
    candidates = [dict(secid="X", record_date=record, source=source,
                       url=source, amount=1.0, last_buy_source=buy)
                  for source in ("smartlab", "dohod")]
    settlements = reconciler["settlement_sessions"](sessions, {"2025-11-04": False})
    accepted, unresolved = reconciler["reconcile"](candidates, [], {}, sessions, settlements)
    assert unresolved == []
    assert accepted[0]["ex_div_date"] == ex
