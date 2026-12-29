"""Synthetic Stage 1 checks. No external data or network."""

import json
from datetime import date, timedelta
from math import exp, sqrt

import numpy as np
import polars as pl
import pytest

from experiments import h045_h047_vol_gold as vg
from scripts.sync_registry import snapshot
from trading_model.experiment import manifest_hash


def fixture(n=142, start=date(2023, 1, 1)):
    days = [str(start + timedelta(days=i)) for i in range(n)]

    def frame(code, price):
        return pl.DataFrame(
            dict(secid=[code] * n, tradedate=days, close=[float(price(i)) for i in range(n)])
        )

    return {
        "indices_daily": pl.concat(
            [
                frame("IMOEX", lambda i: 100 * exp(0.01 * (i % 2))),
                frame("MCFTR", lambda i: 200 + i),
            ]
        ),
        "rvi_daily": frame("RVI", lambda i: 10 if i % 2 == 0 else 30),
        "gldrub_daily": frame("GLDRUB_TOM", lambda i: 100 + i),
        "risk_free_daily": frame("RUSFAR", lambda i: 3.65 if i <= 60 else 7.30),
    }, days


def replace(data, name, code, day, value):
    data[name] = data[name].with_columns(
        close=pl.when((pl.col("secid") == code) & (pl.col("tradedate") == day))
        .then(pl.lit(value))
        .otherwise(pl.col("close"))
    )


def test_formulas_and_causality():
    data, d = fixture()
    panel = vg.build(data)
    a, b, g = [panel[k][0] for k in vg.KEYS]
    assert all([r.day for r in rows] == d[60:-21] for rows in panel.values())
    rv = 100 * sqrt(252) * 0.01 * sqrt(20 / 19)
    past, future = 1.0001**60 - 1, 1.0002**20 - 1
    market = 281 / 261 - 1 - future
    assert (a.signal, a.control, a.target) == pytest.approx((-10, -rv, market))
    assert (b.signal, b.control, b.target) == pytest.approx((10 - rv, 1 - 260 / 240, market))
    assert (g.signal, g.control, g.target) == pytest.approx(
        (0.6 - past, 0.3 - past, 181 / 161 - 1 - future)
    )
    for name in data:
        data[name] = data[name].with_columns(
            close=pl.when(pl.col("tradedate") > d[60]).then(999.0).otherwise(pl.col("close"))
        )
    for k, rows in vg.build(data).items():
        old = panel[k][0]
        assert (rows[0].signal, rows[0].control) == (old.signal, old.control)
        assert rows[0].target != old.target
        print(k, "synthetic targets", old.target, rows[0].target)


@pytest.mark.parametrize("price", [None, 0.0, -1.0, float("inf"), float("nan")])
def test_bad_prices(price):
    data, d = fixture(82)
    replace(data, "indices_daily", "IMOEX", d[40], price)
    panel = vg.build(data)
    assert not panel["H-045"] and not panel["H-046"] and panel["H-047"]
    replace(data, "gldrub_daily", "GLDRUB_TOM", d[0], price)
    assert not vg.build(data)["H-047"]


def test_missing_windows_and_common_dates():
    data, d = fixture()
    data["rvi_daily"] = data["rvi_daily"].filter(pl.col("tradedate") != d[1])
    panel = vg.build(data)
    assert panel["H-045"][0].calm is None and panel["H-045"][1].calm is False
    assert len(panel["H-046"]) == 61
    replace(data, "indices_daily", "MCFTR", d[81], None)
    a, b, g = [vg.build(data)[k] for k in vg.KEYS]
    assert a[0].day == b[0].day == d[61]
    assert g[0].day == d[60]
    assert vg.summarize("H-047", g)["corr_with_mcftr"]["n_dates"] == len(g) - 2
    data["gldrub_daily"] = data["gldrub_daily"].filter(pl.col("tradedate") != d[61])
    assert [r.day for r in vg.build(data)["H-047"]] == [day for day in d[62:-21] if day != d[81]]


