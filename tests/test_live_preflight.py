"""Synthetic tests for clock, deadlines, reporting and session exclusion."""

import asyncio
import json
from contextlib import nullcontext
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import httpx
import polars as pl
import pytest

from trading_model.live import collect_orderbook_l2 as l2
from trading_model.live import post_market as post
from trading_model.live import preflight as pre
from trading_model.live import tinvest_client as api
from trading_model.live.build_execution_profile import EmptyProfile, build
from trading_model.live.common import append_rows, finish, read_rows
from trading_model.live.compact_live_data import compact

NOW = datetime(2026, 12, 16, 7, tzinfo=UTC)
INFO = {"uid": "synthetic", "lot": 1}


def snapshot():
    return dict(
        orderbookTs=NOW.isoformat(),
        bids=[dict(price={"units": 9}, quantity=20)],
        asks=[dict(price={"units": 10}, quantity=20)],
    )


@pytest.mark.parametrize(
    ("value", "label"),
    [
        ("+00.0999999", "clock_ok"),
        ("-00,1000000", "clock_warning"),
        ("+00.2500000", "clock_warning"),
        ("-00.2500001", "clock_skew"),
        ("invalid", "clock_unknown"),
    ],
)
def test_probe_clock(monkeypatch, value, label):
    calls = []

    def run(args, **kw):
        calls.append(args[0])
        data = "STATE : 4 RUNNING" if args[0] == "sc.exe" else (f"09:00:00, {value}s\n" * 3)
        return SimpleNamespace(returncode=0, stdout=data.encode())

    monkeypatch.setattr("subprocess.run", run)
    opts = dict(
        env={"TINVEST_TOKEN": "fixture"},
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={})),
    )
    offline = pre.check("public_l2", **opts)
    assert offline["w32time"] == "running" and calls == ["sc.exe"]
    assert offline["clock"] == "not_checked"
    result = pre.check("public_l2", probe=True, **opts)
    assert result["clock"] == label and result["network"] == "ok"
    assert calls == ["sc.exe", "sc.exe", "w32tm.exe"]


