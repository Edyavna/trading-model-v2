import json
from dataclasses import replace
from datetime import date, datetime, timedelta

import pytest

from trading_model import data_view as dv
from trading_model.engine import BacktestEngine, EngineConfig, TargetRebalance
from trading_model.execution import ExecutionConfig
from trading_model.types import MOSCOW, Bar, Instrument, Signal, Universe

NOW = datetime(2025, 8, 1, 10, tzinfo=MOSCOW)
DAY = timedelta(days=1)
MIN = timedelta(minutes=1)
ROW = dict(secid="SBER", board="TQBR", effective_from="2025-08-01",
           published_date="2025-07-21", lot=1, source="https://www.moex.com/n92172")


def read(tmp_path, *rows):
    path = tmp_path / "lots.json"
    path.write_text(json.dumps(dict(schema_version=2, events=[dict(e, evidence_tier=e.get("evidence_tier", "direct_publication"), source=("https://iss.moex.com/iss/archives/files/stock_dra_trade_params_archive.json" if e.get("anchor_type")=="moex_dra_2025" else "dev_volume_gcd_2021_2025" if e.get("anchor_type")=="stationary_volume_gcd" else e["source"])) for e in rows])))
    return dv.read_lots(path)


@pytest.mark.parametrize("bad", [0, -1, 1.2, 1., True, "1", None])
def test_invalid_lot(bad, tmp_path):
    with pytest.raises(ValueError):
        Instrument(bad)
    with pytest.raises(ValueError):
        read(tmp_path, dict(ROW, lot=bad))


@pytest.mark.parametrize("edit", [dict(board="BAD"), dict(source=""), dict(published_date=None),
                                  dict(published_at="2025-07-21T10:00"), dict(secid=""),
                                  dict(lot_before=0), dict(published_date="2025-07-21T12:00")])
def test_invalid_evidence(tmp_path, edit):
    with pytest.raises(ValueError):
        read(tmp_path, dict(ROW, **edit))


def test_overlap_and_chain(tmp_path):
    for other in (ROW, dict(ROW, lot=2), dict(ROW, effective_from="2025-08-02", lot_before=5),
                  dict(ROW, effective_from="2025-07-01", effective_to="2025-08-02")):
        with pytest.raises(ValueError):
            read(tmp_path, ROW, other)


def test_archive_lots():
    events = dv.read_lots()
    assert len(events) >= 36
    expected = dict(
        IRAO=100, MVID=1, PIKK=1, ROLO=1000, ISKJ=10, ROSN=1, GLTR=1, SIBN=1,
        SELG=10, SFIN=1, FESH=10, SVAV=1, SNGSP=10, SBER=1, SBERP=1,
        GMKN=10, TRNFP=1, PLZL=1, VTBR=1, DSKY=10, AFLT=10, ALRS=10, CHMF=1,
        NMTP=100, NVTK=1, TATN=1, TATNP=1, KMAZ=10, UNAC=1000, MAGN=10,
        SPBE=1, IRKT=100, OZON=1)
    direct = {e.secid: e.lot for e in events if e.evidence_tier == "direct_publication"}
    assert all(direct.get(secid) == lot for secid, lot in expected.items())
    assert [(e.effective, e.lot) for e in events if e.secid == "ROLO"] == [
        (date(2021, 3, 1), 100), (date(2023, 1, 18), 1000)]
    assert dv.ticker_switch()["published_date"] == "2024-11-14"


def data(events, *times):
    bars = tuple(Bar("SBER", t, t + MIN, 300., 300., 300., 300., 1000000, 3e8) for t in times)
    return dv.Dataset(bars, (Universe(times[0].date(), times[0], ("SBER",)),),
                      equity_lot_required=("SBER",), lot_changes=events)


def engine():
    return BacktestEngine(EngineConfig(execution=ExecutionConfig(
        commission_bps=0, fixed_half_spread_bps=0, impact_coeff=0)), {"SBER": Instrument(1)})


def target(ds, ts, signal, qty=10):
    return engine().run_target_rebalances(ds, {ts + MIN: TargetRebalance(signal, {"SBER": qty})})


