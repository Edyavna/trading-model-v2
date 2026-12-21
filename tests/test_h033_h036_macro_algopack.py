import json
from datetime import date, timedelta
from math import log

import numpy as np
import polars as pl
import pytest

from experiments import h033_h036_macro_algopack as ma
from scripts.sync_registry import snapshot
from trading_model.experiment import manifest_hash


def fixture(n=45, start=date(2022, 6, 1)):
    days = [str(start + timedelta(days=i)) for i in range(n)]
    codes = [f"S{k}" for k in range(20)]
    data = dict(
        indices_daily=pl.DataFrame(
            [
                dict(tradedate=d, secid=c, close=b + i)
                for i, d in enumerate(days)
                for c, b in zip(["IMOEX", "RGBI", "MCFTR"], [50, 100, 200], strict=True)
            ]
        ),
        risk_free_daily=pl.DataFrame(dict(tradedate=days, secid=["RUSFAR"] * n, close=[3.65] * n)),
        universe_pit=pl.DataFrame(
            dict(effective_date=[days[0]] * 20, liquidity_rank=list(range(1, 21)), secid=codes)
        ),
    )
    rows = [
        dict(
            tradedate=d,
            secid=c,
            close=100 + i * (k + 1),
            main_max_systime=d + " 18:50:00",
            main_avg_b=2 + i + k,
            main_avg_s=2,
            main_imbalance=i**2 + k,
            main_imbalance_val_mean=i + k,
        )
        for i, d in enumerate(days)
        for k, c in enumerate(codes)
    ]
    for name in ma.TABLES:
        if name not in data:
            data[name] = pl.DataFrame(rows)
    return data, days


def test_formulas():
    data, d = fixture()
    p = ma.build(data)
    for rows in p.values():
        assert rows[0].day == d[20] and rows[-1].day == d[-12]
    a, b, c, e = [p[key][0] for key in ma.KEYS]
    assert a.signal == pytest.approx(0.2)
    assert a.control == b.control == pytest.approx(0.1)
    assert a.target == b.target == pytest.approx(231 / 221 - (1.0001) ** 10)
    x = np.arange(1, 21) ** 2
    assert b.signal == pytest.approx((400 - x.mean()) / x.std(ddof=1))
    assert c.signal == pytest.approx(np.mean([log((2 + i) / 2) for i in range(1, 21)]))
    assert e.signal == 10.5
    assert c.target == e.target == pytest.approx(131 / 121 - 1)
    assert c.control == e.control == pytest.approx(0.2)
    assert len(p["H-033"]) == 14 and len(ma.build(fixture(44)[0])["H-033"]) == 13


def test_causality():
    data, d = fixture()
    before = ma.build(data)
    pit = data["universe_pit"]
    data["universe_pit"] = pl.concat([pit, pit.head(1).with_columns(effective_date=pl.lit(d[21]))])
    for name, col in [
        ("indices_daily", "close"),
        ("stocks_daily_adjusted", "close"),
        (ma.TRADE, "main_imbalance"),
        (ma.TRADE, "main_avg_b"),
        (ma.BOOK, "main_imbalance_val_mean"),
    ]:
        data[name] = data[name].with_columns(
            pl.when(pl.col("tradedate") > d[20])
            .then(pl.col(col) + 9999)
            .otherwise(pl.col(col))
            .alias(col)
        )
    after = ma.build(data)
    for k in ma.KEYS:

        def signals(rows):
            return [(r.pair, r.signal, r.control) for r in rows if r.day == d[20]]

        assert signals(before[k]) == signals(after[k])


@pytest.mark.parametrize("removed", [2, 3, 10, 11])
def test_gap(removed):
    data, d = fixture()
    for name in (ma.TRADE, ma.BOOK):
        data[name] = data[name].filter(
            (pl.col("tradedate") != d[5])
            | ~pl.col("secid").is_in([f"S{i}" for i in range(removed)])
        )
    p = ma.build(data)
    assert (p["H-034"][0].day == d[20]) == (removed <= 2)
    for k in ma.KEYS[2:]:
        assert sum(x.day == d[20] for x in p[k]) == (20 - removed if removed <= 10 else 0)


def test_timing_and_sign():
    data, d = fixture()
    for name in (ma.TRADE, ma.BOOK):
        data[name] = data[name].with_columns(
            main_max_systime=pl.when((pl.col("tradedate") == d[20]) & (pl.col("secid") == "S0"))
            .then(None)
            .otherwise(pl.col("main_max_systime"))
        )
    p = ma.build(data)
    for k in ma.KEYS[1:]:
        a = ma.summarize(k, p[k])
        assert a["same_day_systime"]["dates"] == 13
        if k == "H-034":
            assert a["same_day_systime_window"]["dates"] == 0
        b = ma.summarize(k, [r._replace(signal=-r.signal) for r in p[k]])
        print(k, "synthetic +1/-1", a["rank_ic"], b["rank_ic"], a["spread"], b["spread"])
        for key in ("rank_ic", "spread"):
            assert abs(a[key]) > 0 and b[key] == pytest.approx(-a[key])
        assert a == ma.summarize(k, p[k])


