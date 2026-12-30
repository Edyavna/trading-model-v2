"""Synthetic fixtures only. No project data or trial IDs."""

from datetime import UTC, date, datetime, timedelta
from math import isclose

import polars as pl
import pytest

from experiments import h028_h030_futoi_commodities as base

D = [str(d) for i in range(75) if (d := date(2024, 1, 1) + timedelta(days=i)).weekday() < 5]
N = [f"A{i}" for i in range(11)]


def bar(d, s, t, a, b, v=1, fake=False):
    ts = datetime.fromisoformat(d + "T" + t + "+03:00").astimezone(UTC)
    return dict(ts_utc=ts, secid=s, open=a, close=b, is_synthesized=fake, volume_shares=v)


def test_sessions():
    from experiments import h048_h051_intraday_hi2_futoi as m

    rows = [
        bar(D[0], "X", t, i, i)
        for i, t in enumerate(
            ["09:59", "10:00", "18:40", "18:41", "18:59", "19:00", "23:50", "23:51"], 1
        )
    ]
    rows += [
        bar(D[0], "X", "23:49", 11, 11, 0),
        bar(D[0], "X", "10:01", 11, 11, 1, True),
        bar("2024-01-06", "X", "10:00", 1, 2),
        bar("2026-01-01", "X", "10:00", 1, 2),
    ]
    assert m.sessions(pl.DataFrame(rows[::-1]).lazy()) == {(D[0], "X"): (2, 3, 7)}
    assert m.sessions(pl.DataFrame(rows[5:6] + rows[8:]).lazy()) == {}
    assert m.sessions(pl.DataFrame(rows[1:2] + rows[8:]).lazy()) == {(D[0], "X"): (2, 2, None)}


def test_evening():
    from experiments import h048_h051_intraday_hi2_futoi as m

    days = [D[4], "2024-01-06", D[5]]
    b = {(D[4], s): (100, 101 + i, 105 + 2 * i) for i, s in enumerate(N)}
    b.update({(D[5], s): (101 + i, 102 + 2 * i, None) for i, s in enumerate(N)})

    def build():
        return m.evening(days, dict.fromkeys(days, N), b, set())

    a = build()
    assert len(a) == 11 and a[0].signal == pytest.approx(1 - 105 / 101)
    assert a[0].control == pytest.approx(-0.01) and a[0].target == pytest.approx(102 / 101 - 1)
    assert a[0].overnight == 0
    b[D[5], N[0]] = (101, 107, 1)
    z = build()[0]
    print(a[0], z)
    assert z.signal == a[0].signal and z.target != a[0].target
    assert len(m.evening(days, dict.fromkeys(days, N), b, {(D[5], N[0])})) == 10
    b[D[5], N[1]] = (1, 1, None)
    assert len(build()) == 10
    b[D[4], N[2]] = (0, 1, 1)
    assert not build()


def fixture():
    rows = [
        dict(
            tradedate=d,
            secid=s,
            metric=k,
            value=(i + 1) * j if k == "hhi_buy" else 3,
            systime=d + " 23:59:59",
        )
        for j, d in enumerate(D)
        for i, s in enumerate(N)
        for k in ("hhi_buy", "hhi_sell")
    ]
    pit = pl.DataFrame(
        [dict(effective_date=D[0], liquidity_rank=i + 31, secid=s) for i, s in enumerate(N)]
    )
    price = pl.DataFrame(
        [
            dict(tradedate=d, secid=s, close=1000 + (i + 1) * j)
            for j, d in enumerate(D)
            for i, s in enumerate(N)
        ]
    )
    return rows, pit, price


def test_hi2():
    from experiments import h048_h051_intraday_hi2_futoi as m

    r, pit, p = fixture()
    basket = m.members(pit, D)
    assert len(basket[D[0]]) == 10 and N[-1] not in basket[D[0]]

    def go(rows, price=p):
        return m.hi2(D, basket, pl.DataFrame(rows), price)

    a = go(r)[0]
    assert a.signal == 7.5 and a.certified and a.control == pytest.approx(0.02)
    assert a.target == pytest.approx(1031 / 1021 - 1)
    for row in r:
        if row["tradedate"] > D[20]:
            row["value"] = 10000
        if row["tradedate"] == D[2]:
            row["systime"] = D[3] + " 00:00:00"
    z = go(
        r[::-1],
        p.with_columns(
            pl.when(pl.col("tradedate") == D[31])
            .then(2000)
            .otherwise(pl.col("close"))
            .alias("close")
        ),
    )[0]
    print(a, z)
    assert z.signal == a.signal and not z.certified and z.target != a.target
    assert go([x for x in r if x["tradedate"] >= D[6]])[0].signal == 10
    assert not any(x.day == D[20] for x in go([x for x in r if x["tradedate"] >= D[7]]))
    with pytest.raises(ValueError):
        go(r + [r[0]])


def positions(code):
    return [
        dict(
            ticker=code,
            trade_session_date=d,
            tradedate=d,
            tradetime="18:00:00",
            systime=d + " 18:01:00",
            clgroup=g,
            pos=j if g == "YUR" else -j,
            pos_long=50,
        )
        for j, d in enumerate(D)
        for g in ("YUR", "FIZ")
    ]


