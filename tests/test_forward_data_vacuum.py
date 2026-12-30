import gzip
import hashlib
import json
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from trading_model.live import collect_moex_forward as m
from trading_model.live.tinvest_client import BrokerError, TInvest

DAY = "2026-12-30"
SECRET = "sample46"


def table(columns, *rows):
    return {"columns": columns.split(), "data": list(rows)}


@pytest.fixture
def forward(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "ROOT", tmp_path)
    monkeypatch.delenv("MOEX_HTTPS_PROXY", raising=False)
    monkeypatch.delenv("MOEX_ALGOPACK_TOKEN", raising=False)
    calls = []

    def get(url, headers):
        calls.append((url, headers))
        assert bool(headers) == url.startswith(m.APIM)
        if headers:
            assert headers == {"Authorization": "Bearer " + SECRET}
        if "datashop/" in url:
            index = int(httpx.URL(url).params.get("start", 0))
            obj = {"data": table("secid systime", [str(index), DAY + " 18:47:01"]),
                   "data.cursor": table("INDEX TOTAL PAGESIZE", [index, 2, 1])}
        elif "futoi/" in url:
            obj = {"futoi": table("ticker clgroup pos", ["MX", "YUR", 2])}
        elif "zcyc" in url:
            obj = {"params": table("b1", [1]), "yearyields": table("period value", [1, 10])}
        elif "rusfar" in url:
            obj = {"analytics": table("secid", ["RUSFAR"])}
        elif "sitenews" in url:
            obj = {"sitenews": table("id", [1]), "sitenews.cursor": table("TOTAL", [60000])}
        elif "events" in url:
            obj = {"events": table("id")}
        else:
            obj = {"securities": table("SECID", ["GLDRUB_TOM"]),
                   "marketdata": table("SECID", ["CNYRUB_TOM"])}
        return httpx.Response(200, json=obj)

    client = Mock()
    client.get.side_effect = get
    monkeypatch.setattr(m, "opener", lambda ca: client)

    def run(slot, *extra):
        rc = m.main(["--date", DAY, "--slot", slot, "--extended", *extra])
        base = tmp_path / "data/live_moex"
        health = json.loads((base / f"health_status-{slot}.json").read_bytes())
        folder = Path(health["snapshot_dir"])
        meta = json.loads((folder / "meta.json").read_bytes())
        assert health["status"] == meta["status"]
        for file in folder.rglob("*.gz"):
            assert SECRET.encode() not in gzip.decompress(file.read_bytes())
        assert SECRET not in json.dumps([meta, health])
        return rc, meta

    return run, calls, client, get


@pytest.mark.parametrize("slot", ["pre_open", "post_main", "post_evening"])
@pytest.mark.parametrize("auth", [False, True])
def test_extended(forward, monkeypatch, slot, auth):
    run, calls, _, _ = forward
    if auth:
        monkeypatch.setenv("MOEX_ALGOPACK_TOKEN", SECRET)
    rc, meta = run(slot)
    data, h = meta["datasets"], meta["highlights"]
    assert rc == meta["errors_count"] == 0
    assert {"forts_ropt", "bonds_tqob", "sitenews", "zcyc", "rusfar", "events"} <= data.keys()
    assert h["forts_rfud"] == h["forts_ropt"] == h["bonds_tqob"] == h["zcyc"] == 1
    assert h["MX"]["yur_pos"] == 2 and h["GLDRUB_TOM"] and h["CNYRUB_TOM"]
    n = sum("datashop/" in url for url, _ in calls)
    print(slot, auth, n, len(data), h["algopack"])
    assert n == (8 if auth and slot != "pre_open" else 0)
    if n:
        for key in ("eq_tradestats", "eq_obstats", "eq_hi2", "fo_tradestats"):
            d = data["algopack/" + key + "_latest"]
            assert d["row_count"] == 2 and len(d["pages"]) == 2
            assert d["pages"][1]["sha256"] != d["pages"][0]["sha256"]
    intra = [k for k in data if k.startswith("futoi_intraday/")]
    assert len(intra) == (24 if slot == "post_evening" else 0)
    if intra:
        assert "futoi_intraday/Eu" in intra and "futoi_intraday/GLDRUBF" in intra


