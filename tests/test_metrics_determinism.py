import numpy as np
import polars as pl
import pytest
from scipy.stats import norm

from trading_model.experiment import ExperimentConfig, run_experiment
from trading_model.metrics import (
    breakeven_extra_bps,
    dsr,
    effective_trials,
    minimum_track_record,
    psr,
    sharpe,
    stationary_bootstrap,
)
from trading_model.types import Signal


class Once:
    def on_bar(self, ctx):
        return [Signal("A", 1, 1., 1)] if len(ctx.bars("A", 2)) == 1 else []


def test_sharpe_psr_dsr_and_breakeven():
    returns = np.tile([-.008, .002, .012], 20)
    expected = returns.mean() / returns.std(ddof=1)
    assert sharpe(returns) == expected
    assert psr(returns) > .5
    assert dsr(returns, 1, .2) > dsr(returns, 5, .2) > dsr(returns, 30, .2)
    assert dsr(returns, 5, None) is None
    assert minimum_track_record(returns) >= 2
    assert norm.ppf(psr(returns)) > 0
    assert effective_trials(np.eye(3)) == 3
    assert effective_trials(np.ones((3, 3))) == pytest.approx(1)
    assert breakeven_extra_bps(lambda cost: 0.02 - cost * .001) == pytest.approx(20, abs=.05)
    assert stationary_bootstrap(returns, seed=3) == stationary_bootstrap(returns, seed=3)


def test_report_and_parquet_repeat_bitwise(sample, tmp_path):
    dataset, specs = sample
    cfg = ExperimentConfig("repeat", robustness=True)
    for base in ("first", "second"):
        run_experiment(cfg, Once, dataset, specs, profile={}, cutoffs=[dataset.bars[1].end],
                       output_root=tmp_path / base)
    for name in ("report.json", "trades.parquet", "fills.parquet", "equity_daily.parquet"):
        assert ((tmp_path / "first/repeat" / name).read_bytes()
                == (tmp_path / "second/repeat" / name).read_bytes())


def test_zero_strategy_keeps_trade_schema(sample, tmp_path):
    dataset, specs = sample

    class Cash:
        def on_bar(self, ctx):
            return []

    cfg = ExperimentConfig("cash", robustness=False)
    report = run_experiment(cfg, Cash, dataset, specs, profile={}, output_root=tmp_path)
    assert report["scenarios"]["BASE_REALISTIC"]["n_trades"] == 0
    assert "net_pnl_rub" in pl.read_parquet_schema(tmp_path / "cash/trades.parquet")
    assert "signal_ts" in pl.read_parquet_schema(tmp_path / "cash/fills.parquet")
