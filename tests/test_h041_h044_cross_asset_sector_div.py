import json
from datetime import date, timedelta

import numpy as np
import polars as pl
import pytest

from experiments import h041_h044_cross_asset_sector_div as ca
from scripts.sync_registry import snapshot
from trading_model.experiment import manifest_hash

SECTORS = "MOEXOG MOEXFN MOEXMM MOEXCN MOEXIT MOEXEU MOEXTL MOEXCH MOEXRE".split()


def fixture(n=101, start=date(2023, 1, 1)):
    days = [str(start + timedelta(days=i)) for i in range(n)]
    indices = []
    stocks = []
    events = []
    for i, d in enumerate(days):
        for c, b in zip(
            ["IMOEX", "RGBI", "MCFTR", *SECTORS], [80, 200, 100, *range(100, 190, 10)], strict=True
        ):
            indices.append(dict(secid=c, tradedate=d, close=float(b + i)))
        for s, b in [("SBER", 300), ("T", 400), ("TCSG", 500)]:
            stocks.append(dict(secid=s, tradedate=d, close=float(b + i)))
        if i >= 20:
            events.append(dict(secid="SBER", ex_div_date=d, amount=float(i), currency="RUB"))
    data = dict(
        indices_daily=pl.DataFrame(indices),
        risk_free_daily=pl.DataFrame(dict(secid=["RUSFAR"] * n, tradedate=days, close=[3.65] * n)),
        universe_pit=pl.DataFrame(
            dict(
                secid=["SBER", "T", "TCSG"],
                liquidity_rank=[40, 1, 41],
                effective_date=[days[0]] * 3,
            )
        ),
        stocks_daily_adjusted=pl.DataFrame(stocks),
        stocks_daily=pl.DataFrame(stocks).with_columns(close=pl.lit(1000.0)),
        dividends_reconciled=pl.DataFrame(events),
    )
    return data, days


def test_formulas():
    data, d = fixture()
    panel = ca.build(data)
    a, b, c, e = [panel[k][0] for k in ca.KEYS]
    assert a.day == b.day == c.day == d[60]
    assert a.signal == pytest.approx(1.3 - 1.0001**60)
    assert a.control == pytest.approx(1.6 - 1.0001**60)
    assert a.target == pytest.approx(281 / 261 - 1.0001**20)
    assert b.signal == pytest.approx(0.6 - 0.3)
    assert b.control == pytest.approx(20 / 140 - 20 / 240)
    assert b.target == pytest.approx(20 / 161 - 20 / 261)
    assert {x.pair for x in panel["H-043"]} == set(SECTORS)
    assert c.pair == "MOEXOG"
    assert c.signal == pytest.approx(0.6)
    assert c.control == pytest.approx(10 / 150)
    assert c.target == pytest.approx(20 / 161)
    assert e.day == d[21] and e.pair == "div:SBER"
    assert e.signal == pytest.approx(0.021)
    assert e.control == pytest.approx(20 / 300 - 20 / 100)
    assert e.target == pytest.approx(20 / 322 - 20 / 122)
    assert e.rf_excess == pytest.approx(342 / 322 - 1.0001**20)


def test_events():
    data, d = fixture()
    events = data["dividends_reconciled"]
    extra = [
        (s, d[21], a, c)
        for s, a, c in [
            ("SBER", 4.0, "RUB"),
            ("SBER", 10.0, "USD"),
            ("SBER", -3.0, "RUB"),
            ("SBER", float("inf"), "RUB"),
            ("T", 5.0, "RUB"),
            ("TCSG", 6.0, "RUB"),
        ]
    ]
    data["dividends_reconciled"] = pl.concat(
        [pl.DataFrame(extra, schema=events.schema, orient="row"), events.reverse()]
    )
    rows = ca.build(data)["H-044"]
    assert [(x.pair, x.signal) for x in rows if x.day == d[21]] == [
        ("div:SBER", 0.025),
        ("div:T", 0.005),
    ]
    assert len(rows) == 60
    result = ca.summarize("H-044", rows)
    assert result["dates"] == 59 and result["observations"] == 60
    assert result["rank_ic_ci"] == ca.metrics(rows, 5, bootstrap=True, seed=41)["rank_ic_ci"]
    e = result["event_level"]
    assert (e["events"], e["dates"]) == (60, 59)
    for name, values in [
        ("mcftr", [r.target for r in rows]),
        ("rusfar", [r.rf_excess for r in rows]),
    ]:
        v = e[name]
        assert v["mean"] == pytest.approx(np.mean(values))
        assert v["median"] == pytest.approx(np.median(values))
        assert v["positive_share"] == pytest.approx(np.mean(np.array(values) > 0))
        daily = np.array(
            [[sum(values[:2]), 2, 0, 1, 0, 1]] + [[x, 1, 0, 1, 0, 1] for x in values[2:]]
        )
        assert v["mean_ci"] == ca.intervals(daily, 5, seed=41)[0]
    assert ca.summarize("H-044", rows[:5])["event_level"]["mcftr"]["mean_ci"] == [None, None]


