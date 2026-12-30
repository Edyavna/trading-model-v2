import json
from datetime import date, timedelta
from pathlib import Path

import polars as pl
import pytest

from experiments import h057_core_sbmx_gold_lqdt_stage2 as h
from scripts.sync_registry import snapshot
from trading_model.accounting import AccountingConfig, PortfolioLedger
from trading_model.types import Instrument


def sample():
    return [
        h.Session(
            h.CERT + timedelta(days=i), 10, 5000, 2, 10, 100 + i, 10**8, 10**6, 10**8, 1e9, 5e9
        )
        for i in range(10)
    ]


def test_switch():
    rows = sample()
    flags = {rows[0].day: False, rows[2].day: True, rows[6].day: False}
    result = h.run(rows, flags, h.PATHS[0], 1000000, 0, 0)
    print(result.cashflows, result.fills)
    assert min(x.cash_rub for x in result.equity) >= 0
    assert [(f.secid, f.qty) for _, f, _ in result.fills] == [
        (h.G, 50),
        (h.S, 75000),
        (h.S, -75000),
    ]
    sale = next(t.date() for t, _, k, _ in result.cashflows if k == "lqdt_sale_pending")
    buy = result.fills[1][1]
    assert sale == rows[3].day
    assert buy.ts.date() == rows[4].day
    assert [x["reason"] for x in result.skips] == ["fund_settlement"]
    assert buy.ts.date() == sale + timedelta(days=1)
    assert buy.signal_ts.date() == rows[2].day
    assert any(
        x.ts.date() == sale and x.lqdt_pending_rub == 750000 and x.cash_rub == 0
        for x in result.equity
    )
    assert result.equity[-1].lqdt_rub == 750000
    rows[2] = rows[2]._replace(spot=9)
    changed = h.run(rows, flags, h.PATHS[0], 1000000, 0, 0)
    assert changed.fills[0] == result.fills[0]
    assert changed.fills[1][1].qty <= 75000


def test_drift():
    assert [h.drift(w) for w in (0.1999, 0.2, 0.25, 0.30, 0.3001)] == [
        True,
        False,
        False,
        False,
        True,
    ]
    rows = sample()
    flags = {rows[0].day: True}
    for price, n in [(5000, 1), (7000, 2), (3500, 2)]:
        data = rows[:3] + [r._replace(gold=price) for r in rows[3:]]
        res = h.run(data, flags, h.PATHS[0], 1000000, 0, 0)
        print(price, res.unresolved, res.counters["rebalances"])
        assert res.counters["rebalances"] == n
        assert res.unresolved[h.S] > 0
        if n == 2:
            assert res.fills[-1][1].ts.date() == rows[4].day


def test_tax():
    ledger = PortfolioLedger(AccountingConfig(), {h.S: Instrument(1)})
    ledger.tax_paid = 120000
    ledger.taxable = 2399900
    ledger.lqdt_basis_rub = 100
    for amount, want in [(0, 0), (100, 13), (200, 28)]:
        ledger.lqdt_rub = 100 + amount
        print(amount, ledger.liquidation_tax_increment(0))
        assert ledger.liquidation_tax_increment(0) == pytest.approx(want)
    assert ledger.liquidation_tax_increment(100) == pytest.approx(43)
    assert ledger.tax_paid == 120000
    rows = sample()
    rows[-1] = rows[-1]._replace(spot=11)
    r = h.summary(h.run(rows, {}, "control_sbmx", 1000000, 0, 0))
    assert r["after_tax"] == pytest.approx(0.1)
    assert r["liquidated_after_tax"] == pytest.approx(0.087)


def test_verdict():
    r = dict(
        after_tax=0.2,
        max_drawdown=0.12,
        sharpe_excess_rusfar=0.751,
        annual=dict.fromkeys(h.YEARS, 0.01),
        certified_2025=0.01,
        margin_calls=0,
        margin_deficit_days=0,
        forced_liquidations=0,
    )
    suite = {name: dict(after_tax=0.19) for name in h.PATHS}
    suite[h.PATHS[0]] = r
    assert h.verdict(suite)[0] == "inconclusive"
    for k, v in [
        ("max_drawdown", 0.12001),
        ("sharpe_excess_rusfar", 0.75),
        ("sharpe_excess_rusfar", None),
        ("certified_2025", 0),
        ("margin_calls", 1),
        ("margin_deficit_days", 1),
        ("forced_liquidations", 1),
    ] + [("annual", dict(r["annual"], **{y: 0})) for y in h.YEARS]:
        assert h.verdict({**suite, h.PATHS[0]: dict(r, **{k: v})})[0] == "stage2_fail"
    for control in ("control_lqdt", "control_sbmx", "ablation_static_75_25"):
        assert h.verdict({**suite, control: dict(after_tax=0.2)})[0] == "stage2_fail"