@pytest.mark.parametrize("failure", ["header", "body", "escaped", "denied", "repeat"])
def test_optional_failure(forward, monkeypatch, failure, capsys):
    run, calls, client, get = forward
    monkeypatch.setenv("MOEX_ALGOPACK_TOKEN", SECRET)

    def bad(url, headers):
        if failure == "denied" and url.startswith(m.APIM):
            return httpx.Response(401)
        if "datashop/" in url:
            if failure == "header":
                return httpx.Response(200, headers={"X-Test": SECRET}, json={})
            if failure == "body":
                return httpx.Response(500, content=SECRET)
            if failure == "escaped":
                return httpx.Response(200, content=json.dumps(SECRET).replace("s", "\\u0073"))
            return get(url.split("&start=")[0], headers)
        return get(url, headers)

    client.get.side_effect = bad
    rc, meta = run("pre_open", "--include-algopack")
    assert rc == 0 and meta["status"] == "ok"
    assert meta["highlights"]["algopack"] == "error"
    assert meta["algopack_errors"] == 4
    assert meta["datasets"]["forts_ropt"]["row_count"] == 2
    if failure == "denied":
        assert meta["futoi_source"] == "iss_public"
    assert SECRET not in capsys.readouterr().out


def test_futures_permission():
    with TInvest("fixture", transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json={"instruments": []}))) as client:
        assert client.call("InstrumentsService/Futures") == {"instruments": []}
        for method in ("OrdersService/PostOrder", "InstrumentsService/Bonds"):
            with pytest.raises(BrokerError, match="allowlist"):
                client.call_raw(method)


@pytest.mark.parametrize("fault", ["none", "network", "reflection", "empty"])
def test_reference(tmp_path, monkeypatch, fault, capsys):
    from trading_model.live import collect_tinvest_reference as ref

    calls = []
    monkeypatch.setattr(ref, "ROOT", tmp_path)
    monkeypatch.setenv("TINVEST_TOKEN", SECRET)
    monkeypatch.delenv("TINVEST_HTTPS_PROXY", raising=False)

    def handler(req):
        method = req.url.path.split("/")[-1]
        calls.append(method)
        if method == "TradingSchedules":
            assert json.loads(req.content)["exchange"] == "MOEX"
            return httpx.Response(200, json={"exchanges": [{"days": [{"date": DAY}]}]})
        assert json.loads(req.content)["instrumentStatus"] == "INSTRUMENT_STATUS_ALL"
        if method == "Shares" and fault == "network":
            raise httpx.ConnectError(SECRET)
        item = dict(ticker="GLDRUBF" if method == "Futures" else "SBER",
                    uid="id", classCode="SPBFUT", initialMarginOnBuy={"units": "123"})
        if method == "Shares" and fault == "reflection":
            item["name"] = SECRET
        rows = [] if method == "Shares" and fault == "empty" else [item]
        return httpx.Response(200, json={"instruments": rows})

    def connect(mode):
        assert mode == "public_l2"
        return TInvest(SECRET, transport=httpx.MockTransport(handler), sleep=lambda _: None)

    monkeypatch.setattr(ref, "open_client", connect)
    assert ref.main(["--date", DAY, "--output-dir", "data/live_tinvest_ref/custom"]) == int(fault != "none")
    output = capsys.readouterr()
    assert SECRET not in output.out + output.err
    root = tmp_path / "data/live_tinvest_ref/custom"
    health = json.loads((root / "health_status.json").read_bytes())
    folder = Path(health["snapshot_dir"])
    meta = json.loads((folder / "meta.json").read_bytes())
    print(fault, calls, health["status"], meta["counts"])
    assert meta["status"] == health["status"] == ("ok" if fault == "none" else "error")
    assert meta["errors_count"] == int(fault != "none")
    assert folder.parent == root / DAY and meta["session_date_msk"] == DAY
    assert meta["started_at_utc"] <= meta["finished_at_utc"]
    assert meta["counts"]["futures"] == 1 and "GLDRUBF" in meta["highlights"]
    assert set(calls) == {"Shares", "Etfs", "Currencies", "Futures", "TradingSchedules"}
    assert len(calls) == (8 if fault == "network" else 5)
    assert not list(root.rglob("*.tmp"))
    assert SECRET not in json.dumps([health, meta])
    assert len(list(folder.glob("*.gz"))) == (5 if fault == "none" else 4)
    for file in folder.glob("*.gz"):
        raw = gzip.decompress(file.read_bytes())
        d = meta["datasets"][file.name.split(".")[0]]
        assert SECRET.encode() not in raw and hashlib.sha256(raw).hexdigest() == d["sha256"]
        assert meta["started_at_utc"] <= d["received_at_utc"] <= meta["finished_at_utc"]