@pytest.mark.parametrize("code", ["GD", "CR"])
def test_futures(code):
    from experiments import h048_h051_intraday_hi2_futoi as m

    rows = positions(code)
    prices = {d: 100 + i for i, d in enumerate(D)}
    rates = {date.fromisoformat(D[0]): 0.1}

    def go(rr):
        return m.futures(D + ["2025-12-31", "2026-01-01"], pl.DataFrame(rr), code, prices, rates)

    a = go(rows)[0]
    expected = base.zscore([base.snapshot(rows[2 * i : 2 * i + 2], D[i + 1]) for i in range(1, 21)])
    assert a.signal == expected[0] > 0 and a.certified and a.control == pytest.approx(0.2)
    assert a.target == pytest.approx(
        131 / 121 - 1 - base.risk_free(list(map(date.fromisoformat, D[21:32])), rates)
    )
    rows[40]["systime"] = D[21] + " 00:00:00"
    prices[D[31]] = 140
    z = go(rows[::-1])[0]
    print(a, z)
    assert z.signal == a.signal and not z.certified and z.target != a.target
    assert not any(x.day == D[20] for x in go(rows[:41] + rows[42:]))
    assert not go([dict(x, pos=1) for x in rows])


def test_rule():
    from experiments import h048_h051_intraday_hi2_futoi as m

    assert m.decision(0.05, 0.001, 0.04, [1, 1, 1, 0]) == "diagnostic_pass"
    for args in [
        (0.049, 0.01, 0, [1] * 4),
        (0.05, 0, 0, [1] * 4),
        (0.05, 0.01, 0.05, [1] * 4),
        (0.05, 0.01, 0, [1, 1, 0, 0]),
    ]:
        assert m.decision(*args) == "diagnostic_fail"
    a = [base.Observation(d, "GD", i, i % 7, i % 3) for i, d in enumerate(D)]
    s = m.summary("H-050", a)
    assert s == m.summary("H-050", a)
    assert s["rank_ic_ci"] == base.metrics(a, 10, bootstrap=True, seed=48)["rank_ic_ci"]
    assert isclose(s["rank_ic"], base.metrics(a, 10)["rank_ic"])
    assert m.summary("H-048", [])["status"] == "diagnostic_fail"


def synthetic():
    r, pit, p = fixture()
    pit = pit.with_columns((pl.col("liquidity_rank") - 30).alias("liquidity_rank"))

    def series(code, mult):
        return [
            dict(tradedate=d, secid=code, close=1000 + i * mult + i % 7) for i, d in enumerate(D)
        ]

    data = {
        "indices_daily": pl.DataFrame(series("IMOEX", 1) + series("MCFTR", 2)),
        "risk_free_daily": pl.DataFrame([dict(tradedate=D[0], secid="RUSFAR", close=10)]),
        "gldrub_daily": pl.DataFrame(series("GLDRUB_TOM", 3)),
        "cnyrub_daily": pl.DataFrame(series("CNYRUB_TOM", 4)),
        "universe_pit": pit,
        "stocks_daily_adjusted": p,
        "algopack_hi2_daily": pl.DataFrame(r),
        "futoi_extended_daily": pl.DataFrame(
            positions("GD") + positions("CR") + positions("IMOEXF")
        ),
        "algopack_tradestats_daily": p.with_columns(
            pl.col("close").alias("main_avg_b"), pl.lit(1).alias("main_avg_s")
        ),
    }
    bars = pl.DataFrame(
        [
            bar(d, s, t, 1000, 1010 + i * (j + 1) + (i * i if t == "19:00" else 0))
            for j, d in enumerate(D[:12])
            for i, s in enumerate(N)
            for t in ("10:00", "19:00")
        ]
    )
    return data, bars


def test_diagnostics():
    from experiments import h048_h051_intraday_hi2_futoi as m

    data, bars = synthetic()

    def go(splits):
        return m.evaluate(data, m.sessions(bars.lazy()), splits)

    a = go(set())
    assert a["H-048"]["dates"] == 11 and a["H-048"]["structure"]["overnight"] < 0
    assert a["H-049"]["h035"]["signal_corr"] > 0.99
    assert a["H-049"]["same_day_systime"]["dates"] > 0
    assert a["H-050"]["observations"] > 0
    assert a["H-051"]["imoexf"]["rank_ic"] is not None
    assert a["H-051"]["premia"]["20"]["2024"]["count"] == len(D) - 21
    assert a["H-051"]["premia"]["10"]["2024"]["gold_corr"] is not None
    data.pop(m.TRADE)
    data["risk_free_daily"] = data["risk_free_daily"].with_columns(pl.lit(20).alias("close"))
    b = go({(D[1], N[0]), (D[1], N[1])})
    print(a["H-048"]["dates"], b["H-048"]["dates"], a["H-049"]["h035"], b["H-049"]["h035"])
    print(
        "synthetic RUSFAR 10 / 20",
        a["H-051"]["premia"]["10"]["2024"]["mean"],
        b["H-051"]["premia"]["10"]["2024"]["mean"],
    )
    assert b["H-049"]["h035"] is None and b["H-049"]["status"] == a["H-049"]["status"]
    assert b["H-048"]["dates"] == 10
    assert a["H-051"]["premia"]["10"]["2024"]["mean"] > b["H-051"]["premia"]["10"]["2024"]["mean"]