def test_report(tmp_path, monkeypatch):
    assert h.PINS == tuple(h.digest(Path(p)) for p in h.INPUTS)
    monkeypatch.chdir(tmp_path)
    for p in h.INPUTS:
        Path(p).parent.mkdir(exist_ok=True)
        Path(p).write_text("{}")
    with pytest.raises(ValueError, match="pin"):
        h.load(tmp_path)
    data = Path("data/processed")
    data.mkdir()
    files = []
    rows = sample()
    for name, codes in h.TABLES.items():
        path = data / (name + ".parquet")
        files.append(dict(path=path.as_posix()))
        frame = [
            dict(
                secid=t,
                tradedate=str(r.day),
                close={h.S: r.spot, h.G: r.gold, "LQDT": r.fund, "MCFTR": r.index}.get(t, 10),
                open=100,
                volume=10**8,
                value=10**9,
                volrur=5e8,
                numtrades=100,
            )
            for t in codes
            for r in rows
        ]
        if name == "futoi_daily":
            frame = [dict(ticker="MX", trade_session_date=str(h.CERT))]
        pl.DataFrame(frame[::-1]).write_parquet(path)
    Path(h.INPUTS[0]).write_text(json.dumps(dict(files=files)))
    monkeypatch.setattr(h, "PINS", tuple(h.digest(Path(p)) for p in h.INPUTS))
    calls = []
    monkeypatch.setattr(h, "verify", calls.append)
    monkeypatch.setattr(h, "FILE_COUNT", len(files))
    monkeypatch.setattr(h, "START", h.CERT)
    monkeypatch.setattr(h, "END", rows[-1].day)
    monkeypatch.setattr(h, "COUNT", len(rows))
    monkeypatch.setattr(h, "signals", lambda calendar, positions: ({h.CERT: True}, {}))
    run = "h057-20251230-synthetic"
    h.main([run])
    assert calls == [tmp_path]
    payload = json.loads(Path(f"artifacts/runs/{run}/report.json").read_bytes())
    r = payload["results"]["H-057"]
    assert r["evaluated"] is True and r["horizon"] == 1 and r["no_trading_permission"] is True
    assert snapshot(tmp_path)[1:] == (1, 1)
    assert r["limitations"] == ["uncertified_publication_timing", "cets_3ndfl_manual_tax"]
    assert not any(x["reason"] == "capacity" for x in r["scenarios"]["base"][h.PATHS[0]]["skips"])
    gold_path = data / "gldrub_daily.parquet"
    for turnover, expected in [(5e8, 50), (5e6, 20)]:
        pl.read_parquet(gold_path).with_columns(pl.lit(turnover).alias("volrur")).write_parquet(
            gold_path
        )
        loaded, flags, _, _ = h.load(tmp_path)
        assert loaded[0].gv == 10**8
        actual = h.run(loaded[:2], flags, h.PATHS[0], 1000000, 0, 0)
        print("100 trades", turnover, actual.unresolved)
        assert actual.unresolved[h.G] == expected
    for label in ("scenarios", "diagnostic_100000"):
        for case in ("base", "stress"):
            assert set(r[label][case]) == set(h.PATHS)
    base = r["scenarios"]["base"][h.PATHS[0]]
    stress = r["scenarios"]["stress"][h.PATHS[0]]
    print(base, stress)
    assert base["commission_rub"] < stress["commission_rub"]
    assert base["after_tax"] > stress["after_tax"]
    check_sbmx_turnover(tmp_path)
    assert r["status"] == "stage2_fail"
    with pytest.raises(ValueError, match="reused"):
        h.main([run])


