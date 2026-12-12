from dataclasses import replace
from datetime import date, datetime, timedelta

import polars as pl
import pytest

from trading_model.accounting import AccountingConfig, PortfolioLedger
from trading_model.data_view import Dataset, MarketIndex, PointInTimeMarketView
from trading_model.engine import BacktestEngine, EngineConfig, TargetRebalance
from trading_model.execution import ExecutionConfig
from trading_model.types import MOSCOW, Bar, Dividend, Fill, Instrument, Signal, Universe

STAMP = datetime(2025, 1, 10, 10, tzinfo=MOSCOW)


def minute_frame(ticker, at, price, volume, turnover, count=1):
    return pl.DataFrame({
        "secid": ticker, "session_date": at.date(),
        "ts_utc": [at + timedelta(minutes=i) for i in range(count)],
        "session_phase": "main", "open": price, "high": price, "low": price, "close": price,
        "volume_shares": volume, "value_rub": turnover, "is_synthesized": False,
    })


@pytest.mark.parametrize(("ticker", "day", "price", "factor"), [
    ("GMKN", "2024-04-01", 150., 100), ("TRNFP", "2024-02-14", 1650., 100),
    ("PLZL", "2025-03-21", 1900., 10), ("VTBR", "2024-07-08", 100., .0002),
    ("ROLO", "2023-01-10", .8, 10),
])
def test_split_price_units_preserve_volume_and_turnover(ticker, day, price, factor):
    from trading_model.minute_units import normalize_minutes

    at = datetime.fromisoformat(day + "T10:00:00+03:00")
    frame = minute_frame(ticker, at, price, 10, price * factor * 10)
    normalized = normalize_minutes(frame.lazy()).collect()
    assert normalized.select("open", "high", "low", "close").row(0) == pytest.approx((price * factor,) * 4)
    assert normalized.select("volume_shares", "value_rub").row(0) == frame.select(
        "volume_shares", "value_rub").row(0)
    assert normalize_minutes(normalized.lazy()).collect().equals(normalized)


@pytest.mark.parametrize(("ticker", "at", "volume", "factor"), [
    ("GMKN", "2025-10-27T08:15:00+03:00", 214, 10),
    ("TGKA", "2025-10-27T08:15:00+03:00", 2, 100000),
    ("SBER", "2025-08-01T06:59:00+03:00", 160980, .1),
    ("SBERP", "2025-08-01T07:19:00+03:00", 100, .1),
])
def test_documented_volume_window_does_not_change_prices_or_turnover(ticker, at, volume, factor):
    from trading_model.minute_units import normalize_minutes

    stamp = datetime.fromisoformat(at)
    frame = minute_frame(ticker, stamp, 100., volume, 100. * volume * factor)
    new = normalize_minutes(frame.lazy()).collect()
    assert new["volume_shares"].item() == volume * factor
    assert new.drop("volume_shares").equals(frame.drop("volume_shares"))
    outside = frame.with_columns(pl.col("ts_utc") + timedelta(hours=5))
    with pytest.raises(ValueError, match=rf"{ticker}.*unexplained"):
        normalize_minutes(outside.lazy())


def test_load_dev_blocks_t_before_aggregation(monkeypatch, tmp_path):
    from trading_model import data_view

    monkeypatch.setattr(data_view, "PROCESSED", tmp_path)
    path = tmp_path / "bars_1m" / "2025" / "T.parquet"
    path.parent.mkdir(parents=True)
    minute_frame("T", STAMP, 240., 10, 24_000., count=5).write_parquet(path)
    with pytest.raises(ValueError, match=r"T .*2025-01-10.*unexplained"):
        data_view.load_dev(STAMP.date(), STAMP.date(), ["T"], minutes=5)


def bar(ticker, at, price):
    return Bar(ticker, at, at + timedelta(minutes=1), price, price, price, price, 1_000_000, 1e9)


