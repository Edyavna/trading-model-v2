"""Synthetic-only integration of paired close orders."""

import json
from datetime import date

import polars as pl
import pytest

from experiments import h056_sbmx_imoexf_carry_stage2 as h
from scripts.sync_registry import snapshot
from trading_model.metrics import daily_rows


def sample(
    swap=1.0, settle=1100.0, fund=10.0, spot=110.0, rate=10.0, index=110.0, volume=100000000
):
    return [
        h.Session(
            date.fromisoformat(d),
            100 if i < 2 else spot,
            1000 if i < 2 else settle,
            swap if i == 3 else -1.0 if i == 4 else 0.0,
            10 if i < 2 else fund,
            rate if i != 2 else None,
            100 if i < 2 else index,
            volume,
            volume // 2,
            volume // 4,
        )
        for i, d in enumerate(
            ["2023-12-26", "2023-12-27", "2023-12-28", "2023-12-29", "2024-12-30", "2025-01-03"]
        )
    ]


def test_clearing():
    r = h.run_scenario(sample(), 1000000, 0, 0, 0.2, "cash_zero")
    rows = daily_rows(r)
    assert [(f.secid, f.qty) for _, f, _ in r.fills[:2]] == [("IMOEXF", -70), ("SBMX", 7000)]
    assert all(f.signal_ts.date() < f.ts.date() for _, f, _ in r.fills)
    assert rows[2]["equity"] == 1000000
    assert rows[2]["cash_rub"] == 230000
    assert rows[3]["cash_rub"] == 230700
    assert rows[4]["cash_rub"] < rows[3]["cash_rub"]
    assert [v for _, _, k, v in r.cashflows if k == "funding"] == [700, -700]
    assert sum(v for _, _, k, v in r.cashflows if k == "variation_margin") == -70000
    assert not r.counters.get("margin_calls")
    assert r.counters["interest_rub"] == 0 and not any(x["lqdt_units"] for x in rows)
    assert h.summarize(r)["margin_deficit_days"] == 0


def test_cash_and_deficit():
    r = h.run_scenario(sample(settle=1000, spot=100), 1000000, 4, 8, 0.2, "lqdt")
    assert daily_rows(r)[1]["lqdt_units"] > 0
    assert r.counters["lqdt_fees_rub"] > 0
    crash = h.summarize(h.run_scenario(sample(settle=1400), 1000000, 4, 8, 0.25, "cash_zero"))
    assert crash["margin_deficit_days"] > 0 and crash["margin_calls"] > 0
    assert crash["forced_liquidations"] > 0
    empty = h.run_scenario(sample(volume=0), 1000000, 4, 8, 0.2, "cash_zero")
    assert empty.skips and not empty.fills


def test_policy():
    assert h.targets(1000000, 103, 1000) == {"SBMX": 6796, "IMOEXF": -70}
    assert not h.trigger(False, 0.05, 0.15, 0.8)
    assert h.trigger(True, 0, 0.3, 0.2)
    assert h.trigger(False, 0.051, 0.3, 0.2)
    assert h.trigger(False, 0, 0.149, 0.2)
    assert h.trigger(False, 0, 0.3, 0.801)
    assert not h.run_scenario(sample()[:1], 1000000, 4, 8, 0.2, "cash_zero").fills


def test_sensitivity():
    ref = h.evaluate(sample())
    for key, value, scenario, field in [
        ("swap", 2, "stress_zero_cash", "funding_total_rub"),
        ("fund", 11, "stress_lqdt", "total"),
        ("spot", 111, "control_sbmx_stress", "total"),
        ("settle", 1110, "base_zero_cash", "variation_margin_total_rub"),
        ("rate", 12, "stress_zero_cash", "sharpe_excess_rusfar"),
        ("index", 120, "benchmarks", "MCFTR"),
    ]:

        def read(x, scenario=scenario, field=field):
            return (x["scenarios"] if scenario != "benchmarks" else x)[scenario][field]

        other = h.evaluate(sample(**{key: value}))
        print(key, getattr(sample()[3], key), value, field, read(ref), read(other))
        assert read(ref) != read(other)
    assert (
        ref["scenarios"]["base_zero_cash"]["commission_rub"]
        < ref["scenarios"]["stress_zero_cash"]["commission_rub"]
    )
    assert (
        ref["diagnostic_100000"]["stress_zero_cash"]["turnover_rub"]
        < ref["scenarios"]["stress_zero_cash"]["turnover_rub"]
    )


