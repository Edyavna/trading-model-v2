"""No production inputs: all histories, manifests and reports are synthetic."""

import hashlib
import json
from datetime import date, datetime, timedelta

import polars as pl
import pytest

from experiments import h052_h055_rates_basis_funding_eve as m
from scripts.sync_registry import snapshot

D = [str(d) for i in range(77) if (d := date(2024, 1, 1) + timedelta(days=i)).weekday() < 5]
N = list("ABCDEFGHIJKL")
ZERO = {date.fromisoformat(d): 0.0 for d in D}


def daily(*codes):
    return pl.DataFrame(
        [
            dict(secid=s, tradedate=d, close=100 + i * (j + 1) + i % 3)
            for j, s in enumerate(codes)
            for i, d in enumerate(D)
        ]
    )


def inputs():
    return dict(
        indices_daily=daily("IMOEX", "MCFTR"),
        bonds_etfs_daily=daily("RGBITR", "RUCBTRNS", "SBMX", "GOLD", "SBGB"),
        gldrub_daily=daily("GLDRUB_TOM"),
        cnyrub_daily=daily("CNYRUB_TOM"),
        risk_free_daily=daily("RUSFAR").with_columns(pl.lit(0.0).alias("close")),
        macro_rates_zcyc_daily=pl.DataFrame(
            [
                dict(series="ZCYC", tenor_years=t, tradedate=d, value=t + i % 7 * t)
                for t in (1.0, 10.0)
                for i, d in enumerate(D)
            ]
        ),
        forts_daily=daily("MXH4", "MXM4", "MXU4").with_columns(
            pl.lit("MIX").alias("assetcode"), (8500 + pl.col("close") * 5).alias("close")
        ),
        forts_contracts=pl.DataFrame(
            [
                dict(
                    secid=s,
                    assetcode="MIX",
                    first_observed=D[0],
                    expiry_date=date.fromisoformat(D[0]) + timedelta(days=k),
                )
                for s, k in zip(("MXH4", "MXM4", "MXU4"), [9, 10, 110], strict=True)
            ]
        ),
        futoi_daily=pl.DataFrame(
            [
                dict(
                    ticker="MX",
                    trade_session_date=d,
                    tradedate=d,
                    tradetime="18:00:00",
                    systime=None,
                    clgroup=g,
                    pos=i * i,
                    pos_long=2000,
                )
                for i, d in enumerate(D)
                for g in ("YUR", "FIZ")
            ]
        ),
        forts_perpetual_daily=daily("GLDRUBF", "IMOEXF", "CNYRUBF").with_columns(
            (pl.col("close") + 2).alias("settleprice"), pl.lit(1.0).alias("swaprate")
        ),
        universe_pit=pl.DataFrame(
            [dict(secid=s, effective_date=D[0], liquidity_rank=i + 1) for i, s in enumerate(N)]
        ),
    )


def test_curve_and_entry():
    data = inputs()
    s = m.slope(data["macro_rates_zcyc_daily"])
    assert s[D[20]] == 63
    p = {d: 100 + i for i, d in enumerate(D)}
    r = m.forward(D, p, ZERO, s)[0]
    assert r.day == D[20] and r.target == pytest.approx(141 / 121 - 1)
    assert r.control == pytest.approx(0.2)
    s[D[20]] = 1
    assert m.forward(D, p, ZERO, s)[0].signal == 1


def test_mix():
    data = inputs()
    f = data["forts_daily"].with_columns(
        pl.when(pl.col("secid") == "MXM4").then(10100.0).otherwise(20000.0).alias("close")
    )
    spot = dict.fromkeys(D, 100.0)
    rates = dict.fromkeys(ZERO, 0.12)
    spread = m.spreads(D, f, data["forts_contracts"], spot, rates)
    assert spread[D[0]] == pytest.approx(0.01 * 36.5 - 0.12)
    assert spread[D[1]] == pytest.approx(365 / 109 - 0.12)
    sig = m.basis(D, spread)
    assert D[3] not in sig and sig[D[4]] == pytest.approx(-sum(spread[d] for d in D[:5]) / 5)
    del spread[D[2]]
    assert D[6] not in m.basis(D, spread)
    h = m.h031_corr(D, data["futoi_daily"], sig)
    assert h["N"] == len(D) - 19 and all(h[k] is not None for k in ("pearson", "spearman"))