def test_reference_traversal(tmp_path, monkeypatch):
    from trading_model.live import collect_tinvest_reference as ref

    monkeypatch.setattr(ref, "ROOT", tmp_path)
    for path in ("data/live_tinvest_ref/../other", str(tmp_path / "outside")):
        with pytest.raises(SystemExit):
            ref.main(["--output-dir", path])
    assert not list(tmp_path.iterdir())


def test_empty_hi2_and_missing_board(forward, monkeypatch):
    run, _, client, get = forward
    monkeypatch.setenv("MOEX_ALGOPACK_TOKEN", SECRET)

    def simulate(url, headers):
        if "/hi2." in url:
            return httpx.Response(200, json={"data": table("secid systime"),
                                            "data.cursor": table("INDEX TOTAL PAGESIZE", [0, 0, 1000])})
        if "ROPT" in url:
            return httpx.Response(200, json={"unexpected": table("SECID")})
        return get(url, headers)

    client.get.side_effect = simulate
    rc, meta = run("post_main")
    assert meta["algopack_status"] == "empty" and meta["algopack_errors"] == 0
    assert meta["datasets"]["algopack/eq_hi2_latest"]["max_systime"] is None
    assert rc == meta["errors_count"] == 1
    assert meta["datasets"]["forts_ropt"]["error"] == "MissingTable"


def test_reference_calendar_date_and_setup_failure(monkeypatch, tmp_path):
    from trading_model.live import collect_tinvest_reference as ref

    monkeypatch.setattr(ref, "ROOT", tmp_path)
    monkeypatch.delenv("TINVEST_HTTPS_PROXY", raising=False)
    monkeypatch.setenv("TINVEST_TOKEN", SECRET)
    monkeypatch.setattr(ref, "open_client", Mock(side_effect=BrokerError(SECRET)))
    assert ref.main(["--date", DAY]) == 1
    health = json.loads((tmp_path / "data/live_tinvest_ref/health_status.json").read_bytes())
    assert health["client_error"] and SECRET not in json.dumps(health)
    other = {"exchanges": [{"days": [{"date": "2026-12-29"}]}]}
    with pytest.raises(ValueError):
        ref.parse(json.dumps(other).encode(), "trading_schedules", DAY)


