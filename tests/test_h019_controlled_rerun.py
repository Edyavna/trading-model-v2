import json
from datetime import date, datetime, time, timedelta

import numpy as np
import pytest

from experiments.h019_controlled_rerun import attribution, evaluate, intervals, prepare
from scripts.sync_registry import snapshot
from trading_model.data_view import Dataset, OpeningPlan, opening_schedule
from trading_model.metrics import paired_bootstrap_interval
from trading_model.types import MOSCOW, Bar, Dividend, LotChange, Universe

D = date(2022, 12, 1)


def stamp(day, hour):
    return datetime.combine(day, time(hour), MOSCOW)


def series():
    days = [D + timedelta(days=i) for i in range(40)]
    ticks = tuple("ABCDEF")

    def bars(day, h):
        return tuple(
            Bar(t, stamp(day, h), stamp(day, h) + timedelta(minutes=1), 100, 100, 100, 100, 1, 100)
            for t in ticks
        )

    signal = D - timedelta(days=1)
    plan = OpeningPlan(
        stamp(signal, 23), D, tuple(reversed(ticks)), {t: (100, 1e9) for t in ticks}, bars(D, 10)
    )
    return Dataset(
        tuple(b for day in days for b in bars(day, 19)),
        (Universe(signal, stamp(signal, 0), ticks),),
        ((signal, 0.10),),
        (Dividend("F", days[1], None, 1, days[1]),),
        business_days=tuple(day for day in days if day.weekday() < 5),
        equity_lot_required=ticks,
        lot_changes=tuple(
            LotChange(t, "TQBR", signal, stamp(signal, 0), 1, "synthetic") for t in ticks
        ),
        openings=(plan,),
    )


def test_calendar_rank_lookback_and_no_future():
    days = [D + timedelta(days=i) for i in range(915)]
    assert opening_schedule(days, days[61]) == days[61::10]
    assert len(opening_schedule(days, days[61])) == 86
    prices = {(t, days[i]): v for t in "BA" for i, v in [(0, 100), (60, 110), (61, 120)]}
    assert prepare(prices, days, 61, "BA") == ("A", "B")
    prices["B", days[61]] = 900
    assert prepare(prices, days, 61, "BA") == ("A", "B")
    prices["B", days[60]] = 120
    assert prepare(prices, days, 61, "BA") == ("B", "A")
    assert prepare({}, days, 61, "BA") == ()


def test_paired_bootstrap_and_attribution():
    a, b = np.arange(6) / 100, np.zeros(6)
    assert intervals(a, b) == {
        str(k): paired_bootstrap_interval(a, b, block=k, seed=19, repetitions=10000)
        for k in (20, 10, 40)
    }
    assert attribution(
        [D, date(2023, 1, 1), date(2024, 1, 1)], [0.1, -0.8, 0.1], [0.0, 0.0, 0.0]
    ) == pytest.approx(0.21)


def test_one_trial_four_paths_and_lag(tmp_path):
    ds = series()
    report = evaluate(ds, {b.start.date(): (100, 100) for b in ds.bars}, "synthetic")
    assert set(report["scenarios"]) == {
        "base_candidate",
        "base_control",
        "stress_candidate",
        "stress_control",
    }
    base = report["scenarios"]["base_candidate"]
    assert len(base["fills"]) == 2
    assert len(report["scenarios"]["base_control"]["fills"]) == 6
    assert base["fills"][0]["price"] == pytest.approx(100.08)
    assert report["scenarios"]["stress_candidate"]["fills"][0]["price"] == pytest.approx(100.16)
    assert base["fills"][0]["commission"] == pytest.approx(base["fills"][0]["notional"] * 0.0004)
    assert base["counters"]["dividend_cash_rub"] > 0
    assert base["counters"]["dividend_receivable_rub"] == 0
    work = [d for d in ds.business_days if d > D + timedelta(days=1)]
    assert [row["day"] for row in base["daily"] if row["dividend_receivable_rub"] > 0][-1] == str(
        work[25] - timedelta(days=1)
    )
    assert report["benchmarks"]["rusfar_age_days"][-1] == 40
    assert report["benchmarks"]["mcftr_open_equals_close"]
    import polars as pl

    from experiments.h019_controlled_rerun import write_report

    write_report(report, tmp_path)
    assert json.loads((tmp_path / "report.json").read_text()) == report
    recorded = pl.read_parquet(tmp_path / "fills.parquet")
    assert set(recorded["scenario"]) == set(report["scenarios"])
    assert recorded.height == sum(len(s["fills"]) for s in report["scenarios"].values())
    assert snapshot(tmp_path)[2] == 0
    folder = tmp_path / "artifacts" / "runs" / report["run_id"]
    folder.mkdir(parents=True)
    write_report(report, folder)
    print("synthetic snapshot", snapshot(tmp_path))
    assert snapshot(tmp_path)[2] == 1


def test_production_days_and_lag_over_weekend():
    from trading_model.data_view import opening_business_days

    calendar = set(opening_business_days())
    assert date(2024, 4, 27) in calendar
    assert date(2024, 4, 29) not in calendar
    assert date(2025, 1, 3) not in calendar
    assert date(2025, 11, 1) in calendar
    assert date(2025, 11, 3) not in calendar