def test_carry():
    spot = {d: 100 + 2 * i for i, d in enumerate(D)}
    fut = {d: dict(close=103 + i, settleprice=100 + i, swaprate=1.0) for i, d in enumerate(D)}
    r = m.carry(D, spot, fut, dict.fromkeys(ZERO, 0.365))[0]
    assert r.day == D[9] and r.signal == pytest.approx(sum(1 / i for i in range(100, 110)) / 10)
    assert r.control == pytest.approx(112 / 118 - 1)
    cost = 1.001 ** ((date.fromisoformat(D[20]) - date.fromisoformat(D[10])).days)
    expected = 140 / 120 - 120 / 110 + sum(1 / i for i in range(110, 120))
    assert m.carry(D, spot, fut, ZERO)[0].target == pytest.approx(expected)
    assert expected - (cost - 1) < r.target < expected
    for k in (0, 10, 15):
        bad = fut | {D[k]: fut[D[k]] | {"swaprate": None}}
        assert D[9] not in [v.day for v in m.carry(D, spot, bad, ZERO)]
    assert D[9] not in [v.day for v in m.carry(D, spot | {D[12]: None}, fut, ZERO)]
    assert m.decision(0.05, 0.01, 0.04, [1, 1, 1]) == "diagnostic_pass"
    assert m.decision(0.05, 0.01, 0.04, [1, 1, 0]) == "diagnostic_fail"


def test_events():
    bars = {(d, s): (100, 100, 100) for d in D[:3] for s in N}
    bars[D[0], "A"] = (100, 100, 98)
    bars[D[0], "K"] = (70, 100, 98)
    bars[D[0], "L"] = (100, 100, 98)
    bars[D[1], "A"] = (110, 154, 154)
    bars[D[1], "B"] = bars[D[1], "C"] = (100, 100, 98)
    bars[D[2], "B"] = bars[D[2], "C"] = (100, 110, 110)
    result = m.events(D[:3], dict.fromkeys(D, N), bars, {(D[1], "L")})
    assert result["dates"] == 2 and result["obs"] == 3
    assert result["mean_excess"] == pytest.approx((0.36 + 0.1 * 9 / 11) / 2)
    assert result["annual"]["2024"]["obs"] == 3
    assert (
        result["future_filter_audit"]["total"]
        == result["future_filter_audit"]["annual"]["2024"]
        == 1
    )
    e = result["session_decomposition"]["events"]
    assert e["evening_ret"] == pytest.approx(-0.02)
    assert e["overnight_gap"] == pytest.approx((310 / 98 - 3) / 3)
    assert e["intraday_ret"] == pytest.approx(0.2)
    assert e["close_to_open_total"] == pytest.approx(0.1 / 3)
    assert e["eve_to_next_close"] == pytest.approx((374 / 98 - 3) / 3)
    assert m.event_status(0.0015, 0.0001, 0.001, [1, 1, 1, 0]) == "diagnostic_pass"
    assert m.event_status(0.00149, 0.0001, 0.001, [1, 1, 1, 0]) == "diagnostic_fail"
    assert m.event_status(0.002, 0.0001, None, [1] * 4) == "diagnostic_fail"


