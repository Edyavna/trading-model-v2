import json
from datetime import date, timedelta
from math import log

import numpy as np
import polars as pl
import pytest

from experiments import h037_h040_short_horizon_futoi as sh
from scripts.sync_registry import snapshot
from trading_model.experiment import manifest_hash


def fixture(n=45, start=date(2025, 1, 1), sign=1):
    days = [str(start + timedelta(days=i)) for i in range(n)]
    codes = [f"S{k}" for k in range(21)]
    pit = pl.DataFrame(
        dict(secid=codes, effective_date=[days[0]] * 21, liquidity_rank=list(range(1, 22)))
    )
    stocks = []
    trade = []
    book = []
    indices = []
    fut = []
    for i, d in enumerate(days):
        for j, s in enumerate(codes, 1):
            stocks.append(dict(secid=s, tradedate=d, close=100 + j * i))
            key = dict(secid=s, tradedate=d, main_max_systime=d + " 18:00:00")
            a, b = (j + i + 2, 2) if sign == 1 else (2, j + i + 2)
            trade.append(
                dict(**key, main_avg_b=a, main_avg_s=b, main_imbalance=-sign * (i + j) / 100)
            )
            book.append(dict(**key, main_imbalance_val_mean=sign * (i + j) / 100))
        for s, b in {"IMOEX": 50, "MOEXOG": 100, "MOEXMM": 200, "MOEXFN": 400}.items():
            indices.append(dict(secid=s, tradedate=d, close=b + i))
        for g in ("YUR", "FIZ"):
            fut.append(
                dict(
                    ticker="Si",
                    trade_session_date=d,
                    tradedate=d,
                    tradetime="18:00:00",
                    systime=d + " 18:01:00",
                    clgroup=g,
                    pos=sign * i * i * (1 if g == "YUR" else -1),
                    pos_long=5000 + i,
                )
            )
    return dict(
        stocks_daily_adjusted=pl.DataFrame(stocks),
        indices_daily=pl.DataFrame(indices),
        universe_pit=pit,
        futoi_daily=pl.DataFrame(fut),
        algopack_tradestats_daily=pl.DataFrame(trade),
        algopack_obstats_daily=pl.DataFrame(book),
    ), days


def test_formulas():
    data, d = fixture()
    panel = sh.build(data)
    a, b, c, f = [panel[k][0] for k in sh.KEYS]
    assert a.day == b.day == c.day == d[3] and f.day == d[20]
    assert a.signal == pytest.approx(np.mean([log(x / 2) for x in [4, 5, 6]]))
    assert b.signal == c.signal == pytest.approx(0.04)
    assert a.control == -b.control == c.control == pytest.approx(0.03)
    assert a.target == b.target == c.target == pytest.approx(106 / 104 - 1)
    assert {x.pair for x in panel["H-037"]} == {f"S{i}" for i in range(20)}
    i = np.arange(1, 21)
    z = i**2 / (10000 + 2 * i)
    assert f.signal == pytest.approx((z[-1] - z.mean()) / z.std(ddof=1))
    assert f.target == pytest.approx(0.5 * (10 / 121 + 10 / 221) - 10 / 421)
    assert f.control == pytest.approx(0.5 * (20 / 100 + 20 / 200) - 20 / 400)


def test_causality():
    data, d = fixture()
    before = sh.build(data)
    for t, col in [
        ("stocks_daily_adjusted", "close"),
        ("indices_daily", "close"),
        (sh.TRADE, "main_avg_b"),
        (sh.TRADE, "main_imbalance"),
        (sh.BOOK, "main_imbalance_val_mean"),
        ("futoi_daily", "pos"),
    ]:
        data[t] = data[t].with_columns(
            pl.when(pl.col("tradedate") > d[20])
            .then(pl.col(col) + 100)
            .otherwise(pl.col(col))
            .alias(col)
        )
    pit = data["universe_pit"]
    data["universe_pit"] = pl.concat([pit, pit.head(1).with_columns(effective_date=pl.lit(d[21]))])
    after = sh.build(data)

    def signals(rows):
        return [(x.pair, x.signal, x.control) for x in rows if x.day == d[20]]

    for k in sh.KEYS:
        assert signals(before[k]) and signals(before[k]) == signals(after[k])


