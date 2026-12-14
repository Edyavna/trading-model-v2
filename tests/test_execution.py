from dataclasses import replace
from datetime import timedelta

import polars as pl
import pytest

from trading_model.engine import BacktestEngine, EngineConfig
from trading_model.execution import (
    HISTORICAL_STRICT,
    STRESS_CALIBRATION,
    ExecutionConfig,
    ExecutionModel,
)
from trading_model.types import Delisting, Fill, Signal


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


@pytest.mark.parametrize("empty", [{"synthetic": True}, {"volume": 0}, {"value_rub": 0.}])
def test_empty_minute_cancels_entry_and_delays_exit(sample, empty):
    data, specs = sample
    bars = data.bars
    engine = BacktestEngine(EngineConfig(), specs)
    invalid = replace(bars[1], **empty)
    cancelled = engine.run(Entry(), replace(data, bars=(bars[0], invalid, *bars[2:])))
    assert not cancelled.fills
    invalid = replace(bars[2], **empty)
    delayed = engine.run(Entry(), replace(data, bars=(*bars[:2], invalid, *bars[3:])))
    assert delayed.fills[-1][1].ts == bars[3].start
    assert delayed.fills[-1][1].reference == 107
    assert delayed.counters["delayed_exits_count"] == 1


@pytest.mark.parametrize("qty", [10, 5000])
def test_opening_fill_ignores_current_bar_turnover(sample, qty):
    data, specs = sample
    bar = data.bars[1]
    model = ExecutionModel(ExecutionConfig())
    assert model.market(bar, specs["A"], qty, data.bars[0].end) is None
    fills = [
        model.market(replace(bar, value_rub=turnover), specs["A"], qty,
                     data.bars[0].end, sigma=.02, opening_turnover_rub=1_000_000)
        for turnover in (100_000, 1_000_000, 10_000_000)
    ]
    assert fills[0] is not None
    assert fills[0] == fills[1] == fills[2]
    assert model.market(replace(bar, value_rub=0), specs["A"], qty,
                        bar.start, opening_turnover_rub=1_000_000) is None


def test_engine_opening_fill_uses_completed_bar(sample):
    data, specs = sample
    first, opening, *rest = data.bars
    engine = BacktestEngine(EngineConfig(), specs)
    baseline = engine.run(Entry(), data).fills[0][1]
    changed = replace(opening, volume=0, value_rub=0)
    result = engine.run(Entry(), replace(data, bars=(first, changed, *rest)))
    assert not result.fills
    changed = replace(opening, value_rub=1_000)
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



@pytest.mark.parametrize("empty", [{"volume": 0}, {"value_rub": 0.}])
def test_empty_gap_cannot_trigger_protection_or_change_the_mark(sample, empty):
    data, specs = sample
    first, entry, gap, *_ = data.bars

    class StopEntry(Entry):
        def on_bar(self, ctx):
            return [replace(signal, stop_pct=.05, horizon_bars=20) for signal in super().on_bar(ctx)]

    empty_gap = replace(gap, open=60., low=60., high=61., close=61., **empty)
    result = BacktestEngine(EngineConfig(), specs).run(
        StopEntry(), replace(data, bars=(first, entry, empty_gap)))
    assert [fill.reason for _, fill, _ in result.fills] == ["entry"]
    assert result.equity[-1].close == result.equity[-2].close
    assert result.equity[-1].worst == result.equity[-2].close


@pytest.mark.parametrize("gap", [timedelta(days=3), timedelta(minutes=10)])
def test_session_open_uses_matching_completed_minutes_or_skips(sample, gap):
    data, specs = sample
    first, closing, opening = data.bars[:3]
    monday = replace(opening, start=first.start + gap, end=first.end + gap)
    friday = replace(closing, value_rub=100.)
    if gap.days:
        friday = replace(friday, start=first.start + timedelta(hours=8, minutes=39),
                         end=first.end + timedelta(hours=8, minutes=39))

    class AtClose(Entry):
        def on_bar(self, ctx):
            return [Signal("A", 1, 1., 1)] if ctx.as_of == friday.end else []

    # For the intraday restart, prior days have an opening at the same clock time.
    prior_session = timedelta(days=3 if gap.days else 1)
    matching = replace(first, start=monday.start - prior_session,
                       end=monday.end - prior_session, value_rub=5_000_000)
    second = replace(matching, start=matching.start - timedelta(days=1),
                     end=matching.end - timedelta(days=1), value_rub=15_000_000)
    third = replace(second, start=second.start - timedelta(days=1),
                    end=second.end - timedelta(days=1), value_rub=80_000_000)
    d = replace(data, bars=(third, second, matching, friday, monday))
    cold = BacktestEngine(EngineConfig(), specs).run(AtClose(), d)
    assert not cold.fills
    assert cold.counters["missing_opening_reference_orders"] == 1

    cfg = ExecutionConfig(opening_lookback_sessions=3, opening_min_sessions=3)
    model = ExecutionModel(cfg)
    warm = BacktestEngine(EngineConfig(execution=cfg), specs).run(AtClose(), d)
    expected = model.market(monday, specs["A"], 970, friday.end,
                            opening_turnover_rub=15_000_000, sigma=.02)
    assert (warm.fills[0][1].price, warm.fills[0][1].qty) == (expected.price, expected.qty)