def synthetic_files(tmp_path, monkeypatch, data):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "data/processed"
    root.mkdir(parents=True)
    for name, frame in data.items():
        if name == "indices_daily":
            frame = pl.concat(
                [frame, frame.head(1).with_columns(pl.lit("2025-12-31").alias("tradedate"))]
            )
        frame.write_parquet(root / f"{name}.parquet")
    bars = root / "bars_1m/2024/test.parquet"
    bars.parent.mkdir(parents=True)
    pl.DataFrame(
        [
            dict(
                ts_utc=datetime.fromisoformat(d + "T" + t + "+03:00"),
                secid=s,
                volume_shares=1,
                is_synthesized=False,
                open=100.0,
                close=97.0 if s == "A" and t == "19:00" else 100.0,
            )
            for d in D
            for s in N
            for t in ("10:00", "19:00")
        ]
    ).write_parquet(bars)
    manifest = root.parent / "manifest.json"
    files = [
        dict(
            path=p.relative_to(tmp_path).as_posix(),
            sha256=hashlib.sha256(p.read_bytes()).hexdigest(),
            commands=["synthetic"],
        )
        for p in root.rglob("*.parquet")
    ]
    manifest.write_text(
        json.dumps(dict(version=1, start="2021-01-01", end="2025-12-30", files=files))
    )
    actions = tmp_path / "configs/equity_action_evidence.json"
    actions.parent.mkdir()
    actions.write_text('{"splits":[]}')
    pins = (m.digest(manifest), m.digest(actions))
    return pins, bars


def test_report(tmp_path, monkeypatch):
    pins, bars = synthetic_files(tmp_path, monkeypatch, inputs())
    run = "rb-20000101-synthetic"
    for wrong in [(pins[0], "bad"), ("bad", pins[1])]:
        monkeypatch.setattr(m, "PINS", wrong)
        with pytest.raises(ValueError, match="pin"):
            m.main([run])
    monkeypatch.setattr(m, "PINS", pins)
    monkeypatch.setattr(m, "EXPECTED_DAYS", len(D))
    m.main([run])
    report = json.loads((tmp_path / "artifacts/runs" / run / "report.json").read_bytes())
    assert report["gross_only"] is report["no_trading_permission"] is True
    a, b, c, d = [report["results"][f"H-0{k}"] for k in range(52, 56)]
    assert [v["horizon"] for v in (a, b, c, d)] == [20, 20, 10, 1]
    assert all(v["evaluated"] is True and v["seed"] == 52 for v in (a, b, c, d))
    assert snapshot(tmp_path)[1:] == (1, 4)
    assert a["bond_premia"]["2024"]["RGBITR"]["N"] == len(D) - 21
    assert a["bond_premia"]["2024"]["RUCBTRNS"]["MCFTR"]["N"] == len(D) - 21
    track = a["etf_tracking"]["2024"]["SBMX"]
    assert track["N"] == len(D) - 1 and track["cumulative"] == pytest.approx(0.54)
    assert b["h031_corr"]["N"] == len(D) - 19
    assert b["limitations"] == ["third_thursday_expiry_fallback", "uncertified_expiry_publication"]
    assert len(c["carry_diagnostics"]) == 3
    for x in c["carry_diagnostics"].values():
        assert x["N"] == x["N_pos"] == len(D) - 20
        assert x["mean"] == pytest.approx(x["spot_minus_fut"] + x["funding_sum"] - x["rusfar_cost"])
    assert d["dates"] == len(D) - 1 and d["mean_excess_ci"] == [0.0, 0.0]
    with pytest.raises(ValueError, match="reused"):
        m.main([run])
    evidence = tmp_path / "experiments/trial-evidence.json"
    evidence.parent.mkdir()
    evidence.write_text(json.dumps([{"run_id": "rb-20000101-archived"}]))
    with pytest.raises(ValueError, match="reused"):
        m.main(["rb-20000101-archived"])
    with pytest.raises(ValueError, match="Invalid"):
        m.main(["../escape"])
    bars.write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="SHA-256"):
        m.load(tmp_path)


