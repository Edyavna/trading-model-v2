from dataclasses import replace
from datetime import date, datetime, time, timedelta

import pytest

from trading_model.accounting import AccountingConfig
from trading_model.allocator import AllocationConfig
from trading_model.data_view import Dataset, OpeningPlan
from trading_model.engine import BacktestEngine, EngineConfig
from trading_model.execution import ExecutionConfig
from trading_model.opening import valid_open
from trading_model.types import MOSCOW, Bar, Dividend, Instrument, LotChange, Split, Universe

DAY = date(2024, 11, 27)
A, B = "A", "B"


def at(i, hour=10, minute=0):
    return datetime.combine(DAY + timedelta(days=i), time(hour, minute), MOSCOW)


def bar(t, i, price=100, hour=10, value=100_000, volume=10):
    ts = at(i, hour)
    return Bar(t, ts, ts + timedelta(minutes=1), price, price, price, price, volume, value)


def event(t, lot=1, baseline=False):
    return LotChange(
        t,
        "TQBR",
        at(-2).date(),
        at(-3),
        lot,
        "synthetic",
        "verified_stationary_baseline" if baseline else "direct_publication",
        "moex_dra_2025" if baseline else None,
    )


def sample(second=(B,), *, prior=100_000, lot=1):
    ticks = (A, B)
    bars = tuple(bar(t, i, 110 if i == 0 and t == A else 100, 19) for i in range(2) for t in ticks)
    plans = tuple(
        OpeningPlan(
            at(i - 1, 23),
            at(i).date(),
            names,
            {t: (110 if i and t == A else 100, prior) for t in ticks},
            (bar(A, i, 110 if i else 100), bar(B, i)),
        )
        for i, names in enumerate(((A,), second))
    )
    return Dataset(
        bars,
        (Universe(at(-2).date(), at(-2), ticks),),
        rates=((at(-2).date(), 0.1),),
        equity_lot_required=ticks,
        lot_changes=(event(A, lot), event(B, baseline=True)),
        openings=plans,
    )


def run(ds, capital=1000, bps=0):
    settings = EngineConfig(
        AccountingConfig(target_aum_rub=capital, apply_income_tax=False, dividend_tax=0),
        ExecutionConfig(commission_bps=bps, fixed_half_spread_bps=0),
        AllocationConfig(max_sector_exposure=1),
    )
    return BacktestEngine(
        settings, {t: Instrument(1) for t in ds.equity_lot_required}
    ).run_openings(ds)


def trades(ds):
    return [(f.secid, f.qty, f.reference) for _, f, _ in run(ds).fills]


def test_dynamic_equity_sales_first_and_tiers():
    result = run(sample())
    assert [(f.secid, f.qty) for _, f, _ in result.fills] == [(A, 10), (A, -10), (B, 11)]
    assert result.counters["lot_tier1_fills"] == 2
    assert result.counters["lot_tier2_fills"] == 1
    assert result.equity[-1].close == 1100
    assert result.counters["interest_rub"] == 0


def test_late_sale_cannot_finance_purchase():
    ds = sample()
    p, q = ds.openings
    late = replace(q, quotes=(bar(A, 1, 110, 11), bar(B, 1)))
    result = run(replace(ds, openings=(p, late)))
    assert not result.unresolved
    assert result.skips[-1]["amount_rub"] == 1100
    assert result.skips[-1]["reason"] == "cash"


def test_open_independent_of_completed_minute_and_previous_turnover_cap():
    ds = sample(second=(), prior=25000)
    p, q = ds.openings
    changed = replace(p.quotes[0], close=900, high=900, volume=1, value_rub=1)
    other = replace(ds, openings=(replace(p, quotes=(changed,)), q))
    print("previous RUB -> first fill", [(v, trades(sample(prior=v))[0]) for v in (25000, 50000)])
    assert trades(ds) == trades(other) == [(A, 5, 100), (A, -4, 110)]
    assert trades(sample(prior=50000))[0] == (A, 10, 100)
    assert run(ds).counters["pending_orders"] == 0
    assert run(ds).skips[0]["amount_rub"] == 500
    assert trades(replace(ds, openings=(replace(p, quotes=(bar(A, 0, 120),)), q)))[0] == (A, 4, 120)
    assert not trades(sample(prior=0))