def test_l2_size_buckets_and_all_in_slippage(sample, tmp_path):
    data, specs = sample
    bar = data.bars[0]
    amounts = (50_000, 200_000, 500_000, 1_000_000)
    rows = [dict(secid="A", hour_msk=10, side="buy", amount_rub=size,
                 first_session="2025-01-02", last_session="2025-01-09",
                 spread_bps_p50=20., slippage_bps_p50=15. + i,
                 slippage_bps_p90=40. + i, max_order_rub_l2=2_000_000.)
            for i, size in enumerate(amounts)]
    path = tmp_path / "profile.parquet"
    pl.from_dicts(rows[::-1]).write_parquet(path)
    profile = ExecutionModel.load_profile(path)
    assert len(profile) == 4
    model = ExecutionModel(ExecutionConfig(max_participation_rate=1.), profile)
    for amount, bucket in ((50_000, 50_000), (50_001, 200_000), (500_001, 1_000_000)):
        selected, reason = model.select_calibration("A", bar.start, 1, amount)
        assert reason is None
        assert selected["amount_rub"] == bucket
    assert model.select_calibration("A", bar.start, 1, 1_000_001) == (None, "above_max_order_bucket")
    same_day = bar.start - timedelta(days=1)
    assert model.select_calibration("A", same_day, 1, 60_000) == (None, "profile_not_yet_available")
    stress_model = ExecutionModel(model.config, profile, calibration_mode=STRESS_CALIBRATION)
    assert stress_model.select_calibration("A", same_day, 1, 60_000)[0]["amount_rub"] == 200_000
    profile[("A", 10, "buy", 500_000)]["slippage_bps_p50"] = None
    assert model.select_calibration("A", bar.start, 1, 200_001) == (None, "slippage_quantile_unavailable")
    base = model.market(bar, specs["A"], 600, bar.start, sigma=.08,
                        opening_turnover_rub=5_000_000)
    stress_config = replace(model.config, l2_slippage_quantile="p90", spread_multiplier=2)
    stress = ExecutionModel(stress_config, profile).market(
        bar, specs["A"], 600, bar.start, sigma=.08, opening_turnover_rub=5_000_000)
    assert base.price == pytest.approx(100.16)
    assert stress.price == pytest.approx(100.41)


def test_market_fill_marks_missing_profile_fallback(sample):
    data, specs = sample
    bar = data.bars[0]
    fill = ExecutionModel(ExecutionConfig()).market(
        bar, specs["A"], 100, bar.start, opening_turnover_rub=5_000_000
    )
    assert fill.execution_source == "heuristic_fallback:profile_missing"


def test_market_fill_marks_l2_profile_source(sample, tmp_path):
    data, specs = sample
    bar = data.bars[0]
    path = tmp_path / "profile.parquet"
    pl.from_dicts([dict(secid="A", hour_msk=10, side="buy", amount_rub=50_000,
                        first_session="2025-01-02", last_session="2025-01-09",
                        spread_bps_p50=20., slippage_bps_p50=15.,
                        slippage_bps_p90=40., max_order_rub_l2=2_000_000.)]).write_parquet(path)
    model = ExecutionModel(ExecutionConfig(max_participation_rate=1.),
                           ExecutionModel.load_profile(path))
    fill = model.market(bar, specs["A"], 100, bar.start, opening_turnover_rub=5_000_000)
    assert fill.execution_source == "l2_profile"


@pytest.mark.parametrize(("mode", "bucket", "changes", "source"), [
    (HISTORICAL_STRICT, 50_000, {}, "l2_profile"),
    (STRESS_CALIBRATION, 50_000, {"last_session": "2025-01-11"}, "l2_profile_stress"),
    (HISTORICAL_STRICT, 50_000, {"last_session": "2025-01-10"},
     "heuristic_fallback:profile_not_yet_available"),
    (HISTORICAL_STRICT, 1_000, {}, "heuristic_fallback:above_max_order_bucket"),
    (HISTORICAL_STRICT, 50_000, {"slippage_bps_p50": None},
     "heuristic_fallback:slippage_quantile_unavailable"),
    (HISTORICAL_STRICT, 50_000, {"max_order_rub_l2": 0}, "heuristic_fallback:depth_unavailable"),
    (HISTORICAL_STRICT, 50_000, {"side": "sell"}, "heuristic_fallback:ticker_hour_side_uncovered"),
])
def test_market_execution_source(sample, mode, bucket, changes, source):
    data, specs = sample
    bar = data.bars[0]
    row = dict(last_session="2025-01-09", slippage_bps_p50=10., max_order_rub_l2=100_000, side="buy")
    row.update(changes)
    profile = {("A", 10, row["side"], bucket): row}
    model = ExecutionModel(ExecutionConfig(), profile, calibration_mode=mode)
    fill = model.market(bar, specs["A"], 100, bar.start, opening_turnover_rub=5_000_000)
    assert fill.execution_source == source


@pytest.mark.parametrize("reason", ["margin_call", "delisting", "roll_close", "roll_open"])
def test_forced_execution_source(sample, reason):
    data, specs = sample
    ts = data.bars[0].start
    fill = ExecutionModel(ExecutionConfig()).forced(ts, "A", specs["A"], -10, 100, reason)
    assert fill.execution_source == "forced_fixed_spread"


def test_unmarked_fill_source(sample):
    ts = sample[0].bars[0].start
    assert Fill(ts, ts, "A", 10, 100., 100., 0., 1000., "manual").execution_source == "unknown"