def test_mx_and_capacity(monkeypatch):
    calendar = [h.CERT + timedelta(days=i) for i in range(-65, 10)]
    monkeypatch.setattr(h, "START", h.CERT)
    rows = sample()
    for change in (-1, 1):
        inputs = [
            dict(
                ticker="MX",
                trade_session_date=str(d),
                tradedate=str(d),
                clgroup=group,
                tradetime="18:00:00",
                systime=str(d) + " 19:00:00",
                pos=change * i,
                pos_long=100,
            )
            for i, d in enumerate(calendar)
            for group in ("YUR", "FIZ")
        ]
        flags, details = h.signals(calendar, reversed(inputs))
        assert flags == {h.CERT: change > 0}
        assert details[str(h.CERT)]["signal_day"] == str(h.CERT - timedelta(days=1))
        res = h.run(rows, flags, h.PATHS[0], 1000000, 0, 0)
        print(change, res.unresolved)
        assert res.unresolved.get(h.S, 0) == (75000 if change > 0 else 0)
    for field in ("sv", "gv"):
        thin = rows.copy()
        thin[1] = rows[1]._replace(**{field: 0})
        r = h.run(thin, flags, h.PATHS[0], 1000000, 0, 0)
        print(field, r.skips, r.unresolved)
        assert r.skips[0]["reason"] == "capacity"
        assert r.fills[0][1].ts.date() > rows[1].day
        assert r.unresolved[h.S] == 75000
    with pytest.raises(ValueError, match="certification"):
        h.signals(calendar, [])


def test_benchmarks_and_fund():
    rows = sample()
    first = h.evaluate(rows, {h.CERT: True}, {}, 100)
    altered = [
        r._replace(rate=20, fund=2.2 if i >= 4 else 2, index=120 if i == 9 else r.index)
        for i, r in enumerate(rows)
    ]
    second = h.evaluate(altered, {h.CERT: True}, {}, 100)
    for key in ("RUSFAR", "RUSFAR_taxed", "MCFTR"):
        print(key, first["benchmarks"][key], second["benchmarks"][key])
        assert first["benchmarks"][key] < second["benchmarks"][key]
    a, b = [r["scenarios"]["base"]["control_lqdt"] for r in (first, second)]
    print(a["after_tax"], b["after_tax"])
    assert b["after_tax"] > a["after_tax"]
    assert b["liquidated_after_tax"] < b["after_tax"]
    zero = h.run([r._replace(lv=0) for r in rows], {}, "control_lqdt", 1000000, 0, 0)
    assert zero.equity[-1].lqdt_units == 0
    assert h.summary(zero)["after_tax"] == 0


def test_year_and_certified():
    rows = sample()
    dates = [date(2024, 12, 30), date(2024, 12, 31), date(2025, 1, 3), date(2025, 7, 23), h.CERT]
    rows = [
        r._replace(day=d, spot=p)
        for r, d, p in zip(rows[:5], dates, [10, 10, 11, 12, 13], strict=True)
    ]
    out = h.summary(h.run(rows, {}, "control_sbmx", 1000000, 0, 0))
    print(out["annual"], out["certified_2025"])
    assert out["annual"] == pytest.approx({"2024": 0, "2025": 0.3})
    assert out["certified_2025"] == pytest.approx(13 / 12 - 1)


def test_control_retries_unfilled_entry():
    rows = sample()
    rows[1] = rows[1]._replace(sv=0)
    res = h.run(rows, {}, "control_sbmx", 1000000, 0, 0)
    print(res.skips, res.unresolved)
    assert res.unresolved[h.S] == 100000
    assert res.fills[0][1].signal_ts.date() == h.CERT


def test_drift_in_risk_off_partial_lqdt():
    rows = sample()
    rows[3:] = [r._replace(gold=3700) for r in rows[3:]]
    result = h.run(rows, {h.CERT: False}, h.PATHS[0], 1000000, 0, 0)
    sales = [(t.date(), amount) for t, _, k, amount in result.cashflows if k == "lqdt_sale_pending"]
    print(sales, result.unresolved)
    assert sales == [(rows[4].day, 50506)]
    assert result.equity[-1].lqdt_units > 375000 / 2
    assert result.fills[-1][1].ts.date() == rows[5].day
    assert result.unresolved[h.G] == 63
    assert min(x.cash_rub for x in result.equity) >= 0


def test_partial_capacity_multiday_and_no_lqdt_sweep():
    rows = [r._replace(sv=2000000, value=2e7) for r in sample()]
    res = h.run(rows, {}, "control_sbmx", 1000000, 0, 0)
    fills = [f for _, f, _ in res.fills]
    print(res.skips, fills)
    assert [f.notional for f in fills] == [400000, 400000, 200000]
    assert [f.ts.date() for f in fills] == [r.day for r in rows[1:4]]
    assert all(f.signal_ts.date() == h.CERT and f.notional <= 400000 for f in fills)
    assert [s["amount_rub"] for s in res.skips if s["reason"] == "capacity"] == [600000, 200000]
    assert res.counters["lqdt_fees_rub"] == 0 and res.counters["fund_turnover"] == 0


