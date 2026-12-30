import asyncio
import json
from datetime import UTC, datetime

import httpx
import polars as pl
import pytest

from trading_model.live import collect_orderbook_l2 as l2
from trading_model.live import warmup_instruments as w
from trading_model.live.audit_daily_execution import audit, parse_tape
from trading_model.live.build_execution_profile import build
from trading_model.live.common import append_rows
from trading_model.live.compact_live_data import compact
from trading_model.live.tinvest_client import BrokerError, TInvest

NOW = datetime(2026, 12, 29, 10, tzinfo=UTC)
DAY = NOW.date()
ETF = dict(ticker="LQDT", instrument_type="etf", class_code="SPBRU", uid="fund")
GOLD = dict(ticker="GLDRUB_TOM", instrument_type="currency", class_code="CETS", uid="gold",
            currency="rub", tape_audit=False, tape_ticker_cc="ALT")


def test_read_methods():
    with TInvest("fixture", transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json={"instruments": []}))) as client:
        for name in ("Etfs", "Currencies"):
            assert client.call("InstrumentsService/" + name)["instruments"] == []
        with pytest.raises(BrokerError, match="allowlist"):
            client.call("OrdersService/ReplaceOrder")


class Client:
    http_version = "HTTP/2"

    def __init__(self):
        self.calls = []
        self.nominal = 1

    def call(self, endpoint, payload):
        name = endpoint.split("/")[-1]
        self.calls.append(name)
        if name == "TradingSchedules":
            return {"exchanges": [{"days": [dict(date=str(DAY), isTradingDay=True)]}]}
        rows = {"Shares": [("SBER", "TQBR", "s")],
                "Etfs": [("LQDT", "TQBR", "other"), ("LQDT", "SPBRU", "fund")],
                "Currencies": [("GLDRUB_TOM", "CETS", "gold")]}[name]
        return dict(instruments=[dict(ticker=t, classCode=b, uid=u, currency="rub", lot=1,
                                      nominal={"units": str(self.nominal), "nano": 0})
                                 for t, b, u in rows])

    def history(self, day, uid):
        self.calls.append(uid)
        return tape({"s": "SBER_TQBR", "fund": "LQDT_SPBRU", "gold": "ALT"}[uid])