def test_causality():
    data, d = fixture()
    before = ca.build(data)
    for t in ("indices_daily", "stocks_daily", "stocks_daily_adjusted", "risk_free_daily"):
        data[t] = data[t].with_columns(
            close=pl.when(pl.col("tradedate") > d[60])
            .then(pl.col("close") + 10)
            .otherwise(pl.col("close"))
        )
    pit = data["universe_pit"]
    data["universe_pit"] = pl.concat(
        [pit, pit.slice(1, 1).with_columns(effective_date=pl.lit(d[61]))]
    )
    after = ca.build(data)

    def signals(rows):
        return [(r.pair, r.signal, r.control) for r in rows if r.day == d[60]]

    for k in ca.KEYS:
        assert signals(before[k]) and signals(after[k]) == signals(before[k])
    assert after["H-044"][-1].day == d[60]


@pytest.mark.parametrize("size", [7, 8, 9])
def test_breadth(size):
    data, _ = fixture()
    data["indices_daily"] = data["indices_daily"].filter(~pl.col("secid").is_in(SECTORS[size:]))
    assert len(ca.build(data)["H-043"]) == (20 * size if size >= 8 else 0)


def test_gaps():
    data, d = fixture()
    for name, s, i in [
        ("indices_daily", "RGBI", 0),
        ("stocks_daily", "SBER", 20),
        ("stocks_daily_adjusted", "SBER", 23),
    ]:
        data[name] = data[name].filter(~((pl.col("secid") == s) & (pl.col("tradedate") == d[i])))
    data["indices_daily"] = data["indices_daily"].with_columns(
        close=pl.when((pl.col("tradedate") == d[0]) & pl.col("secid").is_in(SECTORS[:2]))
        .then(0.0)
        .otherwise(pl.col("close"))
    )
    panel = ca.build(data)
    for k in ca.KEYS[:3]:
        assert panel[k][0].day == d[61]
    assert panel["H-044"][0].day == d[23]


def test_calendar():
    data, d = fixture(120, date(2025, 9, 20))
    cut = d.index("2025-12-30")
    p = ca.build(data)
    assert p == ca.build(fixture(cut + 1, date(2025, 9, 20))[0])
    assert all(rows[-1].day == d[cut - 21] for rows in p.values())
    early, days = fixture(150, date(2022, 3, 1))
    e = ca.build(early)
    assert e["H-041"][0].day == max("2022-06-01", days[days.index("2022-03-28") + 60])
    early["indices_daily"] = early["indices_daily"].filter(~pl.col("tradedate").is_in(days[30:40]))
    assert ca.build(early)["H-041"][0].day == days[days.index("2022-03-28") + 70]
    assert e["H-044"][0].day == "2022-06-01"
    june, _ = fixture(start=date(2022, 4, 1))
    assert all(rows[0].day == "2022-06-01" for rows in ca.build(june).values())


def test_raw_wiring():
    data, d = fixture()
    base = ca.build(data)
    for k, code in zip(ca.KEYS, ["RGBI", "MCFTR", "MOEXOG", "SBER"], strict=True):
        alt = data.copy()
        if k == "H-044":
            alt["dividends_reconciled"] = data["dividends_reconciled"].with_columns(
                amount=100 - pl.col("amount")
            )
        else:
            codes = SECTORS if k == "H-043" else [code]
            alt["indices_daily"] = data["indices_daily"].with_columns(
                close=pl.when((pl.col("tradedate") < d[20]) & pl.col("secid").is_in(codes))
                .then(500 - pl.col("close"))
                .otherwise(pl.col("close"))
            )
        flipped = ca.build(alt)[k]
        assert [x.target for x in base[k]] == [x.target for x in flipped]
        a, b = [ca.summarize(k, rows) for rows in (base[k], flipped)]
        print(
            k,
            code,
            "raw",
            tuple(
                frame["dividends_reconciled"].filter(pl.col("ex_div_date") == d[21])["amount"][0]
                if k == "H-044"
                else frame["indices_daily"].filter(pl.col("secid") == code)["close"][0]
                for frame in (data, alt)
            ),
            "signal",
            base[k][0].signal,
            flipped[0].signal,
            "IC",
            a["rank_ic"],
            b["rank_ic"],
            "spread",
            a["spread"],
            b["spread"],
        )
        for field in ("rank_ic", "spread"):
            assert abs(a[field]) > 0 and b[field] == pytest.approx(-a[field])
        assert a == ca.summarize(k, base[k])


