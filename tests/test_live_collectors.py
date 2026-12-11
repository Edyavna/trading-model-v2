import json
from datetime import UTC, date, datetime, timedelta

import httpx
import polars as pl
import pytest

from trading_model.live.audit_daily_execution import audit
from trading_model.live.audit_margin_fee import charges, tariff_estimate
from trading_model.live.build_execution_profile import build
from trading_model.live.collect_orderbook_l2 import book_metrics
from trading_model.live.collect_short_availability import sample
from trading_model.live.common import append_rows
from trading_model.live.compact_live_data import compact
from trading_model.live.tinvest_client import BrokerError, TInvest

STAMP = datetime(2026, 12, 10, 7, tzinfo=UTC)
DAY = date(2026, 12, 10)


def order(price, lots):
    return {"price": {"units": str(price), "nano": 0}, "quantity": str(lots)}


def book():
    return dict(orderbookTs=STAMP.isoformat(), bids=[order(99, 1000), order(98, 1000)],
                asks=[order(101, 100), order(102, 1500)])


def test_allowlist_retry_and_no_redirect():
    paths, sleeps = [], []

    def handler(request):
        paths.append(request.url.path)
        if len(paths) == 1:
            return httpx.Response(429, headers={"x-ratelimit-reset": "0.9"})
        if len(paths) == 2:
            raise httpx.ConnectTimeout("token never included in the raised error")
        if len(paths) == 3:
            return httpx.Response(200, json={"bids": []})
        return httpx.Response(307, headers={"location": "https://example.org/"})

    with TInvest("fixture", transport=httpx.MockTransport(handler), sleep=sleeps.append) as client:
        for method in ("OrdersService/PostOrder", "OrdersService/CancelOrder", "https://example.org"):
            with pytest.raises(BrokerError, match="allowlist"):
                client.call(method)
        assert not paths
        assert client.call("MarketDataService/GetOrderBook", {"depth": 20}) == {"bids": []}
        assert len(paths) == 3
        assert sleeps[0] == .9
        with pytest.raises(BrokerError, match="HTTP 307"):
            client.history(DAY, "id")
    assert paths[-1] == f"/history-trades/{DAY}"
    assert len(paths) == 4


def test_book_lots_walk_and_age():
    row = book_metrics(book(), 1, STAMP + timedelta(seconds=5))
    assert row["valid"]
    assert row["mid_price"] == 100
    assert row["spread_bps"] == 200
    assert row["depth_ask_5_rub"] == 163100
    assert row["buy_vwap_50k"] == pytest.approx((100 * 101 + 400 * 102) / 500)
    assert row["sell_slip_bps_50k"] == pytest.approx(100)
    assert row["book_exhausted_200k"]
    assert row["buy_slip_bps_200k"] is None
    assert not book_metrics(book(), 1, STAMP + timedelta(seconds=6))["valid"]
    assert not book_metrics(book(), 1, STAMP - timedelta(milliseconds=1))["valid"]


def test_compaction_recovery_and_capacity(tmp_path):
    raw = tmp_path / "raw" / str(DAY) / "orderbook_l2.jsonl"
    row = dict(book_metrics(book(), 1, STAMP), secid="SBER", phase="10:00", uid="test")
    append_rows(raw, [row])
    with raw.open("ab") as file:
        file.write(b'{"truncated":')
    append_rows(raw, [row])
    assert compact(DAY, tmp_path) == compact(DAY, tmp_path) == 1
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    assert manifest["files"][0]["rows"] == 1
    output = tmp_path / "profile.parquet"
    assert build(tmp_path, output) == 8
    profiles = pl.read_parquet(output)
    buy = profiles.filter(pl.col("side") == "buy")
    assert buy["max_order_rub_l2"].to_list() == [pytest.approx(.15 * row["depth_ask_5_rub"])] * 4
    assert buy.filter(pl.col("amount_rub") == 200_000)["exhausted_fraction"][0] == 1


def test_audit_uses_received_before_signal(tmp_path):
    raw = tmp_path / "raw" / str(DAY) / "orderbook_l2.jsonl"
    row = book_metrics(book(), 10, STAMP + timedelta(seconds=2))
    append_rows(raw, [dict(row, secid="SBER", phase="10:00", uid="test")])
    signal = dict(secid="SBER", side="buy", decision_price=100, model_fill_price=101)
    append_rows(tmp_path / "signals" / f"{DAY}.jsonl", [
        dict(signal, signal_ts_utc=(STAMP + timedelta(seconds=1)).isoformat()),
        dict(signal, signal_ts_utc=(STAMP + timedelta(seconds=3)).isoformat()),
    ])

    class Client:
        def history(self, day, uid):
            stamp = (STAMP + timedelta(seconds=4)).isoformat()
            return ("TICKER_CC,TRADE_SOURCE,TRADE_TS,PRICE,QUANTITY\n"
                    f"SBER_TQBR,EXCHANGE,{stamp},101.02,2\n").encode()

    assert audit(Client(), DAY, {}, tmp_path) == (6, 0)
    report = json.loads((tmp_path / "execution_audit" / f"{DAY}.json").read_text())
    assert report["signal_coverage_pct"] == 50
    assert report["median_model_minus_tape_1m_bps"] == pytest.approx(-2)
    assert report["observations"][0]["live_l2_vwap_fill_200k"] is None
    assert report["observations"][3]["live_l2_vwap_fill_200k"] is not None


def test_short_lot_field_and_margin_fee(monkeypatch):
    monkeypatch.setattr("trading_model.live.collect_orderbook_l2.utc_now", lambda: STAMP)

    class Client:
        def call(self, endpoint, payload):
            return {
                "MarketDataService/GetOrderBook": book(),
                "MarketDataService/GetTradingStatus": {"marketOrderAvailableFlag": True},
                "OrdersService/GetMaxLots": {"sellMarginLimits": {"sellMaxLots": "10"}},
                "OperationsService/GetOperationsByCursor": {"items": [{
                    "type": "OPERATION_TYPE_MARGIN_FEE",
                    "date": STAMP.isoformat(), "payment": {"currency": "rub", "units": "-40"},
                }], "hasNext": False},
            }[endpoint]

    row = sample(Client(), "fixed", "SBER", dict(uid="test", lot=10, dshort=None,
                                                shortEnabledFlag=True), "open", STAMP)
    assert row["sell_margin_source"] == "sellMaxLots"
    assert row["short_capacity_rub"] == 9900
    assert row["borrow_rate"] is None
    assert charges(Client(), "fixed", DAY)[0]["charge_rub"] == tariff_estimate("investor", 8000)