def test_gaps():
    data, d = fixture()
    for t in (sh.TRADE, sh.BOOK, "futoi_daily"):
        data[t] = data[t].filter(pl.col("tradedate") != d[12])
    p = sh.build(data)
    for k in sh.KEYS:
        missing = {x.day for x in sh.build(fixture()[0])[k]} - {x.day for x in p[k]}
        assert missing == set({"H-037": d[12:15], "H-040": d[20:32]}.get(k, [d[12]]))


@pytest.mark.parametrize("size", [9, 10])
def test_breadth(size):
    data, _ = fixture()
    data["universe_pit"] = data["universe_pit"].head(size)
    p = sh.build(data)
    for k in sh.KEYS[:3]:
        assert len(p[k]) == (390 if size == 10 else 0)


def test_invalid_and_flat():
    data, _ = fixture()
    data[sh.TRADE] = data[sh.TRADE].with_columns(main_avg_s=pl.lit(0), main_imbalance=pl.lit(0.5))
    data[sh.BOOK] = data[sh.BOOK].with_columns(main_imbalance_val_mean=pl.lit(float("inf")))
    data["futoi_daily"] = data["futoi_daily"].with_columns(pos=pl.lit(0))
    assert not any(sh.build(data).values())


def test_raw_wiring():
    a, b = [sh.build(fixture(sign=s)[0]) for s in (1, -1)]
    for k in sh.KEYS:
        x, y = sh.summarize(k, a[k]), sh.summarize(k, b[k])
        print(
            k,
            "raw sign +1/-1",
            a[k][0].signal,
            b[k][0].signal,
            x["rank_ic"],
            y["rank_ic"],
            x["spread"],
            y["spread"],
        )
        assert b[k][0].signal == pytest.approx(-a[k][0].signal)
        for key in ("rank_ic", "spread"):
            assert abs(x[key]) > 0 and y[key] == pytest.approx(-x[key])
        assert x == sh.summarize(k, a[k])
        assert x["horizon"] == (10 if k == "H-040" else 2)


def test_calendar():
    data, d = fixture(60, date(2025, 11, 20))
    end = d.index("2025-12-30")
    panel = sh.build(data)
    assert panel == sh.build(fixture(end + 1, date(2025, 11, 20))[0])
    for k, rows in panel.items():
        assert rows[-1].day == d[end - (11 if k == "H-040" else 3)]
    early, _ = fixture(110, date(2022, 3, 1))
    assert min(sh.series(early["indices_daily"], "IMOEX")) == "2022-03-28"
    assert all(rows[0].day == "2022-06-01" for rows in sh.build(early).values())


@pytest.mark.parametrize("count", [0, 1, 4, 5])
def test_spread_dates(count):
    rows = [
        sh.Flow(f"2025-01-{j + 1:02d}", str(i), i if j < count else int(i == 9), i, -i, True, True)
        for j in range(5)
        for i in range(10)
    ]
    x = sh.score("H-037", rows)
    assert x["dates"] == 5 and x["spread_dates"] == count
    assert x["spread"] == (8 if count else None)
    assert x["spread_ci"] == ([8, 8] if count else [None, None])
    assert x["rank_ic_ci"][0] > 0
    assert sh.score("H-037", rows[:40])["rank_ic_ci"] == [None, None]


