import json
from datetime import date, datetime, timedelta

import polars as pl
import pytest

from trading_model import data_view, minute_units
from trading_model.minute_units import normalize_minutes
from trading_model.types import MOSCOW

SWITCH = date(2024, 11, 28)


def minutes(code, day, price, turnover, volume=10):
    start = datetime.combine(day, datetime.min.time(), MOSCOW) + timedelta(hours=10)
    return pl.DataFrame({
        "secid": code, "session_date": day, "session_phase": "main",
        "ts_utc": [start + timedelta(minutes=i) for i in range(5)],
        "open": price, "high": price + 1, "low": price - 1, "close": price,
        "volume_shares": volume, "value_rub": turnover, "is_synthesized": False,
    })


def test_step12_units():
    first = minutes("T", date(2024, 11, 1), 232.8, 6727920., 2890)
    last = minutes("T", date(2025, 12, 30), 240., 24000.)
    untouched = pl.concat([minutes("T", SWITCH, 240., 0., 0),
                           minutes("T", SWITCH, 240., 2400.),
                           minutes("HEAD", SWITCH, 240., 2400.)])
    frame = pl.concat([first, last, untouched])
    out = normalize_minutes(frame.lazy()).collect()
    print("raw/normalized", frame["open"][0], out["open"][0])
    assert out.select("open", "high", "low", "close").row(0) == pytest.approx((2328, 2338, 2318, 2328))
    assert out["open"][5] == 2400
    assert out.tail(len(untouched)).equals(untouched)
    assert out.select("volume_shares", "value_rub").equals(frame.select("volume_shares", "value_rub"))
    assert normalize_minutes(out.lazy()).collect().equals(out)
    assert normalize_minutes(frame.reverse().lazy()).collect().reverse().equals(out)
    for day in (date(2024, 10, 31), date(2025, 12, 31)):
        with pytest.raises(ValueError, match="unexplained"):
            normalize_minutes(minutes("T", day, 240., 24000.).lazy())


@pytest.fixture
def archive(tmp_path, monkeypatch):
    monkeypatch.setattr(data_view, "PROCESSED", tmp_path)
    folder = tmp_path / "bars_1m" / "2024"
    folder.mkdir(parents=True)
    days = [date(2024, 11, 1), date(2024, 11, 27), SWITCH, date(2024, 12, 2)]
    for code, price in (("TCSG", 2390.), ("T", 239.)):
        pl.concat([minutes(code, day, price, 23900.) for day in days]).write_parquet(folder / f"{code}.parquet")
    pl.DataFrame({"secid": ["TCSG", "HHRU", "TCSG", "T", "YNDX", "FIVE", "AGRO"],
                  "liquidity_rank": [1, 2, 1, 1, 3, 4, 5],
                  "effective_date": ["2024-11-01"] * 2 + ["2024-12-02"] + ["2024-11-01"] * 4,
                  "asof": ["2024-10-31"] * 2 + ["2024-11-29"] + ["2024-10-31"] * 4}
                 ).write_parquet(tmp_path / "universe_pit_top50.parquet")
    pl.DataFrame({"secid": ["TCSG"], "tradedate": ["2024-10-31"], "indexid": ["bank"],
                  "value": [1.], "close": [1.]}).write_parquet(tmp_path / "stocks_daily.parquet")
    for name in ("sector_membership", "risk_free_daily", "dividends_reconciled"):
        pl.DataFrame(schema={"secid": pl.String, "tradedate": pl.String, "indexid": pl.String,
                             "close": pl.Float64}).write_parquet(tmp_path / f"{name}.parquet")
    return days


@pytest.fixture
def lineage(tmp_path, monkeypatch):
    source = minute_units.CONFIG_DIR
    rules = "dev_minute_units.json"
    (tmp_path / rules).write_bytes((source / rules).read_bytes())
    name = "equity_action_evidence.json"
    evidence = json.loads((source / name).read_text(encoding="utf-8-sig"))
    event = next(e for e in evidence["lineage"] if e["old"] == "TCSG")
    monkeypatch.setattr(minute_units, "CONFIG_DIR", tmp_path)

    def publish(**fields):
        event.pop("published_at", None)
        event.pop("published_date", None)
        event.update(fields)
        (tmp_path / name).write_text(json.dumps(evidence), encoding="utf8")

    return publish


