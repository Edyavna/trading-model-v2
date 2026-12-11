from dataclasses import replace
from datetime import timedelta

import pytest

from trading_model.data_view import MarketIndex, PointInTimeMarketView
from trading_model.engine import BacktestEngine, EngineConfig, assert_no_lookahead
from trading_model.types import Signal, Universe


class Control:
    def on_bar(self, ctx):
        bars = ctx.bars("A", 2)
        return [Signal("A", 1, 1., 2)] if len(bars) == 1 else []


def test_causal_prefix_matches(sample):
    dataset, instruments = sample
    engine = BacktestEngine(EngineConfig(), instruments)
    assert_no_lookahead(engine, Control, dataset, [bar.end for bar in dataset.bars[:3]])
    result = engine.run(Control(), dataset)
    assert result.fills[0][1].price > dataset.bars[1].open
    assert result.fills[0][1].signal_ts == dataset.bars[0].end


def test_detector_catches_future_shift(sample):
    dataset, instruments = sample

    def prepare(data):
        future = {left.end: right.close for left, right in zip(data.bars, data.bars[1:], strict=False)}

        class Leaky:
            def on_bar(self, ctx):
                return [Signal("A", 1, future[ctx.as_of], 2)] if ctx.as_of in future else []

        return Leaky()

    with pytest.raises(AssertionError, match="prefix: signals"):
        assert_no_lookahead(BacktestEngine(EngineConfig(), instruments), None, dataset,
                            [dataset.bars[0].end], prepare=prepare)


def test_pit_boundary_and_future_universe(sample):
    dataset, _ = sample
    first = dataset.bars[0]
    dataset = replace(dataset, universes=dataset.universes + (
        Universe(first.start.date(), first.end + timedelta(seconds=1), ("FUTURE",)),))
    idx = MarketIndex(dataset)
    assert PointInTimeMarketView(idx, first.start).bars("A") == ()
    ctx = PointInTimeMarketView(idx, first.end)
    assert ctx.bars("A") == (first,)
    assert ctx.universe() == ("A",)
    assert PointInTimeMarketView(idx, first.end + timedelta(seconds=1)).universe() == ("FUTURE",)