def test_capacity_retry_keeps_cash_out_of_lqdt():
    rows = sample()[:3]
    rows[1] = rows[1]._replace(sv=0)
    res = h.run(rows, {}, "control_sbmx", 1000000, 4, 8)
    print(res.cashflows, res.skips)
    assert res.counters["lqdt_fees_rub"] == 0 and res.counters["fund_turnover"] == 0
    assert res.fills[0][1].ts.date() == rows[2].day


def test_cash_limit_no_float_abort():
    rows = sample()[:3]
    rows[1:] = [r._replace(spot=11.3) for r in rows[1:]]
    assert 1017 / 11.3 == 90 and 90 * 11.3 > 1017
    res = h.run(rows, {}, "control_sbmx", 1017, 0, 0)
    print(res.skips, res.unresolved)
    assert res.unresolved[h.S] == 89
    assert [s["reason"] for s in res.skips] == ["cash_limit"]
    assert min(x.cash_rub for x in res.equity) >= 0


def test_gold_uses_volrur():
    rows = sample()[:2]
    for turnover, qty in [(5e8, 50), (5e6, 20)]:
        data = [r._replace(gv=100000, volrur=turnover) for r in rows]
        result = h.run(data, {}, h.PATHS[2], 1000000, 0, 0)
        print(turnover, result.unresolved, result.skips)
        assert result.unresolved[h.G] == qty
        assert bool(result.skips) == (qty < 50)
    data = [r._replace(value=1e7) for r in rows]
    assert h.run(data, {}, "control_sbmx", 1000000, 0, 0).unresolved[h.S] == 20000


def test_partial_gold_keeps_signal():
    rows = [r._replace(volrur=5e6) for r in sample()]
    res = h.run(rows, {}, h.PATHS[2], 1000000, 0, 0)
    buys = [f for _, f, _ in res.fills if f.secid == h.G]
    print([(f.signal_ts, f.ts, f.qty) for f in buys])
    assert [f.qty for f in buys] == [20, 20, 10]
    assert all(f.signal_ts.date() == h.CERT for f in buys)


def test_second_fund_slice_after_jump():
    rows = sample()[:8]
    rows[3:5] = [r._replace(gold=3700) for r in rows[3:5]]
    rows[5:] = [r._replace(gold=4100) for r in rows[5:]]
    res = h.run(rows, {h.CERT: False}, h.PATHS[0], 1000000, 0, 0)
    sales = [(t.date(), amount) for t, _, k, amount in res.cashflows if k == "lqdt_sale_pending"]
    print(sales, res.unresolved)
    assert sales == [(rows[4].day, 50506), (rows[6].day, 5460)]
    assert res.fills[-1][1].ts.date() == rows[7].day
    assert res.fills[-1][1].signal_ts.date() == rows[3].day
    assert res.unresolved[h.G] == 63
    assert min(x.cash_rub for x in res.equity) >= 0


def test_partial_sales():
    rows = sample()
    rows[3:] = [r._replace(value=15e6) for r in rows[3:]]
    r = h.run(rows, {h.CERT: True, rows[2].day: False}, h.PATHS[0], 1000000, 0, 0)
    sales = [f for _, f, _ in r.fills if f.qty < 0]
    print([f.qty for f in sales], r.cashflows)
    assert [f.qty for f in sales] == [-30000, -30000, -15000]
    assert all(f.signal_ts.date() == rows[2].day for f in sales)
    assert r.equity[-1].lqdt_rub == 750000
    assert not any(k == "lqdt_buy" and t.date() <= rows[5].day for t, _, k, _ in r.cashflows)


def check_sbmx_turnover(root):
    path = root / "data/processed/bonds_etfs_daily.parquet"
    source = pl.read_parquet(path)
    for value, expected in [(1e7, 20000), (5e7, 100000)]:
        source.with_columns(pl.lit(value).alias("value")).write_parquet(path)
        loaded, flags, _, _ = h.load(root)
        assert all((r.spot, r.sv) == (10, 10**8) for r in loaded)
        result = h.run(loaded[:2], flags, "control_sbmx", 1000000, 0, 0)
        print("SBMX Parquet", value, loaded[1].spot, loaded[1].sv, result.unresolved)
        assert result.unresolved[h.S] == expected