def test_step12_overlap(archive, lineage):
    lineage(published_date="2024-11-27")
    codes = ["TCSG", "T", "HEAD", "YDEX", "X5", "RAGR"]
    data = data_view.load_dev(archive[0], archive[-1], codes, minutes=5)
    index = data_view.MarketIndex(data)
    for day, expected in zip(archive, ["TCSG", "TCSG", "T", "T"], strict=True):
        now = datetime.combine(day, datetime.min.time(), MOSCOW) + timedelta(hours=11)
        row = index.universe_at(now)
        print(day, row.tickers, row.known)
        assert row.tickers == (expected,)
        assert row.known <= now
        if expected == "T":
            assert row.known.date() >= SWITCH
    assert [(b.start.date(), b.secid, b.open, b.volume) for b in data.bars] == [
        (day, "TCSG" if day < SWITCH else "T", 2390., 50) for day in archive]
    assert not data_view.load_dev(archive[0], archive[1], ["T"]).bars
    assert not data_view.load_dev(SWITCH, archive[-1], ["TCSG"]).bars
    cold = data_view.load_dev(SWITCH, SWITCH, ["T"])
    assert len(cold.bars) == 5
    assert data_view.MarketIndex(cold).universe_at(cold.bars[0].end).tickers == ("T",)


def test_step12_input_sensitivity(archive, lineage, tmp_path):
    for effective, expected in (("2024-11-28", "T"), ("2024-11-29", "TCSG")):
        lineage(effective_date=effective, published_date="2024-11-27")
        data = data_view.load_dev(SWITCH, SWITCH, ["T", "TCSG"], minutes=5)
        print(effective, [(bar.secid, bar.open) for bar in data.bars])
        assert [bar.secid for bar in data.bars] == [expected]
        assert data_view.MarketIndex(data).universe_at(data.bars[0].end).tickers == (expected,)
    rules_path = tmp_path / "dev_minute_units.json"
    rules = json.loads(rules_path.read_text(encoding="utf8"))
    rules["archive_price_units"]["T"]["multiply"] = 11
    rules_path.write_text(json.dumps(rules), encoding="utf8")
    with pytest.raises(ValueError, match="unexplained"):
        data_view.load_dev(archive[-1], archive[-1], ["T"], minutes=5)
    print("factor 10 accepted, factor 11 rejected")


def test_step12_zero_volume_positive_turnover():
    with pytest.raises(ValueError, match="volume 0"):
        normalize_minutes(minutes("T", SWITCH, 239., 23900., 0).lazy())


def test_step12_load_order(archive, tmp_path):
    path = tmp_path / "bars_1m/2024/T.parquet"
    frame = minutes("T", SWITCH, 2390., 23900.).with_columns(
        pl.Series("open", [2389., 2390., 2390., 2390., 2391.]),
        pl.Series("close", [2391., 2390., 2390., 2390., 2389.]))
    frame.write_parquet(path)
    ordered = data_view.load_dev(SWITCH, SWITCH, ["T"], minutes=5)
    frame.reverse().write_parquet(path)
    reversed_data = data_view.load_dev(SWITCH, SWITCH, ["T"], minutes=5)
    assert ordered == reversed_data
    assert (ordered.bars[0].open, ordered.bars[0].close) == (2389., 2389.)


@pytest.mark.parametrize(("old", "new", "day"), [
    ("HHRU", "HEAD", date(2024, 9, 26)), ("YNDX", "YDEX", date(2024, 7, 24)),
])
def test_step12_separate_histories(archive, tmp_path, old, new, day):
    rows = []
    for code, start, price in [(old, day - timedelta(days=21), 100.), (new, day, 300.)]:
        minutes(code, start, price, price * 10).write_parquet(tmp_path / f"bars_1m/2024/{code}.parquet")
        rows.extend((code, (start + timedelta(days=i)).isoformat(), price * 10) for i in range(21))
    pl.DataFrame(rows, schema=["secid", "tradedate", "value"], orient="row").write_parquet(
        tmp_path / "stocks_daily.parquet")
    data = data_view.load_dev(day - timedelta(days=21), day + timedelta(days=20), [old, new], minutes=5)
    assert [(b.secid, b.open) for b in data.bars] == [(old, 100.), (new, 300.)]
    assert set(data.adv) == {(old, day - timedelta(days=1), 1000.), (new, day + timedelta(days=20), 3000.)}
    assert [b.secid for b in data_view.load_dev(day - timedelta(days=21), day, [new], minutes=5).bars] == [new]


