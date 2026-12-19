from dataclasses import replace
from datetime import date, timedelta

import pytest
from test_opening_execution import A, B, at, bar, run, sample

from experiments import h027_regime_lqdt as h
from trading_model.types import CashFundQuote


def market(cap=1000000):
    ds = sample()
    return replace(
        ds,
        business_days=tuple(at(i).date() for i in range(7)),
        bars=tuple(bar(t, i, hour=23) for i in range(7) for t in (A, B)),
        openings=tuple(
            replace(
                ds.openings[0],
                day=at(i).date(),
                signal_ts=at(i - 1, 23),
                ranking=(A, B),
                prior={t: (100, 1e9) for t in (A, B)},
                quotes=tuple(bar(t, i, 101 if i == 5 else 100) for t in (A, B)),
            )
            for i in range(7)
        ),
        cash_fund_quotes=tuple(
            CashFundQuote(at(i).date(), 100, cap if i == 3 else 1000000) for i in range(7)
        ),
    )


def execute(ds, flags=(True, False, True)):
    return h.run_path(
        ds,
        False,
        {
            at(i).date(): v
            for i, v in zip((0, 1, 3), flags, strict=True)
            if at(i).date() <= ds.openings[-1].day
        },
    )


def test_settlement():
    fast, slow = execute(market()), execute(market(50000))
    for result, i in ((fast, 4), (slow, 5)):
        print(result.cashflows, [(ts, f.qty) for ts, f, _ in result.fills])
        assert [(ts.date(), f.qty > 0) for ts, f, _ in result.fills] == [
            (at(j).date(), j != 1) for j in (0, 1, i) for _ in range(2)
        ]
        assert result.fills[-1][1].reference == (101 if i == 5 else 100)
        assert result.counters["transition_days"] == i - 3
        assert result.equity[i - 1].lqdt_pending_rub > 0
        assert result.equity[i].lqdt_pending_rub == 0
        assert result.equity[2].cash_rub >= 150000
        assert result.cashflows[0][0].date() == at(2).date()
        assert -result.cashflows[0][-1] == pytest.approx(
            result.equity[2].lqdt_units * 100 * 1.0008 * 1.0004
        )
        assert result.counters["lqdt_fees_rub"] > 0


def test_prefix():
    ds = market(50000)
    full = execute(ds)
    cut = at(3, 23, 59).replace(second=59, microsecond=999999)
    assert len(ds.slice_until(cut).openings) == len(ds.slice_until(cut).cash_fund_quotes) == 4
    for view in (ds.slice_until(cut), ds.corrupt_after(cut)):
        assert all(q.ts <= cut or not q.tradable for q in view.cash_fund_quotes)
        assert all(p.day <= cut.date() or all(q.synthetic for q in p.quotes) for p in view.openings)
        other = execute(view)
        for attr in ("fills", "cashflows", "equity"):

            def prefix(r, attr=attr):
                return [x for x in getattr(r, attr) if (x.ts if attr == "equity" else x[0]) <= cut]

            assert prefix(full) == prefix(other)


def test_controls():
    ds = market()
    off, on = execute(ds, (False,) * 3), execute(ds, (True,) * 3)
    assert not off.fills and off.equity[-1].lqdt_units
    assert on.fills and on.counters["cash_fund_quotes_observed"] == 7
    assert run(ds) == run(replace(ds, cash_fund_quotes=()))
    stress = h.run_path(ds, True, {at(0).date(): False})
    print(off.counters["lqdt_fees_rub"], stress.counters["lqdt_fees_rub"])
    assert stress.counters["lqdt_fees_rub"] > off.counters["lqdt_fees_rub"]


def test_signal():
    days = [date(2022, 3, 28) + timedelta(days=i) for i in range(63)]
    prices = dict.fromkeys(days, 100)
    rates = {days[0]: 0}
    assert not h.regime_signal(days, 61, prices, rates)
    prices[days[60]] = 101
    rates[days[60]] = 1.2
    prices[days[61]] = 1
    assert h.regime_signal(days, 61, prices, rates)
    rates[days[0]] = 1
    assert not h.regime_signal(days, 61, prices, rates)
    with pytest.raises(ValueError):
        h.regime_signal(days, 60, prices, rates)
    with pytest.raises(ValueError):
        h.regime_signal([days[0] - timedelta(days=1), *days], 61, prices, rates)
    assert h.risk_free([days[0], days[3]], rates) == pytest.approx(3 / 365)


