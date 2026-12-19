import json
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import polars as pl
import pytest

from experiments import h028_h030_futoi_commodities as fc
from scripts.sync_registry import snapshot

D = [str(date(2025, 1, 1) + timedelta(days=i)) for i in range(90)]


def inputs(change=100):
    indices = []
    stock = []
    positions = []
    rates = []
    commodities = []
    for i, d in enumerate(D):
        scale = 1 if i < change else 1.2
        for j, t in enumerate(("IMOEX", "MCFTR", "MOEXOG", "MOEXMM", "SBER", "GAZP", "LKOH")):
            value = 100 + j * i + (i * i * (j + 1)) % 17
            (stock if j >= 4 else indices).append(
                dict(secid=t, tradedate=d, close=float(value) * (scale if j in (1, 2, 4) else 1))
            )
        for j, t in enumerate(("MX", "SR", "GZ", "LK")):
            pos = ((i * i + j * i * 3) % 37 - 18) * (1 if i < change else -1)
            for g in ("YUR", "FIZ"):
                positions.append(
                    dict(
                        ticker=t,
                        trade_session_date=d,
                        tradedate=d,
                        tradetime="19:00:00",
                        systime=d + " 23:00:00",
                        clgroup=g,
                        pos=pos if g == "YUR" else -pos,
                        pos_long=50,
                    )
                )
        rates.append(dict(secid="RUSFAR", tradedate=d, close=0.0 if i < change else 12.0))
        commodities.append(
            dict(
                tradedate=d,
                brent_rub_index_proxy=(100 + i * i % 67) * scale,
                gold_rub_index_proxy=(100 + i * i % 43) * scale,
            )
        )
    return {
        name: pl.DataFrame(rows)
        for name, rows in zip(
            (
                "indices_daily",
                "stocks_daily_adjusted",
                "futoi_daily",
                "risk_free_daily",
                "commodities_rub_daily",
            ),
            (indices, stock, positions, rates, commodities),
            strict=True,
        )
    }


def test_target_and_prefix():
    data = inputs()
    a = fc.build(data)
    b = fc.build(inputs(31))
    assert a == fc.build({k: v.reverse() for k, v in data.items()})
    for key in a:
        prefix = [x for x in a[key] if x.day <= D[30]]
        assert prefix and [(x.day, x.pair, x.signal, x.control) for x in prefix] == [
            (x.day, x.pair, x.signal, x.control) for x in b[key] if x.day <= D[30]
        ]
        assert any(x.target != y.target for x, y in zip(a[key], b[key], strict=True))

    def ret(j, h):
        def price(i):
            return 100 + j * i + (i * i * (j + 1)) % 17

        return price(31 + h) / price(31) - 1

    def rows(k):
        return {x.pair: x for x in a[k] if x.day == D[30]}

    assert rows("H-028")["MX"].target == pytest.approx(ret(1, 10))
    trio = rows("H-029")
    assert len(trio) == 3 and sum(x.signal for x in trio.values()) == pytest.approx(0)
    assert sum(x.control for x in trio.values()) == pytest.approx(0)
    for j, k in enumerate(("SBER", "GAZP", "LKOH"), 4):
        assert trio[k].target == pytest.approx(
            ret(j, 10) - np.mean([ret(q, 10) for q in (4, 5, 6)])
        )
    for j, k in enumerate(("MOEXOG", "MOEXMM"), 2):
        assert rows("H-030")[k].target == pytest.approx(ret(j, 20) - ret(0, 20))
    print("targets", [(k, len(v), v[0]) for k, v in a.items()])


def test_snapshot():
    pair = inputs()["futoi_daily"].head(2).to_dicts()
    older = [dict(x, tradedate="2024-12-31", pos=0) for x in pair]
    assert fc.snapshot(older + pair, D[1]) == (-0.18, True)
    assert fc.snapshot(older + pair[:1], D[1]) is None
    assert fc.snapshot([pair[0], dict(pair[1], tradetime="18:00:00")], D[1]) is None
    assert fc.snapshot([dict(x, pos_long=0) for x in pair], D[1]) is None
    assert fc.snapshot(pair + pair, D[1]) is None
    assert fc.snapshot([dict(x, systime=D[1] + " 00:00:00") for x in pair], D[1]) == (-0.18, False)


def test_gaps_and_timing():
    data = inputs()
    data["commodities_rub_daily"] = data["commodities_rub_daily"].filter(
        pl.col("tradedate") != D[25]
    )
    data["futoi_daily"] = (
        data["futoi_daily"]
        .filter(~((pl.col("ticker") == "SR") & (pl.col("tradedate") == D[25])))
        .with_columns(
            pl.when(pl.col("tradedate") == D[24])
            .then(pl.lit(D[25] + " 00:00:00"))
            .otherwise(pl.col("systime"))
            .alias("systime")
        )
    )
    out = fc.build(data)
    for k, end in [("H-029", 44), ("H-030", 45)]:
        dates = {x.day for x in out[k]}
        assert D[24] in dates and D[end + 1] in dates
        assert not dates.intersection(D[25 : end + 1])
    assert not any(x.certified for x in out["H-028"] if D[24] <= x.day <= D[43])
    assert any(x.certified for x in out["H-028"] if x.day == D[44])


def test_metrics():
    rows = fc.build(inputs())["H-029"]
    first = fc.metrics(rows, 10, bootstrap=True)
    assert first == fc.metrics(rows, 10, bootstrap=True)
    assert len(first["rank_ic_ci"]) == len(first["spread_ci"]) == 2
    assert first["dates"] == len(rows) // 3
    print(first)
    assert fc.metrics([], 10)["rank_ic"] is None
    assert fc.metrics([x._replace(signal=1.0) for x in rows], 10)["rank_ic"] is None