def test_verdict():
    r = dict(
        after_tax=0.1,
        sharpe_excess_rusfar=1.2,
        max_drawdown=0.05,
        annual={"2024": 0.1, "2025": 0.1},
        margin_calls=0,
        margin_deficit_days=0,
        forced_liquidations=0,
    )
    c = dict(after_tax=0, annual={"2024": 0, "2025": 0})
    assert h.verdict(r, c)[0] == "inconclusive"
    for field, v in dict(
        after_tax=0,
        sharpe_excess_rusfar=1,
        max_drawdown=0.051,
        annual={"2024": 0, "2025": 0.1},
        margin_calls=1,
        margin_deficit_days=1,
        forced_liquidations=1,
    ).items():
        assert h.verdict({**r, field: v}, c)[0] == "stage2_fail"


def test_report(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    run = "carry-20261230-test"
    data = tmp_path / "data/processed"
    data.mkdir(parents=True)
    actions = tmp_path / "configs/equity_action_evidence.json"
    actions.parent.mkdir()
    actions.write_text("{}")
    files = []
    for name, ticker in h.TABLES.items():
        p = data / f"{name}.parquet"
        files.append(dict(path=p.relative_to(tmp_path).as_posix()))
        frame = [
            dict(
                secid=ticker,
                tradedate=str(s.day),
                close=dict(SBMX=s.spot, LQDT=s.fund, RUSFAR=s.rate, MCFTR=s.index, IMOEXF=s.settle)[
                    ticker
                ],
                volume={"IMOEXF": s.fv, "LQDT": s.lv}.get(ticker, s.sv),
                settleprice=s.settle,
                swaprate=s.swap,
            )
            for s in sample()
            if ticker != "RUSFAR" or s.rate is not None
        ]
        pl.DataFrame([dict(frame[0], tradedate="2026-01-01"), *reversed(frame)]).write_parquet(p)
    manifest = data.parent / "manifest.json"
    manifest.write_text(json.dumps(dict(files=files)))
    with pytest.raises(ValueError, match="pin"):
        h.main([run])
    monkeypatch.setattr(h, "PINS", (h.digest(manifest), h.digest(actions)))
    checks = []
    monkeypatch.setattr(h, "verify", checks.append)
    monkeypatch.setattr(h, "FILE_COUNT", 5)
    assert h.load(tmp_path) == sample()
    h.main([run])
    assert checks == [tmp_path, tmp_path]
    payload = json.loads((tmp_path / f"artifacts/runs/{run}/report.json").read_bytes())
    r = payload["results"]["H-056"]
    assert r["evaluated"] is True and r["horizon"] == 1 and r["no_trading_permission"] is True
    assert len(r["scenarios"]) == len(r["diagnostic_100000"]) == 8
    assert snapshot(tmp_path)[1:] == (1, 1)
    with pytest.raises(ValueError, match="reused"):
        h.main([run])


def test_prefix_and_atomicity():
    baseline = sample()
    full = h.run_scenario(baseline, 1000000, 0, 0, 0.2, "cash_zero")
    short = h.run_scenario(baseline[:4], 1000000, 0, 0, 0.2, "cash_zero")
    assert short.equity == full.equity[:4]
    assert len(short.fills) == 2
    assert full.fills[2][1].signal_ts.date() == baseline[4].day
    assert full.fills[2][1].ts.date() == baseline[5].day
    blocked = h.run_scenario([x._replace(sv=0) for x in baseline], 1000000, 0, 0, 0.2, "cash_zero")
    assert not blocked.fills and blocked.skips[0]["secid"] == "SBMX"
    fixed = sample(spot=100, settle=1000)
    for fraction, expected in [(0.2, 16000), (0.25, 12500)]:
        r = h.run_scenario(fixed, 1000000, 0, 0, fraction, "lqdt")
        assert daily_rows(r)[1]["lqdt_units"] == expected
        print("IM", fraction, "fund units", expected)
    for control in ("SBMX", "LQDT"):
        r = h.run_scenario(fixed, 1000000, 0, 0, 0.2, "cash_zero", control)
        assert len(r.fills) == 1 and r.fills[0][1].notional == 1000000
        assert h.summarize(r)["after_tax"] == 0


def test_metrics():
    r = h.run_scenario(sample(spot=100, settle=1000, swap=0)[:4], 1000000, 0, 0, 0.2, "cash_zero")
    m = h.summarize(r)
    assert m["annual"] == {"2023": 0}
    assert (
        m["monthly_positive_ratio"] == m["worst_day"] == m["worst_month"] == m["max_drawdown"] == 0
    )
    assert m["turnover_rub"] == 1400000
    assert m["spread_rub"] == m["commission_rub"] == m["tax_paid_rub"] == 0
    assert m["funding_total_rub"] == m["variation_margin_total_rub"] == 0
    assert m["rebalance_count"] == 1 and not m["skips"]


def test_fund_release():
    rows = sample(spot=100, settle=1000)
    rows[1] = rows[1]._replace(sv=0)
    result = h.run_scenario(rows, 1000000, 4, 8, 0.2, "lqdt")
    daily = daily_rows(result)
    assert result.skips[0]["reason"] == "capacity"
    assert result.skips[1]["reason"] == "cash_or_im"
    assert daily[3]["lqdt_units"] > 0 and not daily[3]["lqdt_pending_rub"]
    assert daily[4]["lqdt_pending_rub"] > 0 and daily[4]["lqdt_units"] == 0
    assert not daily[5]["lqdt_pending_rub"]
    assert [f.ts.date() for _, f, _ in result.fills] == [rows[5].day] * 2


def test_sensitivity_volumes():
    rows = sample(spot=100, settle=1000)

    def measured(series):
        result = h.run_scenario(series, 1000000, 4, 8, 0.2, "lqdt")
        return len(result.fills), daily_rows(result)[1]["lqdt_units"]

    for field in ("sv", "fv", "lv"):
        index = int(field == "lv")
        before = measured(rows)[index]
        after = measured([r._replace(**{field: 0}) for r in rows])[index]
        print(field, getattr(rows[0], field), 0, "units" if index else "fills", before, after)
        assert before > 0 and after == 0
    for commission, spread, im, metric in [
        (0, 8, 0.2, "commission_rub"),
        (4, 0, 0.2, "spread_rub"),
        (4, 8, 0.25, "turnover_rub"),
    ]:
        before = h.summarize(h.run_scenario(rows, 1000000, 4, 8, 0.2, "lqdt"))[metric]
        after = h.summarize(h.run_scenario(rows, 1000000, commission, spread, im, "lqdt"))[metric]
        print((4, 8, 0.2), (commission, spread, im), metric, before, after)
        assert before > after


def test_drawdown_boundary():
    for swap, expected in [(-50, 0.05), (-51, 0.051)]:
        rows = sample(spot=100, settle=1000)[:3]
        rows[2] = rows[2]._replace(swap=swap)
        # 100 contracts on 1,000,000 via a 700-point future.
        rows = [r._replace(settle=700) for r in rows]
        result = h.run_scenario(rows, 1000000, 0, 0, 0.2, "cash_zero")
        assert h.summarize(result)["max_drawdown"] == expected
