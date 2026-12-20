import json
from datetime import date, timedelta

import numpy as np
import polars as pl
import pytest

from experiments import h032_ord_pref_pairs as screen
from experiments.h028_h030_futoi_commodities import metrics
from scripts.sync_registry import snapshot


def test_formula_and_time():
    a = np.ones(45)
    b = np.ones(45)
    a[[0, 20, 21, 31]] = [0.5, 2, 4, 5]
    b[31] = 1.2
    x, s, c, y = screen.features(a, b)
    assert x[20] == pytest.approx(np.log(2))
    assert s[20] == pytest.approx(-19 / np.sqrt(20))
    assert c[20] == pytest.approx(np.log(4))
    assert y[20] == pytest.approx(0.05)
    assert np.isnan(s[:19]).all()
    assert s[19] == pytest.approx(-1 / np.sqrt(20))
    assert np.isnan(c[:20]).all()
    assert np.isnan(y[-11:]).all()
    a[21:] *= np.arange(2, 26)
    _, changed, control, target = screen.features(a, b)
    np.testing.assert_equal(changed[:21], s[:21])
    np.testing.assert_equal(control[:21], c[:21])
    assert target[20] != y[20]
    a[20] = 3
    assert screen.features(a, b)[3][20] == target[20]
    a[0] = np.nan
    assert np.isnan(screen.features(a, b)[2][20])
    assert np.isfinite(screen.features(a, b)[1][20])
    for bad in (0, -1, np.inf, np.nan):
        a[10] = bad
        assert all(np.isnan(v[20]) for v in screen.features(a, b)[1:3])
        b[31] = bad
        assert np.isnan(screen.features(a, b)[3][20])


def test_active_and_decision():
    rows = [
        screen.Observation(str(i), "a", s, y, 0)
        for i, (s, y) in enumerate([(1, 0.02), (-1, -0.04), (0.99, 1)])
    ]
    result = screen.active(rows)
    assert result["observations"] == 2
    assert result["spread"] == pytest.approx(0.03)
    assert result["spread_ci"] == [None, None]
    assert screen.active([])["spread"] is None
    years = [0.1, 0.1, 0.1, 0]
    assert screen.decision(0.05, 0.001, 0.049, years) == "diagnostic_pass"
    for args in [
        (0.049, 0.001, 0, years),
        (0.05, 0, 0, years),
        (0.05, 0.001, 0.05, years),
        (0.05, 0.001, 0, years[:2] + [0, None]),
    ]:
        assert screen.decision(*args) == "diagnostic_fail"


def test_seed_and_isolation():
    rows = [
        screen.Observation(f"{year}-06-{i:02}", pair, i - 11, i % 7, i % 5)
        for year in range(2022, 2026)
        for i in range(1, 23)
        for pair in screen.MAIN
    ]
    extra = [r._replace(pair="SNGS/SNGSP", target=-1e6 * r.signal) for r in rows[::3]]
    base = screen.summarize(rows)
    mixed = screen.summarize(rows + extra)
    assert mixed.pop("sngs_diagnostic")["rank_ic"] == pytest.approx(-1)
    assert base.pop("sngs_diagnostic")["observations"] == 0
    assert mixed == base
    assert set(base["pairs"]) == {"SBER/SBERP", "TATN/TATNP", "MTLR/MTLRP"}
    assert base["rank_ic_ci"] == metrics(rows, 10, bootstrap=True, seed=32)["rank_ic_ci"]
    assert base["rank_ic_ci"] != metrics(rows, 10, bootstrap=True)["rank_ic_ci"]
    ix = (np.random.default_rng(32).integers(88, size=(10000, 9, 1)) + np.arange(10)).reshape(
        10000, -1
    )[:, :88] % 88
    s = np.array([r.signal for r in rows[::3]])[ix]
    y = np.array([r.target for r in rows[::3]])[ix]
    means = (np.sign(s) * y).sum(1) / (s != 0).sum(1)
    np.testing.assert_allclose(base["active"]["spread_ci"], np.quantile(means, [0.025, 0.975]))


def test_cli_sensitivity(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    folder = tmp_path / "data" / "processed"
    folder.mkdir(parents=True)
    days = [(date(2022, 6, 1) + timedelta(days=i)).isoformat() for i in range(400)]
    index = folder / "indices_daily.parquet"
    prices = folder / "stocks_daily_adjusted.parquet"
    calendar = pl.DataFrame(dict(tradedate=days, secid="IMOEX", close=1.0))
    for bad in ["h032-20260229-x", "h032-20261220-../x", "fc-20261220-test"]:
        with pytest.raises(ValueError):
            screen.main([bad])

    def run(tag, direction, cal):
        cal.reverse().write_parquet(index)
        a = np.ones(400)
        for i in range(20, 400, 33):
            sign = (-1) ** (i // 33)
            a[i] = 1 + sign * 0.1
            a[i + 11] = 1 - direction * sign * 0.02
            a[i + 2 : i + 11] = np.nan
            a[i + 12] = np.nan
        pl.concat(
            [
                pl.DataFrame(dict(tradedate=days, secid=code, close=v))
                for code, v in [("SBER", a), ("SBERP", np.ones(400))]
            ]
        ).reverse().write_parquet(prices)
        files = [
            dict(
                path="data/processed/" + p.name,
                sha256=screen.manifest_hash(p),
                commands=["fixture"],
            )
            for p in (prices, index)
        ]
        (folder.parent / "manifest.json").write_text(
            json.dumps(dict(version=1, start=days[0], end=days[-1], files=files))
        )
        rid = "h032-20261220-" + tag
        monkeypatch.setattr(screen, "EXPECTED_SHA", "0" * 64)
        with pytest.raises(ValueError, match="SHA"):
            screen.main([rid])
        monkeypatch.setattr(screen, "EXPECTED_SHA", files[0]["sha256"])
        screen.main([rid])
        report = json.loads(capsys.readouterr().out)
        assert report == json.loads(
            (tmp_path / "artifacts" / "runs" / rid / "report.json").read_text()
        )
        with pytest.raises(FileExistsError):
            screen.main([rid])
        capsys.readouterr()
        result = report["results"]["H-032"]
        with capsys.disabled():
            print(
                tag,
                direction,
                result["observations"],
                result["rank_ic"],
                result["active"]["spread"],
            )
        return result

    positive = run("up", 1, calendar)
    negative = run("down", -1, calendar)
    short = run("short", 1, calendar.head(200))
    assert short["observations"] < positive["observations"]
    assert positive["rank_ic"] == pytest.approx(1)
    assert negative["rank_ic"] == pytest.approx(-1)
    assert positive["active"]["spread"] == pytest.approx(0.02)
    assert negative["active"]["spread"] == pytest.approx(-0.02)
    rows, reports, trials = snapshot(tmp_path)
    assert reports == trials == 3
    assert {r["hypothesis"] for r in rows} == {"H-032"}