def test_gate():
    yes = [1, 1, 1, 0]
    assert fc.decision(0.05, 0.01, 0.049, yes) == "diagnostic_pass"
    for args in [
        (0.049, 0.01, 0, yes),
        (0.05, 0, 0, yes),
        (0.05, 0.01, 0.05, yes),
        (0.06, 0.01, 0.07, yes),
        (0.05, 0.01, 0, [1, 1, 0, None]),
        (None, None, None, yes),
    ]:
        assert fc.decision(*args) == "diagnostic_fail"


def test_cli(monkeypatch, capsys):
    with TemporaryDirectory(dir=Path.cwd()) as temp, monkeypatch.context() as m:
        root = Path(temp)
        m.chdir(root)
        folder = root / "data" / "processed"
        folder.mkdir(parents=True)
        for name, frame in inputs().items():
            frame.write_parquet(folder / (name + ".parquet"))
        m.setattr(fc, "EXPECTED_SHA", "bad")
        with pytest.raises(ValueError, match="SHA"):
            fc.main(["fc-20251230-wrong"])
        m.setattr(fc, "EXPECTED_SHA", fc.manifest_hash(folder / "stocks_daily_adjusted.parquet"))
        scores = []
        for tag, cut in [("a", 100), ("b", 31)]:
            run = "fc-20251230-" + tag
            inputs(cut)["futoi_daily"].write_parquet(folder / "futoi_daily.parquet")
            fc.main([run])
            output = capsys.readouterr()
            assert "manifest" in output.err
            report = json.loads(
                (root / "artifacts" / "runs" / run / "report.json").read_text("utf8")
            )
            assert json.loads(output.out) == report and report["run_id"] == run
            results = report["results"]
            assert set(results) == {"H-028", "H-029", "H-030"}
            assert set(results["H-030"]["pairs"]) == {"MOEXOG", "MOEXMM"}
            assert results["H-029"]["certified_2025"]["dates"] > 0
            assert all(x["evaluated"] and len(x["annual"]) == 4 for x in results.values())
            scores.append(results["H-028"]["rank_ic"])
        print("synthetic MX IC", scores)
        assert scores[0] != scores[1]
        with pytest.raises(FileExistsError):
            fc.main([run])
        single = root / "artifacts" / "runs" / "h027-example"
        single.mkdir()
        (single / "report.json").write_text(json.dumps(dict(run_id=single.name, status="stop")))
        assert snapshot(root)[1:] == (3, 7)


def test_exact_statistics_and_rates():
    assert fc.zscore([(1.0, True)] * 20) is None
    assert fc.zscore([(1.0, True)] * 19) is None
    assert fc.zscore([(i, True) for i in range(20)])[0] == pytest.approx(9.5 / np.sqrt(35))
    days = [date(2024, 12, 30), date(2025, 1, 2), date(2025, 1, 3)]
    assert fc.risk_free(days, {days[0]: 1.2, days[1]: 1, days[2]: 0}) == pytest.approx(
        (1 + 3 * 1.2 / 365) * (1 + 1 / 365) - 1
    )
    rows = [fc.Observation(d, "MX", i, i / 100, -i) for i, d in enumerate(D[:20])]
    stats = fc.metrics(rows, 10, bootstrap=True)
    assert stats["rank_ic"] == pytest.approx(1)
    assert stats["control_rank_ic"] == pytest.approx(-1)
    assert stats["delta_ic"] == pytest.approx(2)
    assert stats["spread"] == pytest.approx(0.16)
    triple = [
        fc.Observation(D[0], t, s, y, 0)
        for t, s, y in zip(fc.STOCKS.values(), (1, 1, -2), (0.1, 0.3, -0.4), strict=True)
    ]
    assert fc.metrics(triple, 10)["spread"] == pytest.approx(0.6)
    assert fc.metrics(rows[:9], 10, bootstrap=True)["rank_ic_ci"] == [None, None]


def test_source_sensitivity():
    original = inputs()
    base = fc.build(original)
    for name, key, field in [
        ("risk_free_daily", "H-028", "target"),
        ("indices_daily", "H-030", "target"),
        ("stocks_daily_adjusted", "H-029", "target"),
        ("commodities_rub_daily", "H-030", "signal"),
        ("futoi_daily", "H-029", "signal"),
    ]:
        changed = fc.build({**original, name: inputs(31)[name]})
        pairs = [
            (getattr(x, field), getattr(y, field))
            for x, y in zip(base[key], changed[key], strict=True)
            if getattr(x, field) != getattr(y, field)
        ]
        assert pairs
        print(name, key, field, pairs[0])


def test_certification_and_calendar():
    data = inputs()
    shifted = {d: str(date(2024, 12, 1) + timedelta(days=i)) for i, d in enumerate(D)}
    for k, v in data.items():
        data[k] = v.with_columns(
            pl.col(col).replace(shifted)
            for col in ("tradedate", "trade_session_date")
            if col in v.columns
        )
    data["futoi_daily"] = data["futoi_daily"].with_columns(
        (pl.col("tradedate") + pl.lit(" 23:59:59")).alias("systime")
    )
    results = fc.build(data)
    for k in ("H-028", "H-029"):
        assert min(x.day for x in results[k] if x.certified) == "2025-01-20"
        assert not any(x.certified for x in results[k] if x.day.startswith("2024"))
    with pytest.raises(ValueError, match="Invalid run ID"):
        fc.main(["../escape"])