def test_sensitivity(monkeypatch):
    monkeypatch.setattr(m, "EXPECTED_DAYS", len(D))
    values = []
    for level in (1, 2):
        data = inputs()
        mask = pl.col("tradedate") == D[25]
        for table, col in [
            ("macro_rates_zcyc_daily", "value"),
            ("forts_daily", "close"),
            ("forts_perpetual_daily", "swaprate"),
        ]:
            data[table] = data[table].with_columns(
                pl.when(mask).then(pl.col(col) * level).otherwise(pl.col(col)).alias(col)
            )
        bars = {(d, s): (100.0, 100.0, 98.0 if s == "A" else 100.0) for d in D[:8] for s in N}
        bars[D[1], "A"] = (100.0, 100.0 * level, 98.0)
        result = m.evaluate(data, bars, set())
        out = [result[k]["rank_ic"] for k in ("H-052", "H-053", "H-054")] + [
            result["H-055"]["mean_excess"]
        ]
        print("synthetic level", level, "IC52/53/54 and mean55", out)
        values.append(out)
    assert all(a is not None and b is not None and a != b for a, b in zip(*values, strict=True))


def test_calendar_and_controls():
    days = ["2022-03-28", "2022-03-29"]
    bars = {(d, s): (100, 100, 100) for d in days for s in N[:10]}
    bars[days[0], "A"] = (100, 98, 98)
    bars[days[1], "A"] = (100, 110, None)
    bars[days[0], "B"] = (100, 100, 98.5)
    result = m.events(days, dict.fromkeys(days, N), bars, set())
    assert result["control_mean_excess"] == pytest.approx(0.09)
    assert result["mean_excess"] == pytest.approx(-0.01)
    assert result["status"] == "diagnostic_fail"
    assert m.events(days, dict.fromkeys(days, N), bars, {(days[1], "A")})["dates"] == 0
    assert m.event_status(0.002, 0.001, 0.002, [1] * 4) == "diagnostic_fail"
    assert m.event_status(0.002, 0, 0.001, [1] * 4) == "diagnostic_fail"
    assert m.event_status(0.002, 0.001, 0.001, [1, 1, None, 0]) == "diagnostic_fail"
    assert m.decision(0.05, 0.01, 0.04, [1, 1, 1, None]) == "diagnostic_pass"
    assert m.decision(0.05, 0.01, 0.05, [1] * 4) == "diagnostic_fail"
    assert m.decision(0.049, 0.01, 0.04, [1] * 4) == "diagnostic_fail"
    assert m.decision(0.05, 0, 0.04, [1] * 4) == "diagnostic_fail"


def test_rates_and_tracking_gaps():
    p = {d: 100 + i for i, d in enumerate(D)}
    rates = dict.fromkeys(ZERO, 0.365)
    target = m.forward(D, p, rates, dict.fromkeys(D, 1.0))[0].target
    assert target == pytest.approx(141 / 121 - (1.001**16 * 1.003**4))
    prices = dict.fromkeys([*m.TRACK, *m.TRACK.values()], p)
    prices["SBMX"] = p | {D[3]: None}
    result = m.tracking(D, prices)["2024"]["SBMX"]
    assert result["N"] == len(D) - 3 and result["mean"] == result["cumulative"] == 0
    assert result["pearson"] == pytest.approx(1)
    assert (
        m.slope(
            pl.DataFrame(dict(series=["ZCYC"], tenor_years=[10.0], value=[5.0], tradedate=[D[0]]))
        )
        == {}
    )


def test_mix_late_reference():
    data = inputs()
    contracts = data["forts_contracts"].with_columns(pl.lit(D[1]).alias("first_observed"))
    spread = m.spreads(D, data["forts_daily"], contracts, dict.fromkeys(D, 100.0), ZERO)
    assert D[0] not in spread and D[1] in spread
    fallback = contracts.with_columns(pl.lit(None).alias("expiry_date"))
    resolved = m.spreads(D, data["forts_daily"], fallback, dict.fromkeys(D, 100.0), ZERO)
    assert D[0] not in resolved and D[1] in resolved
    unknown = fallback.with_columns(pl.lit(None).alias("first_observed"))
    assert not m.spreads(D, data["forts_daily"], unknown, dict.fromkeys(D, 100.0), ZERO)


def quote_mix(symbol, day, p, expiry):
    quote = dict(secid=symbol, assetcode="MIX", tradedate=day, close=p)
    ref = dict(secid=symbol, assetcode="MIX", first_observed=day, expiry_date=expiry)
    return quote, ref