def test_gates():
    years = [1, 1, 1, 0]
    assert ma.decision(0.05, 0.01, 0.04, years) == "diagnostic_pass"
    for args in [
        (0.049, 0.01, 0, years),
        (0.05, 0, 0, years),
        (0.05, 0.01, 0.05, years),
        (0.05, 0.01, 0, [1, 1, 0, 0]),
    ]:
        assert ma.decision(*args) == "diagnostic_fail"


def test_cli(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "data/processed"
    source.mkdir(parents=True)
    files = []
    for name, frame in fixture()[0].items():
        path = source / (name + ".parquet")
        frame.write_parquet(path)
        files.append(
            dict(
                path=path.relative_to(tmp_path).as_posix(),
                sha256=manifest_hash(path),
                commands=["fixture"],
            )
        )
    (source.parent / "manifest.json").write_text(
        json.dumps(dict(version=1, start="2022-01-01", end="2025-12-30", files=files))
    )
    run = "ma-20261221-test"
    with pytest.raises(ValueError, match="SHA"):
        ma.main([run])
    for name in ma.PINS:
        monkeypatch.setitem(ma.PINS, name, manifest_hash(source / (name + ".parquet")))
    ma.main([run])
    payload = (tmp_path / "artifacts/runs" / run / "report.json").read_text()
    assert capsys.readouterr().out.strip() == payload
    assert list(json.loads(payload)["results"]) == list(ma.KEYS)
    assert snapshot(tmp_path)[1:] == (1, 4)
    with pytest.raises(FileExistsError):
        ma.main([run])


def test_tied_quantiles():
    rows = [ma.Observation("2022-06-01", str(i), int(i == 9), i, -i) for i in range(10)]
    stats = ma.cross(rows, True)
    assert stats["dates"] == 1 and stats["spread"] is None
    assert stats["control_rank_ic"] == pytest.approx(-1)
    assert stats["rank_ic"] > 0 and stats["spread_ci"] == [None, None]


def test_inputs():
    assert np.isnan(ma.factor({"main_avg_b": 0, "main_avg_s": 1}, True))
    assert np.isnan(ma.factor({"main_avg_b": 1, "main_avg_s": 0}, True))
    assert ma.market(
        {
            ("d", str(i)): dict(main_imbalance=i, tradedate="d", main_max_systime="d")
            for i in range(20)
        },
        {i + 1: str(i) for i in range(20)},
        "d",
    ) == (4.5, True)
    assert ma.zscore([(1, True)] * 20) is None
    with pytest.raises(ValueError):
        ma.main(["ma-20260230-tag"])


def test_raw_wiring():
    data, _ = fixture()
    baseline = ma.build(data)
    data["indices_daily"] = data["indices_daily"].with_columns(
        close=pl.when(pl.col("secid") == "RGBI")
        .then(1 / pl.col("close"))
        .otherwise(pl.col("close"))
    )
    data[ma.TRADE] = data[ma.TRADE].with_columns(
        main_avg_b=pl.col("main_avg_s"),
        main_avg_s=pl.col("main_avg_b"),
        main_imbalance=-pl.col("main_imbalance"),
    )
    data[ma.BOOK] = data[ma.BOOK].with_columns(
        main_imbalance_val_mean=-pl.col("main_imbalance_val_mean")
    )
    altered = ma.build(data)
    for k in ma.KEYS:
        a, b = [ma.summarize(k, p[k]) for p in (baseline, altered)]
        print(
            k,
            "raw RGBI 100->0.01, flow 1->-1, b/s 3/2->2/3, book 1->-1",
            baseline[k][0].signal,
            altered[k][0].signal,
            a["rank_ic"],
            b["rank_ic"],
            a["spread"],
            b["spread"],
        )
        for key in ("rank_ic", "spread"):
            assert abs(a[key]) > 0 and b[key] == pytest.approx(-a[key])


def test_calendar_bounds():
    data, days = fixture(55, date(2025, 11, 20))
    cut = days.index("2025-12-30")
    clipped = ma.build(fixture(cut + 1, date(2025, 11, 20))[0])
    assert ma.build(data) == clipped
    for rows in clipped.values():
        assert rows[-1].day == days[cut - 11]
    early, _ = fixture(110, date(2022, 3, 1))
    assert min(ma.series(early["indices_daily"], "IMOEX")) == "2022-03-28"
    assert all(rows[0].day == "2022-06-01" for rows in ma.build(early).values())


@pytest.mark.parametrize("count", [0, 1, 9, 10])
def test_spread_dates(count):
    rows = [
        ma.Observation(f"2022-06-{j + 1:02d}", str(i), i if j < count else int(i == 9), i, -i)
        for j in range(10)
        for i in range(10)
    ]
    result = ma.cross(rows, True)
    assert result["dates"] == 10 and result["spread_dates"] == count
    assert result["spread"] == (8 if count else None)
    assert result["spread_ci"] == ([8, 8] if count else [None, None])