class Buy:
    def on_bar(self, ctx):
        return [Signal("SBER", 1, 1., 10)]


@pytest.mark.parametrize("reason", ["lot_unverified", "lot_not_yet_published"])
def test_blocks_both_paths(tmp_path, reason):
    events = () if reason == "lot_unverified" else read(tmp_path, dict(ROW, published_date="2025-08-01"))
    ds = data(events, NOW, NOW + MIN)
    for result in (target(ds, NOW, NOW), engine().run(Buy(), ds)):
        assert not result.fills
        assert result.counters[reason] >= 1
    assert target(replace(ds, equity_lot_required=()), NOW, NOW).fills


def test_pit_boundary_and_no_backfill(tmp_path):
    row = dict(ROW, published_at=NOW.isoformat(), lot_before=10)
    del row["published_date"]
    ds = data(read(tmp_path, row), NOW)
    assert target(ds, NOW, NOW).fills
    assert target(ds, NOW, NOW - MIN).counters["lot_not_yet_published"] == 1
    assert target(ds, NOW, NOW - DAY).counters["lot_unverified"] == 1
    assert not ds.slice_until(NOW - DAY).lot_changes
    dated, = read(tmp_path, dict(ROW, published_date="2025-08-01"))
    assert dated.known == datetime(2025, 8, 2, tzinfo=MOSCOW)


def test_change_preserves_position_and_cancels_stale(tmp_path):
    old = dict(ROW, effective_from="2025-07-30", lot=10)
    events = read(tmp_path, ROW, old)
    assert events == read(tmp_path, old, ROW)
    ds = data(events, NOW - DAY, NOW + DAY * 3)
    result = engine().run_target_rebalances(ds, {
        NOW - DAY + MIN: TargetRebalance(NOW - DAY, {"SBER": 120}),
        NOW + DAY * 3 + MIN: TargetRebalance(NOW - DAY, {"SBER": 0})})
    assert result.unresolved == {"SBER": 120}
    assert result.counters["lot_stale_orders_cancelled"] == 1
    assert len(result.fills) == 1
    assert result.equity[0].close == result.equity[-1].close
    assert result.equity[0].cash_rub == result.equity[-1].cash_rub
    pending = engine().run(Buy(), ds)
    assert pending.counters["lot_stale_orders_cancelled"] == 1
    assert not pending.fills


def test_cold_start_sizing_and_isolation(tmp_path):
    runner = engine()
    for lot, expected in [(10, 330), (1, 333), (1000, 0), (10, 330)]:
        ds = data(read(tmp_path, dict(ROW, lot=lot)), NOW + DAY, NOW + DAY + MIN)
        result = runner.run(Buy(), ds)
        assert result.unresolved.get("SBER", 0) == expected
        assert runner.instruments["SBER"].lot == 1
        assert runner.run(Buy(), replace(ds, bars=ds.bars[::-1])).fills == result.fills
        if lot > 1:
            with pytest.raises(ValueError, match="multiple"):
                target(ds, NOW + DAY, NOW + DAY, 1)


def test_late_event_pending_no_future_value_leak(tmp_path):
    old = dict(ROW, effective_from="2025-07-30", lot=10)
    for lot in (10, 1):
        events = read(tmp_path, old, dict(ROW, published_date="2025-08-02", lot=lot))
        result = engine().run(Buy(), data(events, NOW - DAY, NOW))
        assert not result.fills
        assert result.counters["lot_not_yet_published"] >= 1
        assert result.counters["lot_stale_orders_cancelled"] == 1


def test_split_and_lot_cold_start(tmp_path, monkeypatch):
    from trading_model.types import Split

    old = dict(ROW, effective_from="2025-07-30", lot=10)
    events = read(tmp_path, old, ROW)
    split = Split("SBER", NOW.date(), 2, 1, NOW - DAY, 1)
    ds = replace(data(events, NOW - DAY, NOW), splits=(split,))
    assert target(ds, NOW - DAY, NOW - DAY).unresolved == {"SBER": 20}
    assert target(replace(ds, bars=ds.bars[1:]), NOW, NOW, 11).unresolved == {"SBER": 11}
    monkeypatch.setattr(dv, "LOT_PATH", tmp_path / "lots.json")
    with pytest.raises(ValueError, match="split lot"):
        dv.dev_lots(NOW.date(), ("SBER",), (replace(split, lot_after=2),))