def test_reference_runner(tmp_path):
    import shutil
    import subprocess

    shell = shutil.which("powershell.exe") or shutil.which("pwsh")
    runner = tmp_path / "scripts/windows/run_tinvest_reference.ps1"
    runner.parent.mkdir(parents=True)
    shutil.copyfile(m.ROOT / "scripts/windows" / runner.name, runner)
    harness = tmp_path / "simulate.ps1"
    harness.write_text(r"""
$ErrorActionPreference = 'Stop'
$env:LOCALAPPDATA = $PWD.Path
$env:TINVEST_TOKEN = 'fixture'
function Get-TimeZone { [pscustomobject]@{Id='Russian Standard Time'} }
function New-ScheduledTaskPrincipal { 'principal' }
function New-ScheduledTaskSettingsSet { 'settings' }
function New-ScheduledTaskAction { param($Execute,$Argument); $Argument }
function New-ScheduledTaskTrigger { param([switch]$Weekly,$DaysOfWeek,$At); $At }
function Register-ScheduledTask {
    param($TaskName,$TaskPath,$Trigger,$Action)
    if ($TaskName -ne 'TInvestRef' -or $TaskPath -ne '\MLGeekForward\' -or
        $Trigger -ne '09:10' -or $Action -notmatch 'run_tinvest_reference.ps1') { throw 'spec' }
    Set-Content marker.txt 'simulated'
}
function py.exe {
    if ($args[-1] -ne 'trading_model.live.collect_tinvest_reference') { throw 'module' }
    $global:LASTEXITCODE = 0
}
& ./scripts/windows/run_tinvest_reference.ps1
if ($LASTEXITCODE -ne 0 -or (Test-Path marker.txt)) { throw 'run' }
if ($IsWindows -or $env:OS -eq 'Windows_NT') {
    & ./scripts/windows/run_tinvest_reference.ps1 -Install
    if (!(Test-Path marker.txt)) { throw 'install' }
}
""")
    subprocess.run([shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(harness)],
                   cwd=tmp_path, check=True)
    assert "--slot $Slot --extended" in (m.ROOT / "scripts/windows/run_moex_forward.ps1").read_text()


def test_invalid_algo_time(forward, monkeypatch):
    run, _, client, get = forward
    monkeypatch.setenv("MOEX_ALGOPACK_TOKEN", SECRET)

    def wrong_time(url, headers):
        if "/hi2." in url:
            return httpx.Response(200, json={
                "data": table("secid systime", ["A", DAY + " 18:47:01"], ["B", 5]),
                "data.cursor": table("INDEX TOTAL PAGESIZE", [0, 2, 1000])})
        return get(url, headers)

    client.get.side_effect = wrong_time
    rc, meta = run("post_evening")
    assert rc == 0 and meta["status"] == "ok" and meta["algopack_status"] == "error"
    assert meta["algopack_errors"] == 1
    assert meta["datasets"]["algopack/eq_hi2_latest"]["error"] == "InvalidSystime"


def test_algo_flag_pair(forward, monkeypatch):
    run, calls, _, _ = forward
    monkeypatch.setenv("MOEX_ALGOPACK_TOKEN", SECRET)
    for flags, n in [((), 0), (("--include-algopack",), 8)]:
        calls.clear()
        rc, meta = run("pre_open", *flags)
        requests = sum("datashop/" in url for url, _ in calls)
        print("pre_open", flags, requests, meta["algopack_status"])
        assert rc == 0 and requests == n
        assert meta["algopack_status"] == ("ok" if flags else "disabled")


def test_reference_input_pairs(tmp_path, monkeypatch):
    from trading_model.live import collect_tinvest_reference as ref

    monkeypatch.setattr(ref, "ROOT", tmp_path)
    monkeypatch.delenv("TINVEST_HTTPS_PROXY", raising=False)
    monkeypatch.setenv("TINVEST_TOKEN", SECRET)
    dates = []

    def handler(req):
        if req.url.path.endswith("TradingSchedules"):
            params = json.loads(req.content)
            dates.append(params["from"][:10])
            return httpx.Response(200, json={"exchanges": [{"days": [{"date": dates[-1]}]}]})
        return httpx.Response(200, json={"instruments": [{"uid": "id", "ticker": "SBER"}]})

    monkeypatch.setattr(ref, "open_client",
                        lambda mode: TInvest(SECRET, transport=httpx.MockTransport(handler)))
    for day, path in [(DAY, ref.BASE), ("2026-12-29", ref.BASE), (DAY, ref.BASE / "alt")]:
        args = ["--date", day]
        if path != ref.BASE:
            args += ["--output-dir", str(path)]
        assert ref.main(args) == 0
        data = json.loads((tmp_path / path / "health_status.json").read_bytes())
        dest = Path(data["snapshot_dir"]).parent.relative_to(tmp_path)
        print(day, path, dates[-1], dest)
        assert data["session_date_msk"] == dates[-1] == day
        assert dest == path / day
