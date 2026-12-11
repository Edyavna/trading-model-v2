import numpy as np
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
    assert result[0, 0] == pytest.approx(0.10)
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
