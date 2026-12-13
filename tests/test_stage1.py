from pathlib import Path

import numpy as np
import polars as pl
import pytest

from trading_model.stage1 import agm_coverage, forward_target, rank_day, residual


def test_rank_ic_and_ordered_quintiles():
    signal = np.arange(10.0)
    ic, quintiles, control, count = rank_day(signal, signal, -signal)
    assert ic == pytest.approx(1.0)
    assert control == pytest.approx(-1.0)
    assert quintiles == [0.5, 2.5, 4.5, 6.5, 8.5]
    assert count == 10


def test_forward_target_enters_next_open_and_stays_inside_development():
    dates = np.array(["2025-12-29", "2025-12-30", "2025-12-31", "2026-01-02"])
    prices = np.array([[80.0], [101.0], [110.0], [400.0]])
    opening = np.array([[80.0], [100.0], [109.0], [401.0]])
    ones = np.ones_like(prices)
    result = forward_target(prices, opening, ones, ones, ones, ones, dates, 2)
    assert result[0, 0] == pytest.approx(0.10 / np.sqrt(2))
    assert np.isnan(result[1:, 0]).all()


def test_residual_parameters_only_depend_on_prior_observations():
    rng = np.random.default_rng(42)
    market = rng.normal(size=(90, 1))
    stock = market + rng.normal(size=(90, 1))
    original = residual(stock, market)
    stock[75:] += 10
    changed = residual(stock, market)
    np.testing.assert_equal(original[:75], changed[:75])
    assert changed[75, 0] - original[75, 0] == pytest.approx(10)


def test_disclosure_coverage_deduplicates_share_classes_and_rejects_late_reports():
    row = dict(entity_id="SBER", record_date="2025-07-18", agm_approved_date="2025-06-30",
               published_date="2025-06-30")
    result = agm_coverage([row, dict(row, secid="SBERP"),
                           dict(row, entity_id="OTHER", published_date="2025-08-01"),
                           dict(row, entity_id="EXTRA", meeting_kind="extraordinary")])
    assert result["by_year"]["2025"] == 1
    assert not result["passes"]


@pytest.mark.parametrize("horizon", [1, 5, 10, 20])
def test_forward_target_clips_in_horizon_volatility_units(horizon):
    dates = np.arange("2022-06-01", "2022-06-22", dtype="datetime64[D]").astype(str)
    opening = np.full((len(dates), 3), 100.0)
    close = opening.copy()
    sigma = np.full_like(close, 0.01)
    close[horizon] *= 1 + np.array([-4.0, 2.0, 4.0]) * 0.01 * np.sqrt(horizon)
    result = forward_target(close, opening, opening[:, :1], opening[:, :1],
                            np.zeros_like(close), sigma, dates, horizon)
    np.testing.assert_allclose(result[0], [-3.0, 2.0, 3.0])


@pytest.mark.parametrize("horizon", [0, -1])
def test_forward_target_rejects_nonpositive_horizon(horizon):
    dates = np.array(["2022-06-01", "2022-06-02"])
    prices = np.ones((len(dates), 1))
    with pytest.raises(ValueError, match="horizon"):
        forward_target(prices, prices, prices, prices, prices, prices, dates, horizon)


def test_price_inputs_warm_up_after_reopening_and_keep_pre_evaluation_targets_missing(
        monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "experiments"))
    import stage1_ic_screener as screener

    monkeypatch.setattr(screener, "TABLES", tmp_path)
    dates = np.arange("2022-03-27", "2022-06-04", dtype="datetime64[D]").astype(str)
    prices = 100.0 * 1.01 ** np.arange(len(dates))
    prices[0] = 1.0
    pl.DataFrame({"tradedate": dates, "secid": "AAA", "close": prices,
                  "open": prices, "value": 1000.0}).write_parquet(tmp_path / "stocks_daily.parquet")
    pl.DataFrame({"tradedate": dates, "secid": "IMOEX", "close": 100.0,
                  "open": 100.0}).write_parquet(tmp_path / "indices_daily.parquet")
    pl.DataFrame({"effective_date": ["2022-05-01", "2022-06-01"],
                  "asof": ["2022-04-29", "2022-05-31"],
                  "secid": ["AAA", "AAA"]}).write_parquet(tmp_path / "universe_pit.parquet")

    days, close, opening, _, market, market_open, _, members, *_ = screener.price_inputs()
    assert days[0] == "2022-03-28"
    assert np.flatnonzero(members[:, 0])[0] == np.searchsorted(days, "2022-06-01")
    daily_returns = screener.returns(close)
    assert np.isnan(daily_returns[0, 0])
    np.testing.assert_allclose(daily_returns[1:], 0.01)
    sigma = screener.trailing(daily_returns, 60, np.std)
    first = np.searchsorted(days, "2022-06-01")
    assert sigma[first, 0] < 1e-12
    targets = forward_target(close, opening, market, market_open, np.zeros_like(close),
                             np.ones_like(close), days, 1)
    assert np.isnan(targets[:first]).all()
    assert np.isfinite(targets[first, 0])
    assert screener.price_inputs(warmup_start="2022-04-01")[0][0] == "2022-04-01"
    with pytest.raises(ValueError, match="warmup_start"):
        screener.price_inputs(warmup_start="2022-03-27")


@pytest.mark.parametrize(("ic", "icir", "q", "days", "passes"), [
    (0.025, 0.15, [0, 2, 1, 3, 4], 20, True),
    (0.025, 0.15, [0, 3, 2, 1, 4], 20, False),
    (0.025, 0.15, [0, 2, 3, 1, 4], 20, True),
    (0.0249, 0.15, [0, 2, 1, 3, 4], 20, False),
    (0.025, 0.149, [0, 2, 1, 3, 4], 20, False),
    (-0.025, -0.15, [0, 2, 1, 3, 4], 20, False),
    (0.025, 0.15, [1, 0, 2, 3, 1], 20, False),
    (0.025, 0.15, [0, 4, 3, 2, 1], 20, False),
    (0.025, 0.15, [0, 2, 1, 3, 4], 19, False),
])
def test_prospective_stage1_gate(ic, icir, q, days, passes):
    from trading_model.stage1 import stage1_gate

    annual = {year: {"quintile_days": days, "q1_q5": q} for year in ("2022", "2023", "2024")}
    assert stage1_gate({"rank_ic": ic, "icir": icir, "annual": annual})["numeric_pass"] == passes