def test_decision():
    assert h.decision_status(0, [0, -1], 1, [0, 0], 0.1, 0.2, [1, 1]) == "stop"
    assert h.decision_status(1, [0, 0], 1, [0, 0], 0.1, 0.2, [1, 0]) == "inconclusive"
    assert h.decision_status(1, [0, 0], 1, [0, 0], 0.1, 0.2, [1, 1]) == "require_forward_protocol"
    assert h.bootstrap([0.0] * 80, [0.0] * 80)["20"] == [0, 0]


def test_report(monkeypatch):
    ds = replace(market(), rates=((at(-61).date(), 0.0),))
    benchmark = {at(i).date(): (100, 100) for i in range(-61, 7)}
    days = [at(i).date() for i in range(-61, 854)]
    assert h.opening_schedule(days, days[61], step=21) == days[61::21]
    monkeypatch.setattr(h, "bootstrap", lambda a, b: {"20": None})
    flat = h.evaluate(ds, benchmark)
    benchmark[at(-1).date()] = (100, 101)
    rising = h.evaluate(ds, benchmark)
    for result, mode in ((flat, "control_lqdt"), (rising, "control_equities")):
        for case in ("base", "stress"):
            row = result[case]["candidate"]
            print(case, mode, row["total"], row["shares"])
            assert row == result[case][mode]
            assert sum(row["shares"].values()) == 1
        assert result["MCFTR"] == result["RUSFAR"] == 0
        assert result["status"] == "stop"
    with pytest.raises(ValueError):
        h.run_h027("../bad")


def test_loader(monkeypatch):
    import polars as pl

    from trading_model import data_view as view
    from trading_model.types import Universe

    start = date(2022, 8, 26)
    days = [start + timedelta(days=i) for i in range(-61, 853)] + [date(2025, 12, 30)]
    names = tuple([A] + [f"S{i}" for i in range(39)])

    reverse = False

    def source(path):
        ticker = {"indices_daily": "MCFTR", "risk_free_daily": "RUSFAR"}.get(path.stem, A)
        return pl.DataFrame(
            dict(
                secid=ticker,
                tradedate=list(map(str, days[::-1] if reverse else days)),
                open=100,
                close=0 if ticker == "RUSFAR" else 100,
                value=1000000,
            )
        ).lazy()

    def quotes(batch, codes, boundary, archive):
        out = {}
        for d in batch:
            ts = at(0).replace(year=d.year, month=d.month, day=d.day)
            out[d] = [replace(bar(A, 0), start=ts, end=ts + timedelta(minutes=1))]
            archive[d, A] = (100, 100, 100)
        return out

    monkeypatch.setattr(view, "_safe_parquet", source)
    monkeypatch.setattr(
        view,
        "ticker_switch",
        lambda: dict(
            effective_date="2024-01-01",
            published_date="2023-12-30",
            source="https://www.moex.com/n74886",
        ),
    )
    monkeypatch.setattr(
        view, "_dev_universes", lambda *args: (Universe(days[0], at(-1000), names),)
    )
    for name in (
        "read_lots",
        "dev_lots",
        "load_dev_dividends",
        "_load_dev_splits",
        "opening_business_days",
    ):
        monkeypatch.setattr(view, name, lambda *args: ())
    monkeypatch.setattr(view, "_opening_quotes", quotes)
    monkeypatch.setattr(
        view, "_load_cash_fund", lambda *args: [CashFundQuote(d, 100, 1000000) for d in days]
    )
    monkeypatch.setattr(view, "opening_business_days", lambda: days)
    ds, history = view.load_opening_dev(lambda *args: names, daily_lqdt=True)
    assert len(history) == 915
    assert len(ds.openings) == len(ds.cash_fund_quotes) == 854
    assert all(p.quotes[0].start.date() == p.day for p in ds.openings)
    assert ds.rates[0][1] == 0
    sparse, _ = view.load_opening_dev(lambda *args: names, daily_lqdt=False)
    zero = run(sparse)
    summary, returns = h.trajectory(ds, False, {start: False})
    print(
        "daily_lqdt",
        False,
        len(sparse.openings),
        zero.equity[-1].lqdt_units,
        True,
        len(ds.openings),
        summary["daily"][-1]["lqdt_units"],
    )
    assert len(sparse.openings) == 86 and zero.equity[-1].lqdt_units == 0
    assert summary["daily"][-1]["lqdt_units"] > 0
    assert set(summary["annual"]) == {"2022", "2023", "2024", "2025"}
    assert summary["annual"]["2022"] == pytest.approx(summary["total"])
    assert summary["annual"]["2023"] == 0
    reverse = True
    shuffled, _ = view.load_opening_dev(lambda *args: names, daily_lqdt=True)
    assert h.trajectory(shuffled, False, {start: False})[0] == summary


