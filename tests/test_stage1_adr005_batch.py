import hashlib
import importlib
import json

import numpy as np
import pytest

from experiments import stage1_adr005_batch as batch
from experiments.stage1_adr005_batch import block_bootstrap_ci, signals
from scripts import sync_registry


def test_signals_are_causal_to_t():
    n = 90
    close = np.arange(n * 2, dtype=float).reshape(n, 2) + 100
    market = np.tile(np.arange(n, dtype=float).reshape(n, 1) + 100, (1, 2))
    value = np.ones((n, 2)) * 1000
    first = signals(close, market, value)
    close[-1] += 999
    value[-1] *= 17
    second = signals(close, market, value)
    for key in first:
        assert np.array_equal(np.nan_to_num(first[key][:-1]), np.nan_to_num(second[key][:-1]))


def test_signal_boundaries_and_bootstrap():
    close = np.ones((70, 1)) * 100
    market = np.ones((70, 1)) * 100
    value = np.zeros((70, 1))
    output = signals(close, market, value)
    assert np.isnan(output["H-025"]).all()
    assert np.isnan(output["H-026"]).all()
    ci = block_bootstrap_ci(np.array([1.0, 2.0, 3.0]), 2, 100, 23)
    assert ci[0] <= 2 <= ci[1]


def test_bootstrap_seed_is_fixed():
    values = np.arange(20, dtype=float)
    assert block_bootstrap_ci(values, 5, 100, 23) == block_bootstrap_ci(values, 5, 100, 23)


def panel():
    rng = np.random.default_rng(42)
    dates = np.array(
        [
            f"{y}-{m:02}-{d:02}"
            for y in range(2022, 2026)
            for m in range(6, 10)
            for d in range(1, 26)
        ]
    )
    close = np.exp(rng.normal(0, 0.01, (len(dates), 15)).cumsum(0))
    market = np.exp(rng.normal(0, 0.01, (len(dates), 1)).cumsum(0))
    return (
        dates,
        close,
        close.copy(),
        close * 100,
        market,
        market,
        None,
        np.ones_like(close, bool),
        [],
        {},
        "partial_adjustment",
    )


def test_manual_and_cutoff():
    _, c, _, v, m, *_ = panel()
    v[-5:, 0] = 0
    v[-6, 1] = np.nan
    v[-5:, 1] = 0
    a = signals(c, m, v)
    r = np.diff(c[:, 0]) / c[:-1, 0]
    x = np.diff(m[:, 0]) / m[:-1, 0]
    b = np.polyfit(x[-60:], r[-60:], 1)[0]
    prior = np.polyfit(x[-61:-1], r[-61:-1], 1)[0]
    assert a["H-023"][-1, 0] == pytest.approx(-np.std(r[-60:] - b * x[-60:]))
    assert a["H-024"][-1, 0] == pytest.approx(
        1 - c[-1, 0] / c[-6, 0] + prior * (m[-1, 0] / m[-6, 0] - 1)
    )
    assert a["H-025"][-1, 0] == pytest.approx(np.mean(abs(r[-20:-5]) / v[-20:-5, 0]))
    assert np.isnan(a["H-025"][-1, 1])
    assert a["H-026"][-1, 0] == pytest.approx((c[-1, 0] / c[-61, 0] - 1) / np.std(r[-60:]))
    print("close, market, turnover before", c[-1, 0], m[-1, 0], v[-1, 0])
    m[-1] *= 1.2
    c[-1] *= 1.2
    v[-1] = 1
    print("close, market, turnover after", c[-1, 0], m[-1, 0], v[-1, 0])
    for key, s in signals(c, m, v).items():
        print(key, a[key][-1, 0], s[-1, 0])
        assert s[:-1].tobytes() == a[key][:-1].tobytes()
        assert s[-1, 0] != a[key][-1, 0]


def test_batch_registry(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    importlib.reload(batch)
    assert not list(tmp_path.iterdir())
    monkeypatch.setattr(batch, "ROOT", tmp_path)
    path = tmp_path / "data/processed/stocks_daily_adjusted.parquet"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"fake")
    calls = []
    monkeypatch.setattr(batch.subprocess, "run", lambda *args, **kw: calls.append((args, kw)))
    monkeypatch.setattr(batch, "price_inputs", lambda **kw: panel())
    rid = "adr005-20261220-synthetic"
    with pytest.raises(ValueError, match="run_id"):
        batch.run_batch("adr005-20260230-../x")
    with pytest.raises(ValueError, match="SHA"):
        batch.run_batch(rid)
    assert not (tmp_path / "artifacts").exists()
    monkeypatch.setattr(batch, "EXPECTED_SHA", hashlib.sha256(b"fake").hexdigest())
    report = batch.run_batch(rid)
    assert calls[-1][1]["check"]
    assert sync_registry.snapshot(tmp_path)[1:] == (1, 4)
    assert set(report["results"]) == {"H-023", "H-024", "H-025", "H-026"}
    for k, item in report["results"].items():
        assert item["status"] == "failed_adr005"
        assert item["price_basis"] == "partial_adjustment"
        assert item["gates"]["policy"] == "ADR-005"
        assert item["metrics"]["days"] > 200
        assert report["correlation_matrix"][k][k] == pytest.approx(1)
    with pytest.raises(FileExistsError):
        batch.run_batch(rid)
    exp = tmp_path / "experiments"
    exp.mkdir()
    (tmp_path / "STATE.md").write_text("")
    (exp / "trial-evidence.json").write_text(
        json.dumps(
            [
                dict(
                    run_id=rid,
                    results={
                        k: dict(status=v["status"], evaluated=v["evaluated"])
                        for k, v in report["results"].items()
                    },
                )
            ]
        )
    )
    sync_registry.sync(tmp_path)
    assert "updated: 2026-12-20" in (exp / "LEADERBOARD.md").read_text(encoding="utf8")


def test_gate_sensitivity():
    dates, c, _, _, _, _, _, mask, *_ = panel()
    score = np.tile(np.arange(15.0), (len(c), 1))
    target = score.copy()
    target[::10] *= -1
    out = batch.evaluate_batch(
        {k: score for k in batch.HYPOTHESES},
        {5: target, 10: -target, 20: target},
        dates,
        mask,
        score,
        "partial_adjustment",
    )
    for key in ("H-023", "H-024"):
        item = out["results"][key]
        print(key, item["metrics"]["rank_ic"], item["rank_ic_ci_95"], item["status"])
    assert out["results"]["H-024"]["status"] == "adr005_numeric_pass"
    assert out["results"]["H-023"]["status"] == "failed_adr005"
    assert out["correlation_matrix"]["H-023"]["H-024"] == pytest.approx(-1)
    assert out["results"]["H-024"]["metrics"]["annual"]["2023"]["rho"] == pytest.approx(1)


def test_short_panel():
    _, c, _, v, m, *_ = panel()
    assert np.isfinite(signals(c[:21], m[:21], v[:21])["H-025"][-1]).all()
    assert block_bootstrap_ci([], 1) == [None, None]
    assert block_bootstrap_ci([1.2], 5) == pytest.approx([1.2, 1.2])
