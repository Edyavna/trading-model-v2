import gzip
import hashlib
import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, Mock

import httpx
import pytest

from trading_model.live import collect_moex_forward as forward

DAY = "2024-06-03"


def test_casefold():
    data = {"indices_all": {"marketdata": {"columns": ["SECID", "CURRENTVALUE"],
                                           "data": [["RUSFAR", 14]]}},
            "rusfar": {"analytics": {"columns": ["x"], "data": [[1], [2]]}}}
    h = forward.highlights(data)
    print(h)
    assert h["RUSFAR"] == 14 and h["rusfar_rows"] == 2
    assert len(set(map(str.casefold, h))) == len(h)


def html(*values):
    return ("<table><tr>" + "".join(f"<td>{x}</td>" for x in values) + "</tr></table>").encode()


RU = html("03.06.2024", "15,74", "1&nbsp;234,56", 22, 8, 1, 2, 3, 4, "normal", "04.06.2024")
KEY = html("04.06.2024", "16,00")
XML = ('<ValCurs Date="04.06.2024">' + "".join(
    f"<Valute><CharCode>{x}</CharCode><Nominal>1</Nominal><Value>88,55</Value></Valute>"
    for x in ("USD", "EUR", "CNY")) + "</ValCurs>").encode()


@pytest.mark.parametrize("fail", [False, True])
def test_cbr_daily(tmp_path, monkeypatch, fail):
    from trading_model.live import collect_cbr_daily as c

    real = httpx.Client
    calls = []

    def handler(req):
        calls.append(req.url.path)
        if "KeyRate" in req.url.path:
            if fail:
                return httpx.Response(503)
            if calls.count(req.url.path) == 1:
                return httpx.Response(429)
            return httpx.Response(200, content=KEY)
        return httpx.Response(200, content=XML if "XML_daily" in req.url.path else RU)

    def factory(**kw):
        assert kw["verify"] is True and not kw["trust_env"] and not kw["follow_redirects"]
        assert kw["timeout"].read == 20 and kw["timeout"].connect == 10
        return real(**kw, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(c, "ROOT", tmp_path)
    monkeypatch.setattr(c.httpx, "Client", factory)
    monkeypatch.setattr(c.time, "sleep", Mock())
    out = Path("data/live_cbr") / ("alt" if fail else "")
    assert c.main(["--output-dir", str(out)] if fail else []) == int(fail)
    health = json.loads((tmp_path / out / "health_status.json").read_bytes())
    folder = Path(health["snapshot_dir"])
    meta = json.loads((folder / "meta.json").read_bytes())
    parsed = json.loads(gzip.decompress((folder / "parsed.json.gz").read_bytes()))
    print(out, calls, health["status"], meta["highlights"])
    assert len(calls) == (5 if fail else 4)
    assert meta["errors_count"] == int(fail)
    assert meta["status"] == health["status"] == ("error" if fail else "ok")
    assert meta["datasets"]["key_rate"]["http_status"] == (503 if fail else 200)
    assert meta["highlights"]["ruonia"]["publication_date"] == "2024-06-04"
    assert parsed["ruonia"] == [dict(date=DAY, rate=15.74, volume_bln=1234.56, trades=22,
                                      participants=8, publication_date="2024-06-04")]
    assert len(parsed["xml_daily"]) == 3 and parsed["xml_daily"][0]["value"] == 88.55
    if not fail:
        assert meta["highlights"]["key_rate"]["rate"] == 16
    for name, raw in (("ruonia", RU), ("xml_daily", XML), ("key_rate", KEY)):
        d = meta["datasets"][name]
        if not d["error"]:
            assert d["sha256"] == hashlib.sha256(raw).hexdigest()
            assert gzip.decompress((folder / d["file"]).read_bytes()) == raw
            assert meta["started_at_utc"] <= d["received_at_utc"] <= meta["finished_at_utc"]
    assert not list(tmp_path.rglob("*.tmp"))
    with pytest.raises(SystemExit):
        c.main(["--output-dir", "data/live_cbr/../other"])


def test_cbr_invalid():
    from trading_model.live import collect_cbr_daily as c

    for name, raw in (("ruonia", KEY), ("key_rate", html("01.01.2024", "NaN")),
                      ("xml_daily", XML.replace(b"CNY", b"AAA"))):
        with pytest.raises(ValueError):
            c.parse(name, raw)


def test_runner(tmp_path):
    runner = tmp_path / "scripts/windows/run_cbr_daily.ps1"
    runner.parent.mkdir(parents=True)
    shutil.copyfile(forward.ROOT / "scripts/windows" / runner.name, runner)
    harness = tmp_path / "sim.ps1"
    harness.write_text(r"""
$ErrorActionPreference='Stop'
function Get-TimeZone { [pscustomobject]@{Id='Russian Standard Time'} }
function New-ScheduledTaskPrincipal { 'principal' }
function New-ScheduledTaskSettingsSet {
    param($MultipleInstances,$ExecutionTimeLimit)
    if ($MultipleInstances -ne 'IgnoreNew' -or $ExecutionTimeLimit.TotalMinutes -ne 15){throw 'bad'}
    'settings'
}
function New-ScheduledTaskAction { param($Execute,$Argument); $Argument }
function New-ScheduledTaskTrigger { param([switch]$Weekly,$DaysOfWeek,$At); $At }
function Register-ScheduledTask {
    param($TaskName,$TaskPath,$Trigger,$Action)
    if ($TaskName -ne 'CbrDaily' -or $TaskPath -ne '\MLGeekForward\' -or
        $Trigger -ne '12:30' -or $Action -notmatch 'run_cbr_daily.ps1'){throw 'wrong task'}
    Set-Content marker.txt 'sim'
}
function py.exe {
    if ($args[-1] -ne 'trading_model.live.collect_cbr_daily' -or
        $env:UV_PROJECT_ENVIRONMENT -notmatch 'cbr-venv'){throw 'module'}
    $global:LASTEXITCODE=0
}
& ./scripts/windows/run_cbr_daily.ps1
if ($LASTEXITCODE -ne 0 -or (Test-Path marker.txt)){throw 'run'}
& ./scripts/windows/run_cbr_daily.ps1 -Install
if (!(Test-Path marker.txt)){throw 'install'}
""")
    subprocess.run([shutil.which("powershell.exe") or shutil.which("pwsh"), "-NoProfile",
                    "-ExecutionPolicy", "Bypass", "-File", str(harness)], cwd=tmp_path, check=True)


@pytest.mark.parametrize("module", ["cnyrub_daily", "futoi_extended_daily", "algopack_hi2_dev"])
def test_cutoff(module):
    from importlib import import_module

    collector = import_module("scripts.collectors.download_" + module)
    with pytest.raises(ValueError, match="2025"):
        collector.main(["--end-date", "2026-01-01"])


def test_hi2_pages(tmp_path):
    from scripts.collectors import download_algopack_hi2_dev as hi

    def request(path, params):
        i = params["start"]
        return {"data": {"columns": ["tradedate", "tradetime", "secid", "metric", "value", "SYSTIME"],
                         "data": [[DAY, "18:40:00", str(j), "m", j, DAY + " 18:47:01"]
                                  for j in range(i, min(i + 1000, 1034))]},
                "data.cursor": {"columns": ["INDEX", "TOTAL", "PAGESIZE"], "data": [[i, 1034, 1000]]}}

    get = Mock(side_effect=request)
    records = hi.fetch(get, DAY)
    print(len(records), [a.args[1]["start"] for a in get.call_args_list])
    assert len(records) == 1034 and get.call_count == 2
    assert len(hi.dedup(records + records[:1])) == 1034
    with pytest.raises(ValueError):
        hi.dedup(records + [dict(records[0], value=123)])
    with pytest.raises(ValueError):
        hi.fetch(lambda *args: request("", {"start": 0}), DAY)
    with pytest.raises(ValueError):
        hi.fetch(get, "2026-01-01")
    for _ in range(2):
        assert len(hi.cached(get, DAY, tmp_path)) == 1034
    assert get.call_count == 4


def test_futoi_eod():
    from scripts.collectors import download_futoi_extended_daily as f

    row = dict(ticker="GD", tradedate=DAY, trade_session_date=DAY, tradetime="18:00:00",
               systime=DAY + " 18:01:00", pos=4, pos_long=5, pos_short=-1, pos_long_num=2,
               pos_short_num=1, seqnum=1, sess_id=1, clgroup="FIZ")
    newer = dict(row, tradetime="23:45:00", systime=DAY + " 23:45:10", pos=9)
    rows = f.eod([newer, row, dict(row, clgroup="YUR")], "GD", DAY, DAY)
    print(rows)
    assert len(rows) == 2 and newer in rows
    with pytest.raises(ValueError):
        f.eod([dict(row, tradedate="2026-01-01")], "GD", DAY, DAY)


def test_hi2_complete_schema_and_corruption(tmp_path):
    from scripts.collectors import download_algopack_hi2_dev as hi

    obj = {"data": {"columns": "tradedate tradetime secid metric value reference SYSTIME".split(),
                    "data": [[DAY, "18:40:00", "AAA", "m", 15, "ref", "2025-01-03 12:00:00"]]},
           "data.cursor": {"columns": ["INDEX", "TOTAL", "PAGESIZE"], "data": [[0, 1, 1000]]}}
    get = Mock(return_value=obj)
    assert hi.cached(get, DAY, tmp_path)[0]["reference"] == "ref"
    file = tmp_path / (DAY + ".json.gz")
    file.write_bytes(gzip.compress(b"broken\n[]"))
    with pytest.raises(ValueError):
        hi.cached(get, DAY, tmp_path)
    obj["data"]["data"][0][0] = "2026-01-01"
    with pytest.raises(ValueError):
        hi.fetch(get, DAY)


def test_cny_turnover():
    from scripts.collectors import download_cnyrub_daily as c

    def get(path, params):
        if path == c.PATH:
            assert params["from"] == "2021-01-01" and params["till"] == DAY
            return {"history": {"columns": "BOARDID SECID TRADEDATE OPEN HIGH LOW CLOSE WAPRICE NUMTRADES".split(),
                                "data": [["CETS", "CNYRUB_TOM", DAY, 10, 11, 9, 10, 10, 3]]},
                    "history.cursor": {"columns": ["INDEX", "TOTAL", "PAGESIZE"], "data": [[0, 1, 100]]}}
        raise AssertionError("Unexpected endpoint")

    history = c.history(get, DAY)
    row = dict(tradedate=DAY, secid="CNYRUB_TOM", tradetime="11:00:00",
               vol=20, val=200000, trades=2, systime=DAY + " 11:00:05")
    for value in (100000, 200000):
        extra = dict(row, tradetime="11:05:00", trades=1, val=value)
        df = c.combine(history, [row, extra])
        print(value, df["value_rub"].item())
        assert df["value_rub"].item() == 200000 + value
        assert df["fx_trades"].item() == 3
    with pytest.raises(ValueError):
        c.combine(history, [row, row])
    with pytest.raises(ValueError):
        c.combine(history, [dict(row, tradedate="2026-01-01")])
    with pytest.raises(ValueError):
        c.history(get, "2026-01-01")


def test_register_trio(tmp_path, monkeypatch):
    import polars as pl

    monkeypatch.syspath_prepend(str(Path("scripts/collectors").resolve()))
    import build_data_manifest as b

    out = tmp_path / "data/processed"
    out.mkdir(parents=True)
    monkeypatch.setattr(b, "ROOT", tmp_path)
    monkeypatch.setattr(b, "OUT", out)
    manifest = out.parent / "manifest.json"
    old = {"path": "data/processed/old.parquet"}
    manifest.write_text(json.dumps({"files": [old]}))
    for name in ("algopack_hi2_daily", "cnyrub_daily", "futoi_extended_daily"):
        pl.DataFrame({"tradedate": [DAY]}).write_parquet(out / f"{name}.parquet")
    for _ in range(2):
        b.main(register_cny_futoi_hi2=True)
        items = json.loads(manifest.read_bytes())["files"]
        assert items[0] == old and len(items) == 4
        for item in items[1:]:
            assert item["sha256"] == hashlib.sha256((tmp_path / item["path"]).read_bytes()).hexdigest()


def test_dev_transport(monkeypatch):
    import ssl

    from scripts.collectors import dev_snapshot as d

    monkeypatch.setenv("MOEX_ALGOPACK_TOKEN", "test-only")
    monkeypatch.setattr(d.transport, "proxy_url", lambda: "http://localhost:9000")
    monkeypatch.setattr(d.time, "sleep", Mock())
    client = MagicMock()
    factory = Mock(return_value=client)
    monkeypatch.setattr(httpx, "Client", factory)
    client.get.side_effect = [httpx.Response(429), httpx.Response(503),
                              httpx.Response(200, json={"data": {}}),
                              httpx.Response(200, json={"data": {"note": "test-only"}})]
    with d.connection(True) as get:
        with pytest.raises(ValueError):
            get("table", {"from": DAY, "till": "2026-01-01"})
        assert not client.get.called
        assert get("table", {"date": DAY}) == {"data": {}}
        assert client.get.call_count == 3
        with pytest.raises(ValueError, match="reflected"):
            get("table", {"date": DAY})
    kw = factory.call_args.kwargs
    assert kw["verify"].check_hostname and kw["verify"].verify_mode == ssl.CERT_REQUIRED
    assert kw["http2"] and not kw["trust_env"] and not kw["follow_redirects"]


def test_pit_and_timing(tmp_path):
    import polars as pl

    from scripts.collectors.certify_cny_futoi_hi2 import pit_pairs, timing

    pl.DataFrame({"effective_date": [DAY, DAY, "2024-06-04"], "liquidity_rank": [40, 41, 1],
                  "secid": ["A", "B", "C"]}).write_parquet(tmp_path / "universe_pit.parquet")
    pl.DataFrame({"tradedate": [DAY, "2024-06-04"], "secid": ["A", "C"],
                  "volume": [20, 0]}).write_parquet(tmp_path / "stocks_daily.parquet")
    pairs, active = pit_pairs(tmp_path, [DAY, "2024-06-04"])
    print(pairs, active)
    assert pairs == {(DAY, "A"), ("2024-06-04", "C")} and active == {(DAY, "A")}
    stamps = [DAY, "2024-06-04", None, "2024-06-02"]
    stats = timing(pl.DataFrame({"tradedate": [DAY] * 4, "systime": stamps}))
    assert stats["percent"] == 25 and stats["later"] == stats["missing"] == stats["earlier"] == 1


def test_futoi_session_boundary():
    from scripts.collectors import download_futoi_extended_daily as f

    obj = {"futoi": {"columns": f.FIELDS, "data": [
        [1, 2, "2025-12-30", "23:50:00", "GD", "FIZ", 0, 5, -5, 1, 1,
         "2025-12-30 23:51:00", "2026-01-05"]]}}
    get = Mock(return_value=obj)
    assert f.fetch(get, "GD", "2025-12-30", "2025-12-31") == []
    assert get.call_args.args[1] == {"from": "2025-12-30", "till": "2025-12-31", "latest": 1}
    with pytest.raises(ValueError):
        f.fetch(get, "GD", "2025-12-30", "2026-01-01")
    assert get.call_count == 1


def test_hi2_unambiguous_pages():
    from scripts.collectors import download_algopack_hi2_dev as hi

    obj = {"data": {"columns": hi.FIELDS, "data": [[DAY, "18:40:00", "AAA", "m", 15, "ref",
                                                     DAY + " 18:41:00"]] * 2},
           "data.cursor": {"columns": ["INDEX", "TOTAL", "PAGESIZE"], "data": [[0, 2, 2]]}}
    with pytest.raises(ValueError, match="Duplicate"):
        hi.fetch(Mock(return_value=obj), DAY)


def test_collector_cli_pairs(tmp_path, monkeypatch):
    from contextlib import nullcontext

    import polars as pl

    from scripts.collectors import dev_snapshot as dev
    from scripts.collectors import download_algopack_hi2_dev as hi
    from scripts.collectors import download_cnyrub_daily as cny
    from scripts.collectors import download_futoi_extended_daily as fut

    days = ["2022-03-28", "2022-03-29"]
    monkeypatch.setattr(dev, "OUT", tmp_path)
    monkeypatch.setattr(hi, "CACHE", tmp_path / "cache")
    pl.DataFrame({"secid": ["IMOEX"] * 2, "tradedate": days}).write_parquet(tmp_path / "indices_daily.parquet")
    monkeypatch.setattr(fut, "TICKERS", ("GD",))

    def future(day):
        return [1, 2, day, "18:40:00", "GD", "FIZ", 0, 3, -3, 1, 1, day + " 18:41:00", day]

    pl.DataFrame([future(days[0])], schema=fut.FIELDS, orient="row").write_parquet(tmp_path / "futoi_daily.parquet")
    calls = []

    def request(path, params):
        end = params.get("date") or params["till"]
        calls.append((path, end))
        span = [d for d in days if params.get("from", end) <= d <= end]
        key = "data"
        if path == cny.PATH:
            key = "history"
            cols = cny.FIELDS
            rows = [["CETS", "CNYRUB_TOM", day, 9, 10, 8, 9, 9, 3] for day in span]
        elif "/fx/" in path:
            cols = "tradedate secid tradetime vol val trades systime".split()
            rows = [[day, "CNYRUB_TOM", "12:00:00", 2, 18000, 3, day + " 12:00:10"] for day in span]
        elif "futoi" in path:
            return {"futoi": {"columns": fut.FIELDS, "data": [future(day) for day in span]}}
        else:
            assert "hi2" in path
            cols = hi.FIELDS
            rows = [[end, "18:40:00", "A", "m", 15, None, end + " 18:41:00"]]
        return {key: {"columns": cols, "data": rows},
                key + ".cursor": {"columns": ["index", "total", "pagesize"], "data": [[0, len(rows), 100]]}}

    monkeypatch.setattr(dev, "connection", lambda auth: nullcontext(request))
    for module, name in [(hi, "algopack_hi2_daily"), (cny, "cnyrub_daily"), (fut, "futoi_extended_daily")]:
        for n, day in enumerate(days, 1):
            calls.clear()
            module.main(["--end-date", day])
            data = pl.read_parquet(tmp_path / f"{name}.parquet")
            print(name, day, calls, data["tradedate"].to_list())
            assert data["tradedate"].to_list() == days[:n]
            assert max(end for _, end in calls) == day
