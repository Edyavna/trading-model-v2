from dataclasses import replace
from datetime import timedelta

import pytest

from trading_model.engine import BacktestEngine, EngineConfig
from trading_model.execution import ExecutionConfig, ExecutionModel
from trading_model.types import Delisting, Signal


class Entry:
    def on_bar(self, ctx):
        return [Signal("A", 1, 1., 1)] if len(ctx.bars("A", 2)) == 1 else []


def test_delay_and_liquidity_lot_rounding(sample):
    data, specs = sample
    cfg = ExecutionConfig(signal_delay_bars=2)
    result = BacktestEngine(EngineConfig(execution=cfg), specs).run(Entry(), data)
    assert result.fills[0][1].reference == 105
    reduced = replace(data.bars[0], value_rub=67_500)
    fill = ExecutionModel(cfg).market(
        reduced, specs["A"], 200, reduced.start, opening_turnover_rub=67_500)
    assert fill.qty == 10
    assert fill.notional <= reduced.value_rub * .02


def test_empty_minute_cancels_entry_and_delays_exit(sample):
    data, specs = sample
    bars = data.bars
    engine = BacktestEngine(EngineConfig(), specs)
    invalid = replace(bars[1], synthetic=True)
    cancelled = engine.run(Entry(), replace(data, bars=(bars[0], invalid, *bars[2:])))
    assert not cancelled.fills
    invalid = replace(bars[2], synthetic=True)
    delayed = engine.run(Entry(), replace(data, bars=(*bars[:2], invalid, *bars[3:])))
    assert delayed.fills[-1][1].reference == 108
    assert delayed.counters["delayed_exits_count"] == 2


@pytest.mark.parametrize("qty", [10, 5000])
def test_opening_fill_ignores_current_bar_turnover(sample, qty):
    data, specs = sample
    bar = data.bars[1]
    model = ExecutionModel(ExecutionConfig())
    assert model.market(bar, specs["A"], qty, data.bars[0].end) is None
    fills = [
        model.market(replace(bar, value_rub=turnover), specs["A"], qty,
                     data.bars[0].end, sigma=.02, opening_turnover_rub=1_000_000)
        for turnover in (0, 1_000_000, 10_000_000)
    ]
    assert fills[0] is not None
    assert fills[0] == fills[1] == fills[2]


def test_engine_opening_fill_uses_completed_bar(sample):
    data, specs = sample
    first, opening, *rest = data.bars
    engine = BacktestEngine(EngineConfig(), specs)
    baseline = engine.run(Entry(), data).fills[0][1]
    changed = replace(opening, volume=0, value_rub=0)
    result = engine.run(Entry(), replace(data, bars=(first, changed, *rest)))
    assert result.fills[0][1] == baseline
    thin = replace(first, value_rub=1)
    result = engine.run(Entry(), replace(data, bars=(thin, opening, *rest)))
    assert not result.fills


@pytest.mark.parametrize(("open_price", "expected"), [(100, 95), (90, 90)])
def test_stop_first_and_adverse_gap(sample, open_price, expected):
    data, _ = sample
    wide = replace(data.bars[0], open=open_price, low=85, high=120)
    assert ExecutionModel.stop_or_take(wide, 1, 100, .05, .1) == ("stop", expected, open_price == 90)


def test_delisting_applies_haircut(sample):
    data, specs = sample
    second = data.bars[1]
    event = Delisting(second.end, "A", .2)
    result = BacktestEngine(EngineConfig(), specs).run(Entry(), replace(data, delistings=(event,)))
    assert result.fills[-1][1].reason == "delisting"
    assert result.fills[-1][1].reference == pytest.approx(second.close * .8)
    assert not result.unresolved


def test_l2_profile_requires_earlier_calibration(sample):
    data, _ = sample
    bar = data.bars[0]
    row = {"last_session": "2025-01-10", "spread_bps_p50": 40., "max_order_rub_l2": 1_000}
    model = ExecutionModel(ExecutionConfig(), {("A", 10, "buy"): row})
    assert model.calibration(bar, 1) is None
    tomorrow = replace(bar, start=bar.start + timedelta(days=1), end=bar.end + timedelta(days=1))
    assert model.calibration(tomorrow, 1) == row
