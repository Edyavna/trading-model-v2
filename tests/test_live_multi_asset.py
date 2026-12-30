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
        ("GLDRUB_TOM", "CETS", "258e2b93-54e8-4f2d-ba3d-a507c47e3ae2", True)]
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