def test_sparse_loader(monkeypatch):
    from types import SimpleNamespace

    import polars as pl

    import trading_model.data_view as view

    start = date(2022, 8, 26)
    days = [start + timedelta(days=i) for i in range(-61, 853)] + [date(2025, 12, 30)]
    ticks = [f"A{i}" for i in range(40)]
    dates = list(map(str, days))
    tables = {
        name: pl.DataFrame(
            dict(
                secid=[ticker] * len(days),
                tradedate=dates,
                open=[500.0] * len(days),
                close=[100.0] * len(days),
                value=list(range(len(days))),
            )
        ).lazy()
        for name, ticker in [
            ("indices_daily", "MCFTR"),
            ("stocks_daily", "A0"),
            ("stocks_daily_adjusted", "A0"),
            ("risk_free_daily", "RUSFAR"),
        ]
    }
    monkeypatch.setattr(view, "_safe_parquet", lambda p: tables[p.stem])
    monkeypatch.setattr(view, "read_lots", lambda: tuple(SimpleNamespace(secid=t) for t in ticks))
    monkeypatch.setattr(
        view, "_dev_universes", lambda *_: (Universe(days[0], stamp(days[0], 0), tuple(ticks)),)
    )
    monkeypatch.setattr(view, "_opening_quotes", lambda ds, *_: {d: [] for d in ds})
    monkeypatch.setattr(view, "dev_lots", lambda *_: ())
    monkeypatch.setattr(view, "load_dev_dividends", lambda *_: ())
    data, bench = view.load_opening_dev(prepare)
    assert len(bench) == len(data.bars) == 854 and len(data.openings) == 86
    assert data.openings[0].prior["A0"] == (100, 60)
    assert data.openings[0].ranking == ("A0",)
    assert data.ticker_transfer[:3] == ("TCSG", "T", date(2024, 11, 28))
    assert data.ticker_transfer[3].date() == date(2024, 11, 15)


def test_report_uses_prior_rate_at_interval_start_and_checks_archive():
    from dataclasses import replace

    ds = series()
    ds = replace(ds, rates=ds.rates + ((D, 0.5),))
    index = {b.start.date(): (100, 100) for b in ds.bars}
    result = evaluate(ds, index, "synthetic")
    second = result["scenarios"]["base_candidate"]["daily"][1]
    assert second["benchmark"] == pytest.approx(1e6 * 1.1 ** (1 / 365))
    assert result["benchmarks"]["rusfar"] == pytest.approx(1.1 ** (1 / 365) * 1.5 ** (38 / 365) - 1)
    with pytest.raises(ValueError, match="archive"):
        evaluate(replace(ds, opening_audit=({"valid": False},)), index, "synthetic")


def test_lag_does_not_release_on_weekend():
    from dataclasses import replace

    ds = series()
    div = Dividend("F", D + timedelta(days=1), None, 1, D + timedelta(days=1))
    # Make the 25th business day Friday; Saturday and Sunday are trading sessions here.
    days = tuple(d for d in ds.business_days if d > div.record_date)
    assert days[24].weekday() == 4
    result = evaluate(
        replace(ds, dividends=(div,)), {b.start.date(): (100, 100) for b in ds.bars}, "synthetic"
    )
    rows = result["scenarios"]["base_candidate"]["daily"]
    assert rows[(days[24] - D).days + 2]["dividend_receivable_rub"] > 0
    assert rows[(days[25] - D).days]["dividend_receivable_rub"] == 0


def test_prefix_excludes_future_archive_failure_and_unpublished_switch():
    from dataclasses import replace

    ds = series()
    known = stamp(D + timedelta(days=12), 0)
    future = stamp(D + timedelta(days=14), 10)
    event = ("A", "B", D + timedelta(days=20), known)
    ds = replace(
        ds,
        ticker_transfer=event,
        opening_audit=({"observed_at": future.isoformat(), "valid": False, "ex_div_amount": 902},),
    )
    early = ds.slice_until(stamp(D + timedelta(days=10), 23))
    assert not early.opening_audit and early.ticker_transfer is None
    assert ds.slice_until(known).ticker_transfer == event
    assert not ds.slice_until(future - timedelta(seconds=1)).opening_audit
    assert ds.slice_until(future).opening_audit == ds.opening_audit
    assert (
        evaluate(early, {b.start.date(): (1, 1) for b in early.bars}, "synthetic")["opening_audit"]
        == []
    )


def test_four_strict_decision_boundaries():
    from experiments.h019_controlled_rerun import decision_status

    assert decision_status(0.1, 0.1, 0.1, 0.1) == "require_forward_protocol"
    assert decision_status(0.1, None, 0.1, 0.1) == "inconclusive"
    for i in range(4):
        for value in (0.0, -0.1):
            values = [0.1] * 4
            values[i] = value
            assert decision_status(*values) == ("stop" if i == 0 else "inconclusive")