def test_timing():
    data, d = fixture()
    for t in (sh.TRADE, sh.BOOK):
        data[t] = data[t].with_columns(
            main_max_systime=pl.when((pl.col("tradedate") == d[8]) & (pl.col("secid") == "S1"))
            .then(None)
            .otherwise(pl.col("main_max_systime"))
        )
    data["futoi_daily"] = data["futoi_daily"].with_columns(
        systime=pl.when(pl.col("tradedate") == d[3])
        .then(pl.lit(d[4] + " 00:00:00"))
        .otherwise(pl.col("systime"))
    )
    p = sh.build(data)
    for k in sh.KEYS[:3]:
        x = sh.summarize(k, p[k])
        assert x["dates"] == 39 and x["same_day_systime"]["dates"] == 38
        assert ("same_day_systime_window" in x) == (k == "H-037")
        if k == "H-037":
            assert x["same_day_systime_window"]["dates"] == 36
    f = sh.summarize("H-040", p["H-040"])
    assert f["dates"] == 14 and f["certified_2025"]["dates"] == 11
    old = sh.build(fixture(start=date(2024, 12, 25))[0])["H-040"]
    assert sum(x.certified for x in old) == 8
    data["futoi_daily"] = data["futoi_daily"].with_columns(tradedate=pl.lit("2026-01-01"))
    assert not sh.build(data)["H-040"]


def test_gates():
    years = [1, 1, 1, 0]
    assert sh.decision(0.05, 0.01, 0.04, years) == "diagnostic_pass"
    for args in [
        (0.049, 0.01, 0, years),
        (0.05, 0, 0, years),
        (0.05, 0.01, 0.05, years),
        (0.05, 0.01, 0, [1, 1, 0, 0]),
    ]:
        assert sh.decision(*args) == "diagnostic_fail"


def test_cli(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    for bad in ["sh-20250229-x", "sh-20251230-../x", "ma-20251230-x", "sh-20251230-_x"]:
        with pytest.raises(ValueError):
            sh.main([bad])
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
    manifest = source.parent / "manifest.json"

    def save(entries):
        manifest.write_text(
            json.dumps(dict(version=1, start="2022-01-01", end="2025-12-30", files=entries))
        )

    run = "sh-20261221-test"
    save(files[:-1])
    with pytest.raises(ValueError, match="Missing"):
        sh.main([run])
    save(files)
    with pytest.raises(ValueError, match="SHA"):
        sh.main([run])
    for name in sh.PINS:
        monkeypatch.setitem(sh.PINS, name, manifest_hash(source / (name + ".parquet")))
    save([{**files[0], "sha256": "0" * 64}, *files[1:]])
    with pytest.raises(ValueError, match="SHA"):
        sh.main([run])
    save(files)
    sh.main([run])
    payload = (tmp_path / "artifacts/runs" / run / "report.json").read_text()
    assert capsys.readouterr().out.strip() == payload
    results = json.loads(payload)["results"]
    assert list(results) == list(sh.KEYS)
    assert all(
        r["evaluated"] and "no_trading_permission" in r["limitations"] and len(r["annual"]) == 4
        for r in results.values()
    )
    assert snapshot(tmp_path)[1:] == (1, 4)
    with pytest.raises(FileExistsError):
        sh.main([run])


def test_independent_inputs():
    data, _ = fixture()
    inverted, _ = fixture(sign=-1)
    original = sh.build(data)
    for k, t, cols in [
        ("H-037", sh.TRADE, ["main_avg_b", "main_avg_s"]),
        ("H-038", sh.TRADE, ["main_imbalance"]),
        ("H-039", sh.BOOK, ["main_imbalance_val_mean"]),
        ("H-040", "futoi_daily", ["pos"]),
    ]:
        changed = sh.build(
            {**data, t: data[t].with_columns(inverted[t].select(cols).get_columns())}
        )
        assert changed[k][0].signal == pytest.approx(-original[k][0].signal)
        assert all(changed[j] == original[j] for j in sh.KEYS if j != k)


def test_bootstrap_contract():
    p = sh.build(fixture()[0])
    rows = p["H-037"]
    blocks = [
        (1, 1, d["spread"], 1, 0, 1)
        for i in range(0, len(rows), 20)
        if (d := sh.cross(rows[i : i + 20], False))
    ]
    ic, spread = sh.intervals(np.asarray(blocks), 5, seed=37)
    result = sh.score("H-037", rows)
    assert result["rank_ic_ci"] == pytest.approx(ic)
    assert result["spread_ci"] == spread
    assert sh.score("H-040", p["H-040"]) == sh.metrics(p["H-040"], 10, bootstrap=True, seed=37)
    assert sh.score("H-040", p["H-040"][:9])["spread_ci"] == [None, None]