def test_clock_missing(monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError

    monkeypatch.setattr("subprocess.run", missing)
    result = pre.check("public_l2", probe=True, env={})
    assert result["clock"] == "clock_unknown" and result["w32time"] == "unknown"


@pytest.mark.parametrize(
    ("rows", "errors", "status", "code", "reported"),
    [
        (1, 1, "ok", 1, "job_failed"),
        (0, 0, "ok", 1, "job_failed"),
        (0, 0, "non_trading_day", 0, "non_trading_day"),
        (0, 1, "profile_not_refreshed", 1, "profile_not_refreshed"),
    ],
)
def test_runner_summary(rows, errors, status, code, reported, capsys):
    assert finish(rows, errors, status) == code
    assert json.loads(capsys.readouterr().out) == dict(
        rows_written=rows, errors_count=errors, status=reported
    )


@pytest.mark.parametrize("refreshed", [False, True])
def test_postmarket_status(monkeypatch, capsys, refreshed):
    monkeypatch.setattr(post, "prior_audit_day", lambda day: date(2026, 12, 9))
    monkeypatch.setattr(post, "open_client", lambda mode: nullcontext(None))
    monkeypatch.setattr(post, "session", lambda *a: dict(is_trading_day=True, instruments={}))
    monkeypatch.setattr(post, "compact", lambda day: None)

    def publish():
        if not refreshed:
            raise EmptyProfile

    monkeypatch.setattr(post, "build", publish)
    monkeypatch.setattr(post, "audit", lambda *a: (3, 2))
    assert post.main() == 1
    result = json.loads(capsys.readouterr().out)
    assert result["profile_refreshed"] is refreshed
    assert result["audit_errors"] == (2 if refreshed else None)
    assert result["status"] == ("job_failed" if refreshed else "profile_not_refreshed")


def test_exclude_moscow_day(tmp_path):
    output = tmp_path / "profile.parquet"
    for i in [0, 1]:
        stamp = NOW + timedelta(days=i, hours=-9)
        day = date(2026, 12, 16 + i)
        raw = tmp_path / "raw" / str(day) / "orderbook_l2.jsonl"
        row = dict(
            l2.book_metrics(snapshot() | {"orderbookTs": stamp.isoformat()}, 1, stamp),
            secid="A",
            phase="01:00",
            uid="synthetic",
        )
        append_rows(raw, [row])
        compact(day, tmp_path)
        if not i:
            with pytest.raises(EmptyProfile):
                build(tmp_path, output)
            assert raw.exists() and not output.exists()
    assert build(tmp_path, output) == 8
    assert pl.read_parquet(output).select(
        "first_session", "last_session", "snapshots"
    ).unique().rows() == [("2026-12-17", "2026-12-17", 1)]


@pytest.mark.parametrize("mode", ["retry", "wait", "slow"])
def test_l2_budget(mode):
    calls = []

    async def handler(req):
        calls.append(req.extensions["timeout"])
        assert req.url.path.endswith("/GetOrderBook")
        if mode == "slow":
            await asyncio.sleep(10)
        if mode == "retry":
            raise httpx.ConnectTimeout("redacted")
        return httpx.Response(429, headers={"retry-after": "60"})

    async def run():
        async with api.L2Client("fixture", transport=httpx.MockTransport(handler)) as client:
            loop = asyncio.get_running_loop()
            start = loop.time()
            with pytest.raises(
                api.BrokerError, match="ConnectTimeout" if mode == "retry" else "PollDeadline"
            ):
                await client.book("uid", start + (5 if mode == "retry" else 0.1))
            assert loop.time() - start < 2

    asyncio.run(run())
    assert len(calls) == (2 if mode == "retry" else 1)
    assert (
        all(t["connect"] == 3 for t in calls) if mode == "retry" else max(calls[0].values()) <= 0.1
    )


def test_deadline_includes_queue(tmp_path):
    started = []

    async def handler(req):
        started.append(1)
        await asyncio.sleep(10)

    path = tmp_path / "out"

    async def run():
        async with api.L2Client("fixture", transport=httpx.MockTransport(handler)) as client:
            rows = await l2.collect(
                client,
                {str(i): INFO for i in range(30)},
                path,
                "10:00",
                NOW,
                asyncio.get_running_loop().time() + 0.2,
            )
            assert rows == (0, 30)

    asyncio.run(run())
    assert len(started) == 8
    assert [r["error"] for r in read_rows(path)] == ["PollDeadline"] * 30


def test_windows_and_skips(monkeypatch, tmp_path, capsys):
    clients = []

    def factory():
        async def handler(req):
            return httpx.Response(200, json=snapshot())

        c = api.L2Client("fixture", transport=httpx.MockTransport(handler))
        clients.append(c)
        return c

    monkeypatch.setattr(l2, "LIVE", tmp_path)
    monkeypatch.setattr(l2, "session_day", lambda: NOW.date())
    monkeypatch.setattr(l2, "utc_now", lambda: NOW)
    monkeypatch.setattr(l2, "open_client", lambda mode: nullcontext(None))
    monkeypatch.setattr(
        l2,
        "session",
        lambda *a: dict(is_trading_day=True, instruments={str(i): INFO for i in range(25)}),
    )
    monkeypatch.setattr(api.L2Client, "from_env", factory)
    monkeypatch.setattr("sys.argv", ["test"])
    config = tmp_path / "conf"
    config.write_text(
        json.dumps(dict(poll_seconds=60, windows_msk=[["09:58", "10:00"], ["10:01", "10:01"]]))
    )
    monkeypatch.setattr(l2, "CONFIG", config)

    async def wait(seconds):
        assert seconds == 60
        monkeypatch.setattr(l2, "utc_now", lambda: NOW + timedelta(minutes=1))

    monkeypatch.setattr(asyncio, "sleep", wait)
    assert l2.main() == 1
    result = json.loads(capsys.readouterr().out)
    assert result["skipped_polls"] == 2 and result["rows_written"] == 25
    assert len(clients) == 2 and all(c.client.is_closed for c in clients)


@pytest.mark.parametrize("ms,valid", [(-1, False), (0, True), (5000, True), (5001, False)])
def test_strict_freshness(ms, valid):
    assert l2.book_metrics(snapshot(), 1, NOW + timedelta(milliseconds=ms))["valid"] is valid


@pytest.mark.parametrize("via_history", [True, False])
def test_sync_retry_policy(via_history):
    calls = []

    def handler(req):
        calls.append(req.extensions["timeout"]["connect"])
        raise httpx.ConnectTimeout("fixture")

    with api.TInvest(
        "fixture", transport=httpx.MockTransport(handler), sleep=lambda _: None
    ) as client:
        with pytest.raises(api.BrokerError, match="ConnectTimeout"):
            if via_history:
                client.history(NOW.date(), "fixture")
            else:
                client.call("InstrumentsService/TradingSchedules")
    assert calls == [5] * 4


def test_stopped_and_incomplete_probe(monkeypatch):
    def output(*args):
        return "STATE : 1 STOPPED" if args[0] == "sc.exe" else "00:00:00, +00.01s"

    monkeypatch.setattr(pre, "_output", output)
    result = pre.check("public_l2", env={}, probe=True)
    assert result["w32time"] == "stopped"
    assert result["clock"] == "clock_unknown"


@pytest.mark.parametrize("stage", ["session", "compact", "build", "audit"])
def test_postmarket_io_failure(monkeypatch, capsys, stage):
    monkeypatch.setattr(post, "prior_audit_day", lambda day: date(2026, 12, 9))
    monkeypatch.setattr(post, "open_client", lambda mode: nullcontext(None))
    monkeypatch.setattr(post, "session", lambda *a: dict(is_trading_day=True, instruments={}))
    monkeypatch.setattr(post, "compact", lambda day: None)
    monkeypatch.setattr(post, "build", lambda: 8)

    def fail(*args):
        raise OSError("private detail")

    monkeypatch.setattr(post, stage, fail)
    assert post.main() == 1
    output = capsys.readouterr().out
    assert "private detail" not in output
    result = json.loads(output)
    assert result["failure_type"] == "OSError"
    assert result["profile_refreshed"] == (stage == "audit")
    assert result["audit_errors"] == (1 if stage == "audit" else None)
    assert result["errors_count"] == 1 and result["status"] == "job_failed"


def test_prior_audit_day(tmp_path, monkeypatch):
    config = tmp_path / "live.json"
    config.write_text('{"excluded_sessions":["2026-12-21"]}')
    monkeypatch.setattr(post, "CONFIG", config, raising=False)
    day = date(2026, 12, 22)
    for name in ("2026-12-23", "2026-12-22", "2026-12-21", "20261218", "2026-11-31", "bad"):
        folder = tmp_path / "raw" / name
        folder.mkdir(parents=True)
        (folder / "orderbook_l2.jsonl").write_text('{"valid":true,"phase":"main"}')
    (tmp_path / "raw/2026-12-18").mkdir()
    dirty = tmp_path / "raw/2026-12-17"
    dirty.mkdir()
    (dirty / "orderbook_l2.jsonl").write_text('bad\n{"valid":true,"phase":"smoke"}\n{"valid":false}')
    signals = tmp_path / "signals"
    signals.mkdir()
    (signals / "2026-12-18.jsonl").write_text(
        'bad\n{}\n{"signal_ts_utc":"bad"}\n{"signal_ts_utc":"2026-12-18T21:00:00Z"}'
    )
    assert post.prior_audit_day(day, tmp_path) is None
    assert post.prior_audit_day(day, tmp_path, excluded=[]) == date(2026, 12, 21)
    older = tmp_path / "raw/2026-12-15"
    older.mkdir()
    (older / "orderbook_l2.jsonl").write_text('bad\n{"valid":true,"phase":"main"}')
    assert post.prior_audit_day(day, tmp_path) == date(2026, 12, 15)
    (signals / "2026-12-16.jsonl").write_text('bad\n{"signal_ts_utc":"2026-12-15T21:00:00Z","secid":"SBER"}')
    assert post.prior_audit_day(day, tmp_path) == date(2026, 12, 16)


@pytest.mark.parametrize("prior", [date(2026, 12, 18), None], ids=["previous", "deferred"])
def test_postmarket_audit_day(monkeypatch, capsys, prior):
    today = date(2026, 12, 21)
    calls = []
    monkeypatch.setattr(post, "session_day", lambda: today)
    monkeypatch.setattr(post, "open_client", lambda mode: nullcontext("client"))
    monkeypatch.setattr(post, "session", lambda *a: dict(is_trading_day=True, instruments={"SBER": "uid"}))
    monkeypatch.setattr(post, "compact", lambda day: calls.append(day))
    monkeypatch.setattr(post, "build", lambda: 8)
    monkeypatch.setattr(post, "prior_audit_day", lambda day: prior, raising=False)
    monkeypatch.setattr(post, "audit", lambda *args: calls.append(args) or (3, 0))
    assert post.main() == 0
    result = json.loads(capsys.readouterr().out)
    assert result["profile_refreshed"] is True
    if prior:
        assert calls == [today, ("client", prior, {"SBER": "uid"})]
        assert result["status"] == "ok" and result["rows_written"] == 3
        assert result["audit_day"] == str(prior) and result["audit_errors"] == 0
    else:
        assert calls == [today]
        assert result["status"] == "audit_deferred" and result["rows_written"] == 8
        assert result["audit_day"] is None and result["audit_errors"] is None