def test_no_volume():
    result = execute(market(0))
    assert result.equity[3].lqdt_units == result.equity[2].lqdt_units
    assert result.equity[4].lqdt_pending_rub > 0
    assert result.fills[-1][0].date() == at(5).date()


def test_boundaries():
    with pytest.raises(ValueError):
        h.risk_free([at(0).date(), at(1).date()], {at(1).date(): 1.2})
    for stress, dd, lower in [(0, 0.1, [1, 1]), (1, 0.2, [1, 1]), (1, 0.1, []), (1, 0.1, [1])]:
        assert h.decision_status(1, [0, 0], stress, [0, 0], dd, 0.2, lower) == "inconclusive"


@pytest.fixture
def output_dir():
    from pathlib import Path
    from tempfile import TemporaryDirectory

    with TemporaryDirectory(dir=Path.cwd()) as root:
        yield Path(root)


def test_synthetic_cli(output_dir, monkeypatch, capsys):
    import json
    import runpy
    import sys

    from scripts import verify_data_manifest
    from trading_model import data_view

    ds = replace(market(), rates=((at(-61).date(), 0.0),))
    ds = replace(
        ds, bars=tuple(bar(t, i, 105 if i == 6 else 100, hour=23) for i in range(7) for t in (A, B))
    )
    history = {at(i).date(): (100, 100) for i in range(-61, 7)}

    def load(rank_signal, *, daily_lqdt):
        assert daily_lqdt and rank_signal(None, None, None, (B, A)) == (A, B)
        return ds, history

    monkeypatch.setattr(data_view, "load_opening_dev", load)
    monkeypatch.setattr(verify_data_manifest, "verify", lambda root: print("manifest verified"))
    monkeypatch.chdir(output_dir)
    totals = []
    for run_id, price in (("h027-synthetic-flat", 100), ("h027-synthetic-up", 101)):
        history[at(-1).date()] = (100, price)
        monkeypatch.setattr(sys, "argv", [h.__file__, run_id])
        runpy.run_path(h.__file__, run_name="__main__")
        captured = capsys.readouterr()
        assert "manifest verified" in captured.err
        report = json.loads(captured.out)
        file = output_dir / "artifacts" / "runs" / run_id / "report.json"
        assert json.loads(file.read_text("utf8")) == report
        assert report["run_id"] == run_id
        assert report["base"]["candidate"]["shares"]["RISK_ON"] == int(price > 100)
        totals.append(report["base"]["candidate"]["total"])
    print("CLI synthetic", totals)
    assert totals[0] != totals[1]
    assert totals[1] - totals[0] > 0.01


@pytest.mark.parametrize("case", ["idle", "scheduled", "fill", "skip", "price_scale", "stale_mark"])
def test_runner_audit(case, monkeypatch, output_dir):
    import json

    from scripts import verify_data_manifest

    day = at(0 if case == "scheduled" else 4).date()
    anomaly = dict(day=str(day), secid=A, valid=False)
    audit = () if case == "price_scale" else (anomaly, dict(day=str(day), secid=B, valid=True))
    ds = replace(market(), rates=((at(-61).date(), 0.0),), opening_audit=audit)
    history = {at(i).date(): (100, 100) for i in range(-61, 7)}
    monkeypatch.setattr(verify_data_manifest, "verify", lambda root: print("manifest verified"))
    monkeypatch.setattr(h, "load_opening_dev", lambda *a, **kw: (ds, history))
    original = h.run_path
    calls = []

    def path(*args):
        result = original(*args)
        calls.append(1)
        if len(calls) == 6:
            if case == "fill":
                _, fill, pnl = original(ds, True, {at(0).date(): True}).fills[0]
                result.fills.append((at(4), fill, pnl))
            if case in ("skip", "price_scale", "stale_mark"):
                result.skips.append(
                    dict(
                        day=str(day),
                        secid=A,
                        reason="missing_open" if case == "skip" else case,
                        amount_rub=100,
                    )
                )
        return result

    monkeypatch.setattr(h, "run_path", path)
    run_id = "h027-synthetic"
    file = output_dir / run_id / "report.json"
    if case in ("idle", "stale_mark"):
        report = h.run_h027(run_id, output_root=output_dir)
        assert json.loads(file.read_text("utf8"))["opening_audit_anomalies"] == [anomaly]
        assert report["opening_audit_anomalies"] == [anomaly]
        with pytest.raises(FileExistsError):
            h.run_h027(run_id, output_root=output_dir)
    else:
        with pytest.raises(ValueError, match="^Unresolved archive price scale$"):
            h.run_h027(run_id, output_root=output_dir)
        assert not file.exists()
    print(case, file.exists(), len(calls))
    assert len(calls) == 6
