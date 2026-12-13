import runpy
from datetime import date, timedelta
from pathlib import Path

import polars as pl
import pytest

COLLECTOR = runpy.run_path(str(Path(__file__).parents[1] / "scripts" / "collectors"
                              / "download_moex_daily_universe.py"))


def test_collector_rejects_2026_before_request():
    with pytest.raises(ValueError, match="Outside"):
        COLLECTOR["fetch"](None, "invalid-path", date="2026-01-01")


def test_universe_uses_only_preceding_sessions():
    sessions = [(date(2023, 1, 1) + timedelta(days=i)).isoformat() for i in range(100)]
    stocks = pl.DataFrame([
        {"tradedate": day, "secid": j, "close": 1.0, "numtrades": 100,
         "value": float(100 - j) if i < 90 else float(j + 1)}
        for i, day in enumerate(sessions) for j in range(41)
    ])
    baseline = COLLECTOR["build_universe"](stocks, sessions)
    assert baseline.group_by("effective_date").len()["len"].to_list() == [40]
    month = baseline.filter(pl.col("effective_date") == "2023-04-01")
    assert month["asof"].unique().to_list() == ["2023-03-31"]
    assert month.sort("liquidity_rank")["secid"].to_list() == list(range(40))


def test_commodity_index_compounds_gross_returns_without_filling_gaps():
    builder = runpy.run_path(str(Path(__file__).parents[1] / "scripts" / "collectors"
                                 / "build_forts_tables.py"))
    result = builder["compound_proxy"]([1.10, .90, None, 1.02])
    assert result[:2] == pytest.approx([110., 99.])
    assert result[2] is None
    assert result[3] == pytest.approx(100.98)


def test_dividend_settlement_transition_and_verified_weekend_record():
    builder = runpy.run_path(str(Path(__file__).parents[1] / "scripts" / "collectors"
                                 / "build_verified_dividends.py"))
    dividend_dates = builder["dividend_dates"]
    july_2023 = ["2023-07-26", "2023-07-27", "2023-07-28", "2023-07-31"]
    assert dividend_dates({"record_date": "2023-07-28"}, july_2023) == (
        "2023-07-26", "2023-07-27")
    assert dividend_dates({"record_date": "2023-07-31"}, july_2023) == (
        "2023-07-28", "2023-07-31")
    event = {"entity_id": "ROSN", "record_date": "2025-07-20", "cum_div_date": "2025-07-17",
             "ex_div_date": "2025-07-18", "settlement_source": "broker"}
    july_2025 = ["2025-07-17", "2025-07-18", "2025-07-21"]
    assert dividend_dates(event, july_2025) == ("2025-07-17", "2025-07-18")
    with pytest.raises(ValueError, match="Invalid verified settlement dates"):
        dividend_dates(dict(event, settlement_source=None), july_2025)
