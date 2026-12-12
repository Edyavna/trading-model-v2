from dataclasses import replace
from datetime import timedelta

import numpy as np
import polars as pl
import pytest

from trading_model import metrics
from trading_model.accounting import AccountingConfig
from trading_model.allocator import AllocationConfig
from trading_model.engine import BacktestEngine, EngineConfig


@pytest.mark.parametrize(("opening_price", "turnover", "daily", "expected"), [
    (90.525, 596_740.8, .018105, False),
    (90.525, 596_740.8 * 5000, .018105, False),
    (90.525, 596_740.8, 90.525, False),
    (.018105, 596_740.8, .0182, True),
])
def test_opening_price_units(opening_price, turnover, daily, expected):
    from trading_model import opening

    assert opening.compatible_price_units(opening_price=opening_price, volume=32_960_000,
                                          value_rub=turnover, daily_reference=daily) is expected


def test_first_opening_minute_is_chronological_for_each_key(sample):
    from trading_model.opening import first_opening_minutes

    bar = sample[0].bars[0]
    rows = pl.DataFrame({
        "secid": ["B", "A", "A", "B", "A"],
        "day": ["2025-01-10"] * 5,
        "ts_utc": [bar.end, bar.end, bar.start, bar.start, bar.start - timedelta(minutes=1)],
        "session_phase": ["main", "main", "open_auction", "main", "morning"],
        "is_synthesized": [False, False, False, True, False],
        "volume_shares": [10] * 5,
        "value_rub": [1000.] * 5,
    })
    expected = [("A", bar.start), ("B", bar.end)]
    for frame in (rows, rows.reverse()):
        assert first_opening_minutes(frame).select("secid", "ts_utc").rows() == expected


def test_paired_bootstrap_resamples_common_dates_and_compounds():
    values = np.array([-.10, .08, .20, -.04, .03])
    assert metrics.paired_bootstrap_interval(values, values) == [0., 0.]
    interval = metrics.paired_bootstrap_interval(np.full(5, .10), np.full(5, .05))
    assert interval == pytest.approx([1.10**5 - 1.05**5] * 2)
    paired = metrics.paired_bootstrap_interval(values, values / 2, seed=19)
    swapped = metrics.paired_bootstrap_interval(values / 2, values, seed=19)
    assert paired == pytest.approx([-swapped[1], -swapped[0]])


def test_engine_rebalances_held_position_selling_before_buying(sample):
    from trading_model.engine import TargetRebalance

    data, specs = sample
    bars = tuple(bar for original in data.bars for bar in (original, replace(original, secid="B")))
    universe = replace(data.universes[0], tickers=("A", "B"), sectors=(("A", "s1"), ("B", "s2")))
    settings = EngineConfig(accounting=AccountingConfig(target_aum_rub=100_000),
                            allocation=AllocationConfig(max_sector_exposure=1.))
    engine = BacktestEngine(settings, {**specs, "B": specs["A"]})
    first, second = data.bars[1:3]
    schedule = {
        first.end: TargetRebalance(first.start, {"B": 810}),
        second.end: TargetRebalance(second.start, {"A": 810, "B": 100}),
    }
    result = engine.run_target_rebalances(replace(data, bars=bars, universes=(universe,)), schedule)
    fills = [f for _, f, _ in result.fills]
    assert [(f.secid, f.qty) for f in fills] == [("B", 810), ("B", -710), ("A", 810)]
    assert [f.ts for f in fills] == [first.end, second.end, second.end]
    assert result.unresolved == {"A": 810, "B": 100}
    assert result.equity[-1].cash_rub > 0



def test_incompatible_first_minute_is_excluded_without_falling_back(sample):
    from trading_model.opening import checked_opening_bars

    original = sample[0].bars[0]
    rows = pl.DataFrame({
        "secid": ["VTBR", "VTBR", "A"],
        "day": ["2025-01-10"] * 3,
        "ts_utc": [original.start, original.end, original.start],
        "session_phase": ["open_auction", "main", "open_auction"],
        "is_synthesized": [False] * 3,
        "volume_shares": [32_960_000, 32_960_000, 1_000],
        "value_rub": [596_740.8, 596_740.8, 100_000],
        "open": [90.525, .018105, 100.],
        "high": [90.525, .018105, 100.],
        "low": [90.525, .018105, 100.],
        "close": [90.525, .018105, 100.],
    })
    bars, rejected = checked_opening_bars(rows, {"VTBR": .018105, "A": 100.})
    assert [(bar.secid, bar.start, bar.end) for bar in bars] == [("A", original.start, original.end)]
    assert rejected["VTBR"]["minute_vwap"] == pytest.approx(.018105)
    assert rejected["VTBR"]["bar_start"] == original.start.isoformat()