@pytest.mark.parametrize(("fields", "ready"), [
    ({}, None),
    ({"published_date": "2024-11-27"}, "2024-11-28T00:00:00+03:00"),
    ({"published_date": "2024-11-28"}, "2024-11-29T00:00:00+03:00"),
    ({"published_at": "2024-12-02T09:30:00+00:00"}, "2024-12-02T12:30:00+03:00"),
])
def test_step12_publication_gate(archive, lineage, fields, ready):
    lineage(**fields)
    data = data_view.load_dev(archive[0], archive[-1], ["TCSG", "T"], minutes=5)
    index = data_view.MarketIndex(data)
    boundary = datetime(2024, 11, 28, tzinfo=MOSCOW)
    delta = timedelta(microseconds=1)
    assert index.universe_at(boundary - delta).tickers == ("TCSG",)
    assert [b.secid for b in data.bars] == ["TCSG", "TCSG", "T", "T"]
    release = datetime.fromisoformat(ready) if ready else None
    instants = [boundary, datetime(2024, 12, 2, tzinfo=MOSCOW), datetime(2024, 12, 2, 15, tzinfo=MOSCOW)]
    if release:
        instants.append(release)
        if release > boundary:
            instants.append(release - delta)
    for now in instants:
        row = index.universe_at(now)
        print(fields, now, row.tickers, row.known)
        assert row.tickers == (("T",) if release and now >= release else ())
        assert row.known <= now
        if row.tickers:
            assert row.known >= release


def test_step12_real_publication_and_strict_lots(archive):
    ds = data_view.load_dev(archive[0], archive[-1], ["TCSG", "T"], minutes=5)
    assert ds.equity_lot_required == ("T", "TCSG")
    index = data_view.MarketIndex(ds)
    assert [index.universe_at(b.end).tickers for b in ds.bars] == [("TCSG",), ("TCSG",), ("T",), ("T",)]


def test_step12_lot_sensitivity(archive, tmp_path, monkeypatch):
    from trading_model.engine import BacktestEngine, EngineConfig
    from trading_model.execution import ExecutionConfig
    from trading_model.types import Signal

    class Buy:
        def on_bar(self, ctx):
            return [Signal("TCSG", 1, 1., 20)]

    # Synthetic lot changes only in the isolated fixture.
    path = tmp_path / "lots.json"
    monkeypatch.setattr(data_view, "LOT_PATH", path)
    folder = tmp_path / "bars_1m" / "2024"
    minutes("TCSG", archive[0], 2390., 239000000., 100000).write_parquet(folder / "TCSG.parquet")
    runner = BacktestEngine(EngineConfig(execution=ExecutionConfig(
        commission_bps=0, fixed_half_spread_bps=0, impact_coeff=0)), {})
    for lot, expected in [(1, 41), (10, 40), (100, 0)]:
        row = dict(secid="TCSG", board="TQBR", effective_from="2024-10-01", published_date="2024-09-01",
                   lot=lot, source="https://www.moex.com/n32197")
        path.write_text(json.dumps(dict(schema_version=2, events=[dict(row, evidence_tier="direct_publication")])))
        ds = data_view.load_dev(archive[0], archive[0], ["TCSG"])
        result = runner.run(Buy(), ds)
        actual = result.unresolved.get("TCSG", 0)
        print(f"lot={lot} shares={actual}")
        assert actual == expected
        assert runner.instruments == {}


def test_step12c_confirmed_lot(archive, tmp_path, monkeypatch):
    from trading_model.engine import BacktestEngine, EngineConfig
    from trading_model.execution import ExecutionConfig
    from trading_model.types import Instrument, Signal

    class Buy:
        def on_bar(self, ctx):
            return [Signal("AFLT", 1, 1., 20)]

    folder = tmp_path / "bars_1m" / "2024"
    minutes("AFLT", archive[0], 2390., 239000000., 100000).write_parquet(folder / "AFLT.parquet")
    universe = tmp_path / "universe_pit_top50.parquet"
    pl.read_parquet(universe).with_columns(pl.col("secid").replace("TCSG", "AFLT")).write_parquet(universe)
    runner = BacktestEngine(EngineConfig(execution=ExecutionConfig(
        commission_bps=0, fixed_half_spread_bps=0, impact_coeff=0)), {"AFLT": Instrument(1)})
    path = tmp_path / "lots.json"
    real = json.loads(data_view.LOT_PATH.read_text())["events"]
    monkeypatch.setattr(data_view, "LOT_PATH", path)
    for events, expected in [([], 0), (real, 40)]:
        path.write_text(json.dumps(dict(schema_version=2, events=events)))
        ds = data_view.load_dev(archive[0], archive[0], ["AFLT"])
        result = runner.run(Buy(), ds)
        actual = result.unresolved.get("AFLT", 0)
        print("AFLT events", len(ds.lot_changes), "shares", actual)
        assert actual == expected
        if not events:
            assert result.counters["lot_unverified"] > 0