def test_source(tmp_path, monkeypatch, capsys):
    import json

    from experiments import h048_h051_intraday_hi2_futoi as m

    data, bars = synthetic()
    for folder in ("data/processed/bars_1m/2024", "configs"):
        (tmp_path / folder).mkdir(parents=True)
    records = []
    for name, frame in [*data.items(), ("bars_1m/2024/X", bars)]:
        path = "data/processed/" + name + ".parquet"
        frame.write_parquet(tmp_path / path)
        records.append(dict(path=path, commands=["synthetic"], sha256=m.digest(tmp_path / path)))
    manifest = tmp_path / "data/manifest.json"
    manifest.write_text(json.dumps(dict(files=records, version=1, start=D[0], end=D[-1])))
    config = tmp_path / "configs/equity_action_evidence.json"
    config.write_text(json.dumps(dict(splits=[dict(date=D[1], secid=N[1])])))
    monkeypatch.setattr(m, "PINS", (m.digest(manifest), m.digest(config)))
    monkeypatch.setattr(m, "EXPECTED_DAYS", len(D))
    result = m.load(tmp_path)
    assert result["H-048"]["observations"] == 120
    print(result["H-048"]["observations"], result["H-049"]["dates"])
    monkeypatch.chdir(tmp_path)
    for run in ("ih-20000101-syntheticA", "ih-20000101-syntheticB"):
        capsys.readouterr()
        m.main([run])
        report = tmp_path / "artifacts" / "runs" / run / "report.json"
        payload = json.loads(report.read_bytes())
        assert payload == json.loads(capsys.readouterr().out)
        assert payload["run_id"] == run and payload["results"] == result
        assert payload["gross_only"] and payload["no_trading_permission"]
        with capsys.disabled():
            print(
                "synthetic run_id", run, "output", report.relative_to(tmp_path), payload["run_id"]
            )
        with pytest.raises(ValueError):
            m.main([run])
    config.write_text("{}")
    with pytest.raises(ValueError):
        m.load(tmp_path)
    with pytest.raises(ValueError):
        m.main(["../escape"])


def test_sensitivity():
    from experiments import h048_h051_intraday_hi2_futoi as m

    data, bars = synthetic()
    sessions = m.sessions(bars.lazy())

    def observe(data):
        result = m.evaluate(data, sessions, set())
        return [r["observations"] for r in result.values()]

    baseline = observe(data)
    for name, i in [
        ("universe_pit", 0),
        ("indices_daily", 0),
        ("stocks_daily_adjusted", 1),
        (m.HI, 1),
        (m.FO, 2),
        ("gldrub_daily", 2),
        ("cnyrub_daily", 3),
    ]:
        frame = data[name]
        if name == "universe_pit":
            frame = frame.filter(pl.col("liquidity_rank") < 10)
        elif name == "indices_daily":
            frame = frame.filter(pl.col("tradedate") != D[1])
        elif name == m.HI:
            frame = frame.filter(pl.col("metric") != "hhi_sell")
        else:
            frame = frame.head(0)
        changed = observe({**data, name: frame})
        print(name, baseline, changed)
        assert changed[i] < baseline[i]
    assert observe(data) == baseline


def test_strict_dates_and_blocks():
    from experiments import h048_h051_intraday_hi2_futoi as m

    data, bars = synthetic()
    sess = m.sessions(bars.reverse().lazy())
    rows = m.evening(D, dict.fromkeys(D, N), sess, set())
    s = m.summary("H-048", rows)
    assert s == m.summary("H-048", rows)
    assert s["block"] == 5 and s["seed"] == 48 and s["rank_ic_ci"][0] is not None
    assert m.members(data["universe_pit"], ["2023-12-29"]) == {"2023-12-29": []}
    dates = D + ["2025-12-31", "2026-01-01"]
    p = {d: 100 + i for i, d in enumerate(dates)}
    z = m.futures(dates, data[m.FO], "GD", p, {date.fromisoformat(D[0]): 0})
    assert z[-1].day == D[-12] and z[-1].target == pytest.approx(p[D[-1]] / p[D[-11]] - 1)
    assert not m.futures(D[:20], data[m.FO], "GD", p, {})
    assert not m.evening(["2025-12-30", "2025-12-31"], {}, {}, set())
    assert m.corr([(1, 1), (1, 2)]) is None
    assert m.corr([(1, 2), (2, 1)]) == pytest.approx(-1)
    assert m.corr([]) is None
    assert m.corr([(1, 2), (None, 2)]) is None
    assert not m.eligible([base.Observation(D[0], s, 1, i, i) for i, s in enumerate(N)])
    assert m.decision(None, None, None, []) == "diagnostic_fail"