@pytest.mark.parametrize("n", [0, 1, 19, 20])
def test_spread_dates(n):
    rows = [
        ca.Observation(f"2023-01-{j + 1:02d}", str(i), i if j < n else int(i == 8), i, -i)
        for j in range(20)
        for i in range(9)
    ]
    result = ca.score("H-043", rows)
    assert result["dates"] == 20 and result["spread_dates"] == n
    assert result["spread"] == (7 if n else None)
    assert result["spread_ci"] == ([7, 7] if n else [None, None])
    assert ca.score("H-043", rows[:-9])["rank_ic_ci"] == [None, None]


def test_regime():
    rows = [
        ca.Observation(str(date(2023, 1, 1) + timedelta(days=i)), "RGBI", i % 2, (i - 20) / 100, i)
        for i in range(47)
    ]
    res = ca.summarize("H-041", rows)
    assert res["rank_ic_ci"] == ca.metrics(rows, 20, bootstrap=True, seed=41)["rank_ic_ci"]
    for key, part in [("positive", rows[1::2]), ("nonpositive", rows[::2])]:
        group = res["regime_positive"][key]
        y = np.array([r.target for r in part])
        assert group["dates"] == len(y)
        assert group["mean"] == pytest.approx(y.mean())
        assert group["positive_share"] == pytest.approx((y > 0).mean())
        assert (
            group["mean_ci"]
            == ca.intervals(np.array([[v, 1, 0, 1, 0, 1] for v in y]), 20, seed=41)[0]
        )
    assert ca.summarize("H-041", rows[:1])["regime_positive"]["positive"]["mean"] is None


def test_decision():
    years = [1, 1, 1, 0]
    assert ca.decision(0.05, 0.01, 0.04, years) == "diagnostic_pass"
    for args in [
        (0.049, 0.01, 0, years),
        (0.05, 0, 0, years),
        (0.05, 0.01, 0.05, years),
        (0.05, 0.01, 0, [1, 1, 0, 0]),
    ]:
        assert ca.decision(*args) == "diagnostic_fail"


def test_cli(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    for bad in ["ca-20250229-x", "ca-20251230-../x", "sh-20251230-x", "ca-20251230-_x"]:
        with pytest.raises(ValueError):
            ca.main([bad])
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

    run = "ca-20261221-test"
    save(files[:-1])
    with pytest.raises(ValueError, match="Missing"):
        ca.main([run])
    save(files)
    with pytest.raises(ValueError, match="SHA"):
        ca.main([run])
    for name in ca.PINS:
        monkeypatch.setitem(ca.PINS, name, manifest_hash(source / (name + ".parquet")))
    save([{**files[0], "sha256": "0" * 64}, *files[1:]])
    with pytest.raises(ValueError, match="SHA"):
        ca.main([run])
    save(files)
    ca.main([run])
    payload = (tmp_path / "artifacts/runs" / run / "report.json").read_text()
    assert capsys.readouterr().out.strip() == payload
    results = json.loads(payload)["results"]
    assert list(results) == list(ca.KEYS)
    assert all(
        r["evaluated"] and "no_trading_permission" in r["limitations"] and len(r["annual"]) == 4
        for r in results.values()
    )
    assert snapshot(tmp_path)[1:] == (1, 4)
    with pytest.raises(FileExistsError):
        ca.main([run])


def test_event_boundaries():
    data, d = fixture()
    data["dividends_reconciled"] = data["dividends_reconciled"].filter(
        pl.col("ex_div_date").is_in([d[20], d[21], d[79], d[80]])
    )
    assert [r.day for r in ca.build(data)["H-044"]] == [d[21], d[79]]
    data["stocks_daily"] = data["stocks_daily"].with_columns(close=pl.lit(0.0))
    assert ca.build(data)["H-044"] == []


@pytest.mark.parametrize("offsets", [(0, 60), (50, 60), (61, 81)])
def test_flat_sector(offsets):
    data, d = fixture()
    data["indices_daily"] = data["indices_daily"].with_columns(
        close=pl.when(
            pl.col("secid").is_in(SECTORS) & pl.col("tradedate").is_in([d[i] for i in offsets])
        )
        .then(100.0)
        .otherwise(pl.col("close"))
    )
    assert d[60] not in {r.day for r in ca.build(data)["H-043"]}


def test_rate_and_block():
    data, d = fixture()
    data["risk_free_daily"] = data["risk_free_daily"].with_columns(
        close=pl.when(pl.col("tradedate") >= d[61]).then(7.30).otherwise(pl.col("close"))
    )
    row = ca.build(data)["H-041"][0]
    assert row.signal == pytest.approx(1.3 - 1.0001**60)
    assert row.target == pytest.approx(281 / 261 - 1.0002**20)
    rows = ca.build(fixture(114)[0])["H-043"]
    blocks = []
    for i in range(0, len(rows), 9):
        x = ca.cross(rows[i : i + 9], False)
        blocks.append([x["rank_ic"], 1, x["spread"], 1, 0, 1])
    assert ca.score("H-043", rows)["spread_ci"] == ca.intervals(np.array(blocks), 20, seed=41)[1]