def test_diagnostics_and_bootstrap():
    data, _ = fixture()
    panel = vg.build(data)
    a, b, g = [vg.summarize(k, panel[k]) for k in vg.KEYS]
    assert a == vg.summarize("H-045", panel["H-045"])
    assert a["regime_calm"]["calm"]["dates"] == 31
    assert a["regime_calm"]["high"]["dates"] == 30
    assert b["regime_positive_vrp"]["positive"]["dates"] == 30
    assert b["regime_positive_vrp"]["nonpositive"]["dates"] == 31
    assert g["regime_positive"]["positive"]["dates"] == 61
    assert g["regime_positive"]["nonpositive"]["mean_ci"] == [None, None]
    y = np.array([r.target for r in panel["H-047"]])
    expected = vg.intervals(np.array([(v, 1, 0, 1, 0, 1) for v in y]), 20, seed=45)[0]
    un = g["unconditional_gold"]
    assert un["mean_ci"] == expected and expected[0] < expected[1]
    assert un["mean"] == pytest.approx(y.mean()) and un["median"] == pytest.approx(np.median(y))
    assert un["positive_share"] == 1 and un["dates"] == 61
    assert un["annual_mean"] == {
        "2022": None,
        "2023": pytest.approx(y.mean()),
        "2024": None,
        "2025": None,
    }
    corr = g["corr_with_mcftr"]
    m = [r.target for r in panel["H-045"]]
    assert corr["n_dates"] == 61 and corr["spearman"] == pytest.approx(1)
    assert corr["pearson"] == pytest.approx(np.corrcoef(y, m)[0, 1])
    assert g["rank_ic_ci"] == vg.metrics(panel["H-047"], 20, bootstrap=True, seed=45)["rank_ic_ci"]


def test_calendar_and_ties():
    data, _ = fixture(150, date(2022, 3, 1))
    data["rvi_daily"] = data["rvi_daily"].with_columns(close=pl.lit(12.0))
    first = vg.build(data)["H-045"][0]
    assert first.day == "2022-06-01" and first.calm
    data, _ = fixture(142, date(2025, 9, 1))
    assert vg.build(data)["H-047"][-1].day == "2025-12-09"


@pytest.mark.parametrize(
    "run", ["ca-20261230-x", "vg-20260229-dev", "vg-20261230-", "vg-20261230-../x"]
)
def test_invalid_run_id(run, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError):
        vg.main([run])
    assert not (tmp_path / "artifacts").exists()


def test_cli_pins_and_no_overwrite(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    data, _ = fixture()
    extra = [str(date(2023, 1, 1) + timedelta(days=i)) for i in range(142, 958)]
    data["indices_daily"] = pl.concat(
        [
            data["indices_daily"],
            pl.DataFrame(
                dict(secid=["IMOEX"] * len(extra), tradedate=extra, close=[100.0] * len(extra))
            ),
        ]
    )
    source = tmp_path / "data/processed"
    source.mkdir(parents=True)
    files = []
    for name, frame in data.items():
        p = source / f"{name}.parquet"
        frame.write_parquet(p)
        files.append(
            dict(
                path=p.relative_to(tmp_path).as_posix(),
                sha256=manifest_hash(p),
                commands=["fixture"],
            )
        )
    (source.parent / "manifest.json").write_text(
        json.dumps(dict(version=1, start="2021-01-01", end="2025-12-31", files=files))
    )
    run = "vg-20261230-synthetic"
    folder = tmp_path / "artifacts/runs" / run
    assert set(vg.PINS) == set(data)
    with pytest.raises(ValueError, match="SHA"):
        vg.main([run])
    assert not folder.exists()
    for name in data:
        monkeypatch.setitem(vg.PINS, name, manifest_hash(source / f"{name}.parquet"))
    vg.main([run])
    payload = (folder / "report.json").read_text()
    assert capsys.readouterr().out.strip() == payload
    results = json.loads(payload)["results"]
    assert list(results) == list(vg.KEYS)
    assert all(
        v["evaluated"]
        and v["horizon"] == 20
        and v["status"] == "diagnostic_fail"
        and "no_trading_permission" in v["limitations"]
        for v in results.values()
    )
    assert snapshot(tmp_path)[1:] == (1, 3)
    with pytest.raises(FileExistsError):
        vg.main([run])
    assert (folder / "report.json").read_text() == payload
