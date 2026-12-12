from dataclasses import replace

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



def test_capacity_reports_strict_and_later_profile_stress_separately(sample, tmp_path):
    dataset, specs = sample
    day = dataset.universes[0].effective
    dataset = replace(dataset, adv=(("A", day, 100_000_000.),))
    rows = [
        dict(secid="A", hour_msk=10, side=side, amount_rub=1_000_000,
             first_session="2026-12-01", last_session="2026-12-10",
             slippage_bps_p50=20., slippage_bps_p90=40., max_order_rub_l2=1_000_000.)
        for side in ("buy", "sell")
    ]
    profile = {(r["secid"], r["hour_msk"], r["side"], r["amount_rub"]): r for r in rows}
    strict = run_experiment(ExperimentConfig("strict"), Once, dataset, specs, profile=profile,
                            profile_source="test calibration", output_root=tmp_path)
    stress = run_experiment(ExperimentConfig("stress", stress_calibration=True), Once, dataset,
                            specs, profile=profile, profile_source="test calibration",
                            output_root=tmp_path)
    for report in (strict, stress):
        base = report["scenarios"]["BASE_REALISTIC"]
        assert base["estimated_capacity_rub"] is None
        assert base["capacity_calibration"]["mode"] == "historical_strict"
        assert base["capacity_calibration"]["reasons"]["profile_not_yet_available"] > 0
    assert "stress_calibration" not in strict["scenarios"]["BASE_REALISTIC"]
    assert ((tmp_path / "strict/fills.parquet").read_bytes()
            == (tmp_path / "stress/fills.parquet").read_bytes())
    diagnostic = stress["scenarios"]["BASE_REALISTIC"]["stress_calibration"]
    assert diagnostic["mode"] == "stress_calibration"
    assert diagnostic["profile_source"] == "test calibration"
    assert diagnostic["first_session"] == "2026-12-01"
    assert diagnostic["last_session"] == "2026-12-10"
    assert diagnostic["reasons"].get("profile_not_yet_available", 0) == 0
    assert diagnostic["rows"][0]["limits_supported"]



def test_stress_capacity_explains_missing_profile(sample, tmp_path):
    dataset, specs = sample
    report = run_experiment(ExperimentConfig("missing", robustness=False, stress_calibration=True),
                            Once, dataset, specs, profile={}, output_root=tmp_path)
    diagnostic = report["scenarios"]["BASE_REALISTIC"]["stress_calibration"]
    assert diagnostic["estimated_capacity_rub"] is None
    assert diagnostic["reasons"] == {"profile_missing": 1, "adv_missing": 1}