def test_odd_position_and_noop(tmp_path):
    old = dict(ROW, effective_from="2025-07-30", lot=1)
    ds = data(read(tmp_path, old, dict(ROW, lot=10)), NOW - DAY, NOW)
    assert target(ds, NOW - DAY, NOW - DAY, 11).unresolved == {"SBER": 11}
    close = engine().run_target_rebalances(ds, {
        NOW - DAY + MIN: TargetRebalance(NOW - DAY, {"SBER": 11}),
        NOW + MIN: TargetRebalance(NOW, {"SBER": 0})})
    assert close.equity[-1].ts == NOW + MIN
    assert [fill.qty for _, fill, _ in close.fills] == [11, -10]
    assert close.unresolved == {"SBER": 1}
    print("lot 1 -> 10, fills", [fill.qty for _, fill, _ in close.fills], "remaining", close.unresolved)
    same = replace(ds, lot_changes=read(tmp_path, old, ROW))
    cfg = EngineConfig(execution=ExecutionConfig(opening_min_sessions=1))
    runner = BacktestEngine(cfg, {"SBER": Instrument(1)})
    assert runner.run(Buy(), same).fills
    assert not target(replace(ds, bars=(replace(ds.bars[0], volume=0),)), NOW - DAY, NOW - DAY).fills


@pytest.mark.parametrize("anchor", ["moex_lot_before", "moex_dra_2025", "stationary_volume_gcd"])
def test_schema2_tiers_and_baseline_invariants(tmp_path, anchor):
    baseline = dict(ROW, evidence_tier="verified_stationary_baseline", anchor_type=anchor)
    assert read(tmp_path, baseline)[0].evidence_tier == "verified_stationary_baseline"
    with pytest.raises(ValueError):
        read(tmp_path, ROW, dict(baseline, effective_from="2025-08-02"))
    with pytest.raises(ValueError):
        read(tmp_path, dict(ROW, evidence_tier="bad"))
    with pytest.raises(ValueError):
        read(tmp_path, dict(ROW, evidence_tier="direct_publication", anchor_type="moex_dra_2025"))
    with pytest.raises(ValueError):
        read(tmp_path, baseline, dict(ROW, effective_from="2025-08-02", lot_before=2))

def test_tier_fill_counters_and_pit_transition(tmp_path):
    baseline = dict(ROW, evidence_tier="verified_stationary_baseline", anchor_type="stationary_volume_gcd")
    result = engine().run(Buy(), data(read(tmp_path, baseline), NOW, NOW + MIN))
    assert result.counters["lot_tier2_fills"] == len(result.fills)
    direct = engine().run(Buy(), data(read(tmp_path, ROW), NOW, NOW + MIN))
    assert direct.counters["lot_tier1_fills"] == len(direct.fills)
    late = engine().run(Buy(), data(read(tmp_path, dict(ROW, published_date="2025-08-01")), NOW, NOW + MIN))
    assert not late.fills and late.counters["lot_not_yet_published"] >= 1


def test_anchor_source_linkage(tmp_path):
    for anchor, source in [("moex_lot_before", "https://www.moex.com/n92172"),
                          ("moex_dra_2025", "https://iss.moex.com/iss/archives/files/stock_dra_trade_params_archive.json"),
                          ("stationary_volume_gcd", "dev_volume_gcd_2021_2025")]:
        row = dict(ROW, evidence_tier="verified_stationary_baseline", anchor_type=anchor, source=source)
        assert read(tmp_path, row)[0].anchor_type == anchor
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"schema_version": 2, "events": [dict(ROW, evidence_tier="verified_stationary_baseline", anchor_type="stationary_volume_gcd")] }))
    with pytest.raises(ValueError):
        dv.read_lots(bad)