def single(day, p, expiry, symbol="MXH4"):
    q, r = quote_mix(symbol, day, p, expiry)
    return m.spreads(
        [day], pl.DataFrame([q]), pl.DataFrame([r]), {day: 3000.0}, {date.fromisoformat(day): 0.12}
    )


def test_mix_parity_and_exclusions():
    d = "2024-01-03"
    rate = 0.12
    start = date.fromisoformat(d)
    p = 300000 * (1 + rate * 30 / 365)
    rows = [quote_mix("MXH4", d, p, start + timedelta(days=30))]
    for symbol in ("MMH4", "MXI", "MXH4MXM4", "MXF4", "MXH40", "XMXH4", "MXH4x"):
        rows.append(quote_mix(symbol, d, 30000.0, start + timedelta(days=10)))
    quotes, refs = zip(*rows, strict=True)
    out = m.spreads([d], pl.DataFrame(quotes), pl.DataFrame(refs), {d: 3000.0}, {start: rate})
    assert out[d] == pytest.approx(0.0, abs=1e-14)
    assert not single(d, p, None, "MMH4")
    assert not single(d, p, None, "MXH4MXM4")


@pytest.mark.parametrize("factor", [0.49999, 2.00001, 10.0, 100.0])
def test_bad_mix_scale(factor):
    with pytest.raises(ValueError, match="^MIX scale mismatch$"):
        single("2024-01-03", 300000 * factor, date(2024, 3, 21))


@pytest.mark.parametrize("factor", [0.5, 1.0, 2.0])
def test_mix_scale_edges(factor):
    d = "2024-01-03"
    assert single(d, 300000 * factor, date(2024, 1, 13))[d] == pytest.approx(
        (factor - 1) * 36.5 - 0.12
    )


@pytest.mark.parametrize(
    ("symbol", "expiry"),
    [
        ("MXM2", "2022-06-16"),
        ("MXU2", "2022-09-15"),
        ("MXZ2", "2022-12-15"),
        ("MXH3", "2023-03-16"),
        ("MXH6", "2026-03-19"),
    ],
)
def test_third_thursday(symbol, expiry):
    expected = date.fromisoformat(expiry)
    d = str(expected - timedelta(days=10)) if symbol != "MXH6" else "2025-12-30"
    k = (expected - date.fromisoformat(d)).days
    assert single(d, 303000.0, None, symbol)[d] == pytest.approx(0.01 * 365 / k - 0.12)
    assert single(d, 303000.0, expected + timedelta(days=1), symbol)[d] == pytest.approx(
        0.01 * 365 / (k + 1) - 0.12
    )
    if k == 10:
        assert not single(str(expected - timedelta(days=9)), 303000.0, None, symbol)


def test_load_mix_boundary(tmp_path, monkeypatch):
    data = inputs()
    rows = [
        quote_mix("MXH6", "2025-12-30", 301000.0, date(2026, 3, 19)),
        quote_mix("MXZ3", "2023-10-12", 301000.0, None),
        quote_mix("MXM6", "2025-12-31", 301000.0, None),
        quote_mix("MMH6", "2025-12-30", 30100.0, date(2026, 3, 19)),
        quote_mix("MXZ5MXH6", "2025-12-01", 50.0, None),
    ]
    quotes, refs = zip(*rows, strict=True)
    data.update(forts_daily=pl.DataFrame(quotes), forts_contracts=pl.DataFrame(refs))
    pins, _ = synthetic_files(tmp_path, monkeypatch, data)
    monkeypatch.setattr(m, "PINS", pins)
    monkeypatch.setattr(m, "evaluate", lambda data, bars, splits: data)
    loaded = m.load(tmp_path)
    assert loaded["forts_daily"]["secid"].to_list() == ["MXH6", "MXZ3"]
    assert loaded["forts_contracts"].select("secid", "expiry_date").rows() == [
        ("MXH6", date(2026, 3, 19)),
        ("MXZ3", None),
    ]