@pytest.mark.parametrize(("ticker", "numerator", "denominator"), [
    ("GMKN", 100, 1), ("TRNFP", 100, 1), ("PLZL", 10, 1), ("VTBR", 1, 5000),
])
def test_engine_split_before_mark_cancels_stale_target_and_is_idempotent(ticker, numerator, denominator):
    from trading_model.types import Split

    ahead = STAMP + timedelta(days=1)
    first, second = bar(ticker, STAMP, 50.), bar(ticker, ahead, 50. * denominator / numerator)
    split = Split(ticker, ahead.date(), numerator, denominator, known=STAMP)
    data = Dataset((first, second), (Universe(STAMP.date(), STAMP, (ticker,)),), splits=(split, split))
    cfg = EngineConfig(execution=ExecutionConfig(commission_bps=0, fixed_half_spread_bps=0, impact_coeff=0))
    engine = BacktestEngine(cfg, {ticker: Instrument(1)})
    result = engine.run_target_rebalances(data, {
        first.end: TargetRebalance(first.start, {ticker: 5000}),
        second.end: TargetRebalance(first.end, {ticker: 0}),
    })
    assert result.unresolved == {ticker: 5000 * numerator // denominator}
    assert [r.close for r in result.equity] == pytest.approx([1e6, 1e6])
    assert len(result.fills) == 1
    assert result.counters["split_stale_orders_cancelled"] == 1
    assert result.counters["splits_applied"] == 1
    index = MarketIndex(data)
    assert PointInTimeMarketView(index, STAMP - timedelta(seconds=1)).corporate_actions_known() == ()
    assert split in PointInTimeMarketView(index, STAMP).corporate_actions_known()


def test_vtbr_fraction_fails_without_mutating_the_ledger():
    from trading_model.types import Split

    ledger = PortfolioLedger(AccountingConfig(), {"VTBR": Instrument(1)})
    ledger.apply(Fill(STAMP, STAMP, "VTBR", 5001, 1., 1., 0., 5001., "test"))
    with pytest.raises(ValueError, match=r"VTBR.*fractional"):
        ledger.apply_split(Split("VTBR", STAMP.date(), 1, 5000))
    assert ledger.quantity("VTBR") == 5001
    assert ledger.marks["VTBR"] == 1.
    assert ledger.equity() == 1e6


def test_split_scales_the_basis_and_the_stop_reference():
    from trading_model.types import Split

    ledger = PortfolioLedger(AccountingConfig(), {"GMKN": Instrument(1)})
    ledger.apply(Fill(STAMP, STAMP, "GMKN", 3, 100., 100., 0., 300., "test"))
    split = Split("GMKN", STAMP.date(), 100, 1)
    assert ledger.apply_split(split)
    assert not ledger.apply_split(split)
    p = ledger.positions["GMKN"]
    assert (p.qty, p.basis, p.entry_price, ledger.marks["GMKN"]) == (300, 1., 1., 1.)


@pytest.mark.parametrize("observe_ex_date", [True, False])
def test_strategy_visibility_and_dividend_book_use_distinct_clocks(observe_ex_date):
    first = bar("A", STAMP, 100.)
    second = bar("A", STAMP + timedelta(days=1 if observe_ex_date else 3), 90.)
    ex = STAMP.date() + timedelta(days=1)
    event = Dividend("A", ex, None, 10., record_date=ex)
    data = Dataset((first, second), (Universe(STAMP.date(), STAMP, ("A",)),), dividends=(event, event))
    cfg = EngineConfig(accounting=AccountingConfig(dividend_tax=0.),
                       execution=ExecutionConfig(commission_bps=0, fixed_half_spread_bps=0, impact_coeff=0))
    engine = BacktestEngine(cfg, {"A": Instrument(1)})
    result = engine.run_target_rebalances(data, {first.end: TargetRebalance(first.start, {"A": 100})})
    assert result.equity[-1].close == result.equity[0].close
    assert result.counters["dividends_rub"] == 1000.
    cashflows = [r for r in result.cashflows if r[2] == "dividend"]
    assert len(cashflows) == 1
    assert cashflows[0][0].date() == ex
    assert PointInTimeMarketView(MarketIndex(data), second.end).corporate_actions_known() == ()
    assert data.slice_until(second.end).dividends
    dated = replace(event, known=first.end)
    index = MarketIndex(replace(data, dividends=(dated,)))
    assert PointInTimeMarketView(index, first.start).corporate_actions_known() == ()
    assert PointInTimeMarketView(index, first.end).corporate_actions_known() == (dated,)


def test_loader_preserves_publication_metadata_and_books_undated_events(tmp_path):
    from trading_model.data_view import load_dev_dividends

    pl.DataFrame({
        "secid": ["A", "A", "A"], "record_date": ["2025-01-13", "2025-01-14", "2025-01-15"],
        "ex_div_date": ["2025-01-10", "2025-01-13", "2025-01-14"], "amount": [10., 11., 12.],
        "evidence": ["issuer", "two_public_sources", "issuer"], "currency": ["RUB"] * 3,
        "published_date": ["2025-01-08", None, None],
        "published_at": [None, None, "2025-01-10T09:00:00+03:00"],
    }).write_parquet(tmp_path / "dividends_reconciled.parquet")
    events = load_dev_dividends(tmp_path, date(2025, 1, 1), date(2025, 1, 31), ["A"])
    assert [event.amount for event in events] == [10., 11., 12.]
    assert [event.known.isoformat() if event.known else None for event in events] == [
        "2025-01-09T00:00:00+03:00", None, "2025-01-10T09:00:00+03:00",
    ]


def test_split_precedes_pending_entry_and_preserves_a_protective_stop():
    from trading_model.types import Split

    bars = (bar("GMKN", STAMP, 100.), bar("GMKN", STAMP + timedelta(minutes=1), 100.),
            bar("GMKN", STAMP + timedelta(days=1), 1.))
    split = Split("GMKN", bars[-1].start.date(), 100, 1)
    data = Dataset(bars, (Universe(STAMP.date(), STAMP, ("GMKN",)),), splits=(split,))

    class Protected:
        def on_bar(self, ctx):
            if ctx.as_of == bars[0].end:
                return [Signal("GMKN", 1, 1., 100, stop_pct=.10)]
            return []

    cfg = EngineConfig(execution=ExecutionConfig(commission_bps=0, fixed_half_spread_bps=0, impact_coeff=0))
    engine = BacktestEngine(cfg, {"GMKN": Instrument(1)})
    result = engine.run(Protected(), data)
    assert [f.reason for _, f, _ in result.fills] == ["entry"]
    assert result.unresolved["GMKN"] == result.fills[0][1].qty * 100
    assert result.equity[-1].close == pytest.approx(result.equity[-2].close)

    class Pending(Protected):
        def on_bar(self, ctx):
            return [Signal("GMKN", 1, 1., 100)] if ctx.as_of == bars[1].end else []

    delayed = engine.run(Pending(), data)
    assert not delayed.fills
    assert delayed.counters["split_stale_orders_cancelled"] == 1
