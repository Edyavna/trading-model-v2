from dataclasses import replace
from datetime import timedelta
from math import pi, sqrt
from statistics import median

import polars as pl
import pytest

from trading_model.accounting import AccountingConfig, PortfolioLedger
from trading_model.engine import BacktestEngine, EngineConfig, TargetRebalance, _Simulation
from trading_model.execution import ExecutionConfig
from trading_model.experiment import ExperimentConfig, run_experiment, trade_rows
from trading_model.metrics import deflated_threshold
from trading_model.types import Dividend, Instrument, Signal, Split
from trading_model.validation import LabelWindow, PurgedCPCV


def test_expected_maximum():
    values = [deflated_threshold(n, 1.) for n in (1., 1.01, 1.2, 1.25, 2., 31.)]
    assert values[0] == 0.
    assert all(a < b for a, b in zip(values, values[1:], strict=False))
    assert values[-2] == pytest.approx(1 / sqrt(pi))
    assert values[-1] == pytest.approx(2.0564641)


class Entry:
    def on_bar(self, ctx):
        return [Signal("A", 1, 1., 2)] if len(ctx.bars("A", 2)) == 1 else []


def test_other_market_clock_cannot_cancel_entry(sample):
    data, specs = sample
    first, other, *rest = data.bars
    sparse = replace(data, bars=(first, *rest))
    mixed = replace(sparse, bars=(*sparse.bars, replace(other, secid="F")))
    engine = BacktestEngine(EngineConfig(), {**specs, "F": Instrument(1, 1., True, 100.)})
    baseline = engine.run(Entry(), sparse)
    assert baseline.fills
    assert engine.run(Entry(), mixed).fills == baseline.fills


def test_open_trade_and_bootstrap_report(sample, tmp_path):
    data, specs = sample
    data = replace(data, bars=data.bars[:3])
    engine = BacktestEngine(EngineConfig(), specs)
    row, = trade_rows(engine.run(Entry(), data))
    assert row["status"] == "open"
    assert row["unrealized_rub"] > 0
    cfg = ExperimentConfig("task6", robustness=False, bootstrap_block_sessions=9, validate_pbo=True)
    report = run_experiment(cfg, Entry, data, specs, profile={}, output_root=tmp_path)
    base = report["scenarios"]["BASE_REALISTIC"]
    assert base["bootstrap_block_sessions"] == 9
    assert base["n_trades"] == 0
    assert base["n_open_trades"] == 1
    assert report["validation"]["pbo"]["status"] == "skipped"
    assert base["unknown_sector_exposure"] > 0
    exported = pl.read_parquet(tmp_path / "task6/trades.parquet")
    assert set(exported["status"]) == {"open"}
    assert base["trade_net_pnl_rub"] == pytest.approx(base["nav_pnl_rub"])


def test_cpcv_rejects_missing_combination(sample):
    stamp = sample[0].bars[0].start
    labels = [LabelWindow(stamp + timedelta(days=i), stamp + timedelta(days=i)) for i in range(8)]
    days = [row.session for row in labels]
    cv = PurgedCPCV(4, 2, 0)
    folds = list(cv.split(labels, days))
    with pytest.raises(ValueError, match="missing combinations"):
        cv.paths(folds[1:], labels, days)


def test_unknown_sectors_do_not_pool():
    from trading_model.allocator import known_sector

    assert known_sector({"A": "unknown"}, "A") is None
    assert known_sector({}, "A") is None
    assert known_sector({"A": "oil"}, "A") == "oil"


def test_intraday_sigma_uses_prior_completed_ranges(sample):
    data, specs = sample
    book = _Simulation(BacktestEngine(EngineConfig(), specs), PortfolioLedger(EngineConfig().accounting, specs), ())
    bar = data.bars[5]
    for prior, span in zip(data.bars[:5], (2, 2, 2, 2, 30), strict=True):
        book.observe_bars((replace(prior, high=prior.open + span, low=prior.open),))
    assert book.intraday_sigma(bar) == pytest.approx(median([*(2 / b.open for b in data.bars[:4]), 30 / data.bars[4].open]))



def test_validation_opt_in_publishes_paths_and_pbo(sample, tmp_path):
    data, specs = sample
    stamp = data.bars[0].start
    labels = [LabelWindow(stamp + timedelta(days=i), stamp + timedelta(days=i)) for i in range(8)]
    days = [row.session for row in labels]
    cfg = ExperimentConfig("validation", robustness=False, validate_cpcv=True, validate_pbo=True)
    report = run_experiment(cfg, Entry, data, specs, profile={}, output_root=tmp_path,
                            cpcv=(PurgedCPCV(4, 2, 0), labels, days),
                            pbo=(("a", "b"), [[2, 1], [1, 2]], [[1, 2], [1, 2]]))
    assert report["validation"]["cpcv"]["paths"] == 3
    assert report["validation"]["pbo"]["probability"] == .5


def test_attribution_reconciles_partial_sale_split_and_dividend(sample):
    data, specs = sample
    first = data.bars[0]
    def at(offset, price):
        start = first.start + timedelta(days=offset)
        return replace(first, start=start, end=start + (first.end - first.start),
                       open=price, high=price, low=price, close=price)

    entry, partial, last = at(0, 100.), at(1, 110.), at(2, 55.)
    split = Split("A", last.start.date(), 2, 1)
    dividend = Dividend("A", last.start.date(), None, 1.)
    data = replace(data, bars=(entry, partial, last), splits=(split,), dividends=(dividend,))
    engine = BacktestEngine(
        EngineConfig(accounting=AccountingConfig(dividend_tax=0.),
                     execution=ExecutionConfig(commission_bps=0, fixed_half_spread_bps=0, impact_coeff=0)), specs)
    result = engine.run_target_rebalances(data, {
        entry.end: TargetRebalance(entry.start, {"A": 100}),
        partial.end: TargetRebalance(partial.start, {"A": 40}),
    })
    row, = trade_rows(result)
    assert row["remaining_qty"] == 80
    assert row["dividend_rub"] == 80
    assert row["realized_rub"] == 600
    assert row["unrealized_rub"] == 400
    assert row["net_pnl_rub"] == result.equity[-1].close - result.initial_capital == 1080


def test_foreign_bar_does_not_accelerate_exit(sample):
    data, specs = sample
    first, second, other, *rest = data.bars
    sparse = replace(data, bars=(first, second, *rest))
    mixed = replace(sparse, bars=(*sparse.bars, replace(other, secid="F")))
    engine = BacktestEngine(EngineConfig(), {**specs, "F": Instrument(1, 1., True, 100.)})
    baseline = engine.run(Entry(), sparse)
    assert len(baseline.fills) == 2
    assert engine.run(Entry(), mixed).fills == baseline.fills