def tape(cc):
    return ("TICKER_CC,TRADE_SOURCE,TRADE_TS,PRICE,QUANTITY\n"
            f"{cc},EXCHANGE,{NOW.isoformat()},100,1\n").encode()


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setattr(w, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(w, "CONFIG", tmp_path / "settings")
    monkeypatch.delenv("TINVEST_PAPER_ACCOUNT_ID", raising=False)

    def load(client, extras=None):
        data = {"tickers": ["SBER"]}
        if extras is not None:
            data["extra_instruments"] = extras
        w.CONFIG.write_text(json.dumps(data))
        return w.warmup(client, DAY)
    return load


def test_catalog(config):
    for extras in (None, [], [ETF, GOLD]):
        client = Client()
        items = config(client, extras)["instruments"]
        print(extras, client.calls, items)
        assert items["SBER"]["tape_ticker_cc"] == "SBER_TQBR"
        assert items["SBER"]["instrument_type"] == "share"
        if extras:
            assert items["LQDT"]["uid"] == "fund"
            assert items["GLDRUB_TOM"]["tape_audit"] is False
            assert items["GLDRUB_TOM"]["tape_ticker_cc"] == "ALT"
        else:
            assert client.calls == ["TradingSchedules", "Shares"]


def test_conflicts_and_missing(config):
    for extras in ([ETF, ETF], [dict(ETF, ticker="SBER")]):
        with pytest.raises(ValueError, match="uplicate"):
            config(Client(), extras)
    for extra in (dict(ETF, uid="other"), dict(ETF, currency="usd")):
        snap = config(Client(), [extra])
        assert snap["missing"] == ["LQDT"]
        assert snap["missing_extra"] == ["LQDT"]
    client = Client()
    client.nominal = 10
    assert config(client, [GOLD])["missing_extra"] == ["GLDRUB_TOM"]


def book():
    def level(p, n):
        return dict(price={"units": str(p), "nano": 0}, quantity=n)
    return dict(orderbookTs=NOW.isoformat(), bids=[level(9485, 6)],
                asks=[level(9489, 2), level(9490, 4)])


def test_mixed_pipeline(tmp_path, monkeypatch, config):
    monkeypatch.setattr(l2, "utc_now", lambda: NOW)
    items = config(Client(), [ETF, GOLD])["instruments"]
    old = dict(l2.book_metrics(book(), 1, NOW), uid="s", secid="SBER", phase="10:00")
    rows = [old]
    for name in ("LQDT", "GLDRUB_TOM"):
        row = l2._row(book(), name, items[name], "10:00", NOW)
        assert row["instrument_type"] == items[name]["instrument_type"]
        assert row["depth_bid_5_rub"] == 56910
        assert row["depth_ask_20_rub"] == 56938
        assert row["buy_vwap_50k"] == pytest.approx(56938 / 6)
        assert row["buy_vwap_200k"] is None
        rows.append(row)
    append_rows(tmp_path / "raw" / str(DAY) / "orderbook_l2.jsonl", rows)
    assert compact(DAY, tmp_path) == 3
    output = tmp_path / "profile.parquet"
    assert build(tmp_path, output) == 24
    assert set(pl.read_parquet(output)["secid"]) == set(items)
    for enabled in (False, True):
        client = Client()
        override = {"GLDRUB_TOM": dict(items["GLDRUB_TOM"], tape_audit=True)} if enabled else {}
        result = audit(client, DAY, override, tmp_path)
        print(enabled, client.calls, result)
        assert result == (18 if enabled else 12, 0)
        assert ("gold" in client.calls) is enabled
        report = json.loads((tmp_path / "execution_audit" / f"{DAY}.json").read_text())
        assert report["skipped_tape_audit"] == ([] if enabled else ["GLDRUB_TOM"])
        assert report["failures"] == {}


def test_cc():
    assert parse_tape(tape("LQDT_SPBRU"), "LQDT", DAY, "SPBRU")
    assert not parse_tape(tape("LQDT_SPBRU"), "LQDT", DAY)
    assert parse_tape(tape("ALT"), "LQDT", DAY, ticker_cc="ALT")


def test_window_budget(tmp_path, monkeypatch):
    deadlines = []

    class Books:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def book(self, uid, deadline):
            deadlines.append(deadline)
            assert 0 < deadline - asyncio.get_running_loop().time() <= 50
            return book()

    monkeypatch.setattr(l2, "LIVE", tmp_path)
    monkeypatch.setattr(l2, "utc_now", lambda: NOW)
    monkeypatch.setattr(l2.L2Client, "from_env", Books)
    monkeypatch.setattr(l2, "finish", lambda n, errors, **kw: (n, errors))
    for n in (30, 24):
        deadlines.clear()
        items = {str(i): dict(uid=str(i), lot=1) for i in range(n)}
        items.update({x["ticker"]: dict(x, lot=1) for x in (ETF, GOLD)})
        result = asyncio.run(l2.run_windows({"extra_instruments": [ETF, GOLD]}, DAY, items, True))
        print(n, result)
        assert result == (n + 2, int(n < 25))
        assert len(deadlines) == n + 2 and len(set(deadlines)) == 1


def test_share_scope_and_warmup_exit(config, monkeypatch):
    from contextlib import nullcontext

    from trading_model.live import collect_short_availability as short

    original_warmup = w.warmup
    for n, missing in ((25, False), (24, False), (25, True)):
        snap = config(Client(), [ETF, dict(GOLD, uid="wrong") if missing else GOLD])
        items = snap["instruments"]
        items.update({str(i): items["SBER"] for i in range(n - 1)})
        monkeypatch.setattr(w, "open_client", lambda scope: nullcontext(Client()))
        monkeypatch.setattr(w, "warmup", lambda *args, value=snap: value)
        monkeypatch.setattr(w, "finish", lambda count, errors: errors)
        monkeypatch.setattr("sys.argv", ["warmup"])
        result = w.main()
        print(n, missing, result)
        assert result == int(missing or n < 25)
        assert len(short.share_universe(items)) == n
        monkeypatch.setattr(w, "warmup", original_warmup)



def test_pinned_live_config():
    settings = json.loads(w.CONFIG.read_text())
    extras = settings["extra_instruments"]
    assert len(settings["tickers"]) == 30
    assert [(x["ticker"], x["class_code"], x["uid"], x["tape_audit"]) for x in extras] == [
        ("LQDT", "TQBR", "8b348584-5f4b-4583-aa7a-313a31b01641", True),
        ("GLDRUB_TOM", "CETS", "258e2b93-54e8-4f2d-ba3d-a507c47e3ae2", True),
        ("SBMX", "TQBR", "f4f153b0-a730-44e7-b1f5-9c5229536df7", True),
        ("LQDT", "SPBRU", "a240edc6-a605-44b3-9801-37b9f7c3d1ff", False)]
    for x in extras:
        record = dict(ticker=x["ticker"], uid=x["uid"], classCode=x["class_code"],
                      currency="rub", nominal={"units": "1"}, lot=1)
        for lot in (0, 1, 1.2, 10):
            resolved = w.resolve([dict(record, lot=lot)], x)
            print(x["ticker"], lot, resolved)
            assert bool(resolved) == (lot in (1, 10))
        assert w.resolve([record], x)["tape_ticker_cc"] == x["ticker"] + "_" + x["class_code"]
        assert w.resolve([record], dict(x, class_code="wrong")) is None


@pytest.mark.parametrize("change", [{"uid": "other"}, {"class_code": "SPBRU"},
                                    {"tape_ticker_cc": "ALT"}, {"tape_audit": False}])
def test_conflicting_series(tmp_path, change):
    first = dict(l2.book_metrics(book(), 1, NOW), uid="s", secid="SBER", phase="10:00")
    second = dict(first, **change)
    append_rows(tmp_path / "raw" / str(DAY) / "orderbook_l2.jsonl", [first, second])
    client = Client()
    result = audit(client, DAY, {}, tmp_path)
    print(change, result, client.calls)
    assert result == (0, 1)
    assert client.calls == []
    report = json.loads((tmp_path / "execution_audit" / f"{DAY}.json").read_text())
    assert report["failures"] == {"SBER": "ValueError"}


@pytest.mark.parametrize("payload", [{}, {"bids": [], "asks": []},
                                     {"bids": [], "asks": [], "orderbookTs": ""}])
def test_unstamped_empty_pipeline(payload, tmp_path):
    empty = l2.book_metrics(payload, 1, NOW)
    assert empty == dict(orderbook_ts_utc=None, received_at_utc=NOW.isoformat(),
                         quote_age_ms=None, valid=False, lot=1, depth_requested=20,
                         bids=[], asks=[])
    raw = tmp_path / "raw" / str(DAY) / "orderbook_l2.jsonl"
    closed = dict(empty, secid="GLDRUB_TOM", uid="gold", phase="19:05")
    live = dict(l2.book_metrics(book(), 1, NOW), secid="SBER", uid="s", phase="19:05")
    append_rows(raw, [closed, closed, live])
    assert compact(DAY, tmp_path) == 2
    frame = pl.read_parquet(tmp_path / "parquet/orderbook_l2/2026-12.parquet")
    assert frame.filter(pl.col("orderbook_ts_utc").is_null())["secid"].to_list() == ["GLDRUB_TOM"]
    coverage = json.loads((tmp_path / "manifest.json").read_text())["coverage"]
    gold = next(x for x in coverage if x["secid"] == "GLDRUB_TOM")
    assert (gold["observed"], gold["valid"], gold["errors"]) == (1, 0, 0)
    output = tmp_path / "profile.parquet"
    assert build(tmp_path, output) == 8
    assert set(pl.read_parquet(output)["secid"]) == {"SBER"}
    client = Client()
    assert audit(client, DAY, {}, tmp_path) == (6, 0)
    assert client.calls == ["s"]


@pytest.mark.parametrize("side", ["bids", "asks"])
def test_unstamped_nonempty(side):
    for stamp in (None, ""):
        data = {"bids": [], "asks": [], side: book()[side], "orderbookTs": stamp}
        with pytest.raises((KeyError, ValueError)):
            l2.book_metrics(data, 1, NOW)
        del data["orderbookTs"]
        with pytest.raises((KeyError, ValueError)):
            l2.book_metrics(data, 1, NOW)


@pytest.mark.parametrize("bad", [None, [], "19:00", [1], [["09:58"]], [["9:58", "10:20"]],
                                 [["18:20", "24:00"]], [["19:30", "19:05"]],
                                 [["12:00", "12:30"]] * 2, [["12:00", "12:31"]]])
def test_bad_windows(config, bad):
    with pytest.raises(ValueError, match="windows_msk"):
        config(Client(), [dict(GOLD, windows_msk=bad)])


def test_window_cache(config):
    client = Client()
    config(client, [GOLD])
    data = json.loads(w.CONFIG.read_text())
    windows = [["18:20", "18:40"]]
    data["windows_msk"] = windows
    data["extra_instruments"][0]["windows_msk"] = windows
    w.CONFIG.write_text(json.dumps(data))
    client.calls.clear()
    fresh = w.session(client, DAY)
    assert fresh["instruments"]["GLDRUB_TOM"]["windows_msk"] == windows
    assert "Currencies" in client.calls
    client.calls.clear()
    assert w.session(client, DAY) == fresh
    assert not client.calls


def test_scheduled_calls(monkeypatch, tmp_path):
    from datetime import timedelta

    settings = json.loads(w.CONFIG.read_text())
    extras = settings["extra_instruments"]
    items = {t: dict(uid=t, lot=1) for t in settings["tickers"]}
    for spec in extras:
        record = dict(uid=spec["uid"], lot=1, currency="rub", nominal={"units": "1"},
                      ticker=spec["ticker"], classCode=spec["class_code"])
        items[w.profile_key(spec)] = w.resolve([record], spec)
    gold = items["GLDRUB_TOM"]["uid"]
    fund = items["LQDT"]["uid"]
    calls = []
    now = datetime.combine(DAY, datetime.min.time(), l2.MOSCOW)

    async def advance(seconds):
        nonlocal now
        now += timedelta(seconds=seconds)

    class Books:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def book(self, uid, deadline):
            calls.append((now.strftime("%H:%M"), uid))
            return dict(book(), orderbookTs=now.isoformat())

    monkeypatch.setattr(l2, "LIVE", tmp_path)
    monkeypatch.setattr(l2, "utc_now", lambda: now.astimezone(UTC))
    monkeypatch.setattr(l2.asyncio, "sleep", advance)
    monkeypatch.setattr(l2.L2Client, "from_env", Books)
    monkeypatch.setattr(l2, "finish", lambda n, errors, **kw: (n, errors, kw["skipped_polls"]))
    result = asyncio.run(l2.run_windows(settings, DAY, items, False))
    for begin, end in settings["windows_msk"]:
        batch = [uid for t, uid in calls if begin <= t <= end]
        print(begin, end, len(batch), batch.count(gold), batch.count(fund))
        assert batch.count(fund) > 0
        assert batch.count(gold) == (0 if begin == "19:05" else batch.count(fund))
        assert len(batch) == (33 if begin == "19:05" else 34) * batch.count(fund)
    assert result == (106 * 34 + 26 * 33, 0, 0)
    assert items["GLDRUB_TOM"]["windows_msk"] == settings["windows_msk"][:4]
    calls.clear()
    assert asyncio.run(l2.run_windows(settings, DAY, items, True)) == (34, 0, 0)
    assert ("19:30", gold) in calls
    del items["GLDRUB_TOM"]
    evening = dict(settings, windows_msk=[["19:30", "19:30"]])
    assert asyncio.run(l2.run_windows(evening, DAY, items, False)) == (33, 1, 0)


def test_two_venues(config, tmp_path, monkeypatch):
    from trading_model.live.collect_short_availability import share_universe

    monkeypatch.setattr(l2, "utc_now", lambda: NOW)
    specs = [dict(ETF, uid="other", class_code="TQBR"),
             dict(ETF, profile_key="LQDT_SPBRU", tape_audit=False)]
    items = config(Client(), specs)["instruments"]
    assert set(share_universe(items)) == {"SBER"}
    rows = []
    for key, depth in [("LQDT", 2), ("LQDT_SPBRU", 8)]:
        data = book()
        data["bids"][0]["quantity"] = depth
        rows.append(l2._row(data, key, items[key], "10:00", NOW))
    assert [r["uid"] for r in rows] == ["other", "fund"]
    append_rows(tmp_path / "raw" / str(DAY) / "orderbook_l2.jsonl", rows)
    assert compact(DAY, tmp_path) == 2
    output = tmp_path / "profile.parquet"
    assert build(tmp_path, output) == 16
    frame = pl.read_parquet(output).filter(pl.col("side") == "sell")
    limits = dict(frame.select("secid", "max_order_rub_l2").iter_rows())
    print(limits)
    assert limits == pytest.approx({"LQDT": 9485 * 2 * .15, "LQDT_SPBRU": 9485 * 8 * .15})
    client = Client()

    def history(day, uid):
        client.calls.append(uid)
        return tape("LQDT_TQBR")

    client.history = history
    assert audit(client, DAY, items, tmp_path) == (6, 0)
    assert client.calls == ["other"]
    report = json.loads((tmp_path / "execution_audit" / f"{DAY}.json").read_text())
    assert report["skipped_tape_audit"] == ["LQDT_SPBRU"]