def test_rounding_affordability_and_empty_selection():
    assert trades(sample(second=(), lot=3)) == [(A, 9, 100), (A, -9, 110)]
    assert run(sample(), bps=4).fills[0][1].qty == 9
    assert not run(sample(second=())).unresolved


def test_missing_sale_and_stale_terminal_mark():
    ds = sample()
    p, q = ds.openings
    out = run(replace(ds, bars=ds.bars[:2] + ds.bars[-1:], openings=(p, replace(q, quotes=()))))
    assert out.unresolved == {A: 10}
    assert out.terminal_positions[A]["price"] == 110
    assert out.counters["stale_marks"] == 1
    assert {row["secid"] for row in out.skips} == {A, B}


def test_pit_blocks_late_publication_and_missing_lot():
    ds = sample()
    late = replace(event(A), known=at(0, 9))
    out = run(replace(ds, lot_changes=(late,)))
    assert not out.fills
    assert out.counters["lot_not_yet_published"] and out.counters["lot_unverified"]


@pytest.mark.parametrize("new,old,qty", [(100, 1, 1000), (1, 5000, 1)])
def test_split_preserves_value(new, old, qty):
    ds = sample(prior=100_000_000)
    split = Split(A, at(1).date(), new, old, known=at(-1))
    out = run(
        replace(
            ds,
            openings=ds.openings[:1],
            splits=(split,),
            bars=ds.bars[:2] + (bar(A, 1, 110 * old / new, 19),),
        ),
        max(10, old) * 100,
    )
    assert out.unresolved == {A: qty}
    assert out.equity[0].close == out.equity[-1].close


def test_ticker_transfer_only_after_publication():
    ds = sample()
    ds = replace(ds, openings=ds.openings[:1], ticker_transfer=(A, B, at(1).date(), at(-1)))
    out = run(ds)
    assert out.unresolved == {B: 10}
    assert out.terminal_positions[B]["unrealized_rub"] == 0
    assert len(out.fills) == 1
    with pytest.raises(ValueError, match="publication"):
        run(replace(ds, ticker_transfer=(A, B, at(1).date(), at(2))))


def test_ex_div_scale_and_pit():
    assert valid_open(945, 1828.2, 902)
    assert not valid_open(945, 1828.2, 0)
    assert not valid_open(9450, 1828.2, 902)
    assert valid_open(125, 100) and not valid_open(125.01, 100)
    ds = sample(second=())
    p, q = ds.openings
    div = Dividend(A, at(1).date(), at(0), 55, at(1).date())
    changed = replace(ds, dividends=(div,), openings=(p, replace(q, quotes=(bar(A, 1, 55),))))
    assert trades(changed)[-1] == (A, -10, 55)
    assert len(trades(replace(changed, dividends=(replace(div, known=None),)))) == 1


def test_first_print_and_offline_dividend_audit():
    import polars as pl

    from trading_model.opening import audit_first_print, opening_quotes

    ts = at(0)
    rows = pl.DataFrame(
        {
            "ts_utc": [ts + timedelta(minutes=i) for i in range(4)],
            "session_date": [DAY] * 4,
            "secid": ["SFIN"] * 4,
            "open": [0.0, 94.5, 99.0, 100.0],
            "volume_shares": [0, 1, 1, 1],
            "session_phase": ["open_auction", "main", "main", "main"],
            "is_synthesized": [False] * 4,
        }
    )
    (q,) = opening_quotes(rows, {("SFIN", DAY): 10})
    assert q.open == 945 and q.start == ts + timedelta(minutes=1)
    assert audit_first_print(q.open, 946, 945, 1828.2, 902)
    assert not audit_first_print(q.open, 946, 94.5, 1828.2, 902)
    assert not audit_first_print(q.open, 9460, 945, 1828.2, 902)


def test_late_split_blocked():
    ds = sample()
    with pytest.raises(ValueError, match="split publication"):
        run(replace(ds, splits=(Split(A, at(1).date(), 100, 1, known=at(2)),)))


def test_next_day_lot_change_requires_decision_time_publication():
    ds = sample()
    change = replace(event(B, 2), effective=at(1).date(), known=at(1, 0))
    result = run(replace(ds, lot_changes=(*ds.lot_changes, change)))
    assert result.counters["lot_not_yet_published"] == 1
    assert all(f.secid != B for _, f, _ in result.fills)
