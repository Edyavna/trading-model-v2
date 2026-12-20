import gzip
import hashlib
import io
import json
import ssl
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from trading_model.live import collect_moex_forward as m

TEST_PROXY = str(httpx.URL("http://127.0.0.1:3128", username="user", password="fixture-only"))
DATE = "Sun, 20 Dec 2026 12:00:00 GMT"
RAW = json.dumps(
    {
        "futoi": {
            "columns": ["ticker", "clgroup", "pos", "tradedate", "tradetime", "systime"],
            "data": [["MX", "YUR", 4, "d", "t", "s"], ["MX", "FIZ", -4, "d", "t", "s"]],
        },
        "securities": {"columns": ["SECID"], "data": [["X"]]},
        "marketdata": {
            "columns": ["SECID", "CURRENTVALUE", "LAST"],
            "data": [
                ["RUSFAR", 1, None],
                ["RVI", 2, None],
                ["IMOEX", 3, None],
                ["MCFTR", 4, None],
                ["LQDT", None, 5],
            ],
        },
    },
    indent=1,
).encode()


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    monkeypatch.setattr(
        "socket.create_connection", Mock(side_effect=AssertionError("network forbidden"))
    )
    monkeypatch.delenv("MOEX_HTTPS_PROXY", raising=False)
    monkeypatch.delenv("MOEX_ALGOPACK_TOKEN", raising=False)


@pytest.mark.parametrize("proxy", ["", TEST_PROXY], ids=["direct", "explicit_proxy"])
def test_tls(monkeypatch, proxy):
    monkeypatch.setenv("MOEX_HTTPS_PROXY", proxy)
    build = Mock()
    monkeypatch.setattr(httpx, "Client", build)
    m.opener(m.CA)
    build.assert_called_once()
    kw = build.call_args.kwargs
    assert kw["proxy"] == (proxy or None)
    assert kw["follow_redirects"] is False
    assert kw["trust_env"] is False
    assert kw["verify"].verify_mode == ssl.CERT_REQUIRED and kw["verify"].check_hostname
    assert kw["timeout"].read == 25 and kw["timeout"].connect == 20
    with pytest.raises(FileNotFoundError):
        m.opener(Path("missing.cer"))


def test_inputs(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(m, "ROOT", tmp_path)
    monkeypatch.setattr(m.time, "sleep", Mock())
    fail = False
    calls = []

    def get(url, headers):
        calls.append(url)
        assert headers == {}
        if fail and "RFUD" in url:
            return httpx.Response(429)
        r = io.BytesIO(
            b'{"securities":{"columns":[],"data":[]}}' if "TQTF" in url or "MX.json" in url else RAW
        )
        r.status_code = 200
        r.headers = {"Date": DATE}
        return r

    client = Mock()
    client.get.side_effect = get
    factory = Mock(return_value=client)
    monkeypatch.setattr(m, "opener", factory)

    def run(slot, *args):
        calls.clear()
        rc = m.main(["--slot", slot, "--ca-file", "custom.cer", *args])
        factory.assert_called_with(Path("custom.cer"))
        line = json.loads(capsys.readouterr().out)
        p = Path(line["snapshot_dir"])
        meta = json.loads((p / "meta.json").read_bytes())
        with capsys.disabled():
            print(slot, len(calls), rc, p.name, meta["errors_count"])
        return rc, p, meta

    rc, p, a = run("pre_open")
    assert rc == 0 and len(calls) == 7 and a["datasets"]["equities_tqtf"]["row_count"] == 0
    d = a["datasets"]["forts_rfud"]
    assert gzip.decompress((p / d["file"]).read_bytes()) == RAW
    assert hashlib.sha256(RAW).hexdigest() == d["sha256"] and d["server_date_header"] == DATE
    assert datetime.fromisoformat(d["received_at_utc"]).tzinfo
    assert a["highlights"] == {
        "MX": dict(
            tradedate="d",
            tradetime="t",
            systime="s",
            lag_calendar_days=None,
            groups_count=2,
            yur_pos=4,
            fiz_pos=-4,
        ),
        "forts_rfud": 1,
        "RUSFAR": 1,
        "RVI": 2,
        "IMOEX": 3,
        "MCFTR": 4,
        "LQDT": 5,
    }
    fail = True
    rc, q, b = run("pre_open")
    assert b["highlights"]["forts_rfud"] is None
    assert q != p and json.loads((p / "meta.json").read_bytes()) == a
    assert rc == b["errors_count"] == 1 and (q / "fx_cets.json.gz").exists()
    assert b["datasets"]["forts_rfud"]["http_status"] == 429 and m.time.sleep.call_count == 2
    assert (
        json.loads((q.parents[2] / "health_status-pre_open.json").read_bytes())["last_ok_utc"]
        == a["finished_at_utc"]
    )
    fail = False
    for slot, args in [("post_evening", []), ("smoke", ["--include-intraday"])]:
        rc, r, c = run(slot, "--date", "2026-12-20", "--output-dir", "data/live_moex/sub", *args)
        assert rc == 0 and len(calls) == 19 and r.parents[2].name == "sub"
        assert c["datasets"]["futoi_intraday/MX"]["row_count"] == 0
        assert all(
            "from=2026-12-20&till=2026-12-20" in url and "latest" not in url for url in calls[7:]
        )
    with pytest.raises(SystemExit):
        m.main(["--slot", "smoke", "--output-dir", "data/other"])


def test_variations(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(m, "ROOT", tmp_path)
    client = Mock()

    def response(url, headers):
        r = io.BytesIO(RAW)
        r.status_code = 200
        r.headers = {}
        return r

    client.get.side_effect = response
    factory = Mock(return_value=client)
    monkeypatch.setattr(m, "opener", factory)

    def sample(*options):
        client.reset_mock()
        assert m.main(["--slot", "smoke", *options]) == 0
        path = Path(json.loads(capsys.readouterr().out)["snapshot_dir"])
        ca = factory.call_args.args[0]
        urls = [call.args[0] for call in client.get.call_args_list]
        with capsys.disabled():
            print(
                "smoke",
                options,
                ca.name,
                path.parents[2].name,
                path.parent.parent.name,
                len(urls),
                urls[-1].split("?")[-1],
            )
        return ca, path.parents[2].name, path.parent.parent.name, urls

    base = sample()
    assert base[0] == m.CA and len(base[3]) == 7
    assert sample("--ca-file", "other.cer")[0] == Path("other.cer")
    assert base[1] == "live_moex" and sample("--output-dir", "data/live_moex/custom")[1] == "custom"
    extra = sample("--include-intraday")
    assert extra[3][:7] == base[3] and len(extra[3]) == 19
    for day in ("2026-12-17", "2026-12-18"):
        _, _, folder, urls = sample("--include-intraday", "--date", day)
        assert folder == day and all(f"from={day}&till={day}" in u for u in urls[7:])


def test_runner(tmp_path):
    import shutil
    import subprocess

    shell = shutil.which("powershell.exe") or shutil.which("pwsh")
    runner = tmp_path / "scripts/windows/run_moex_forward.ps1"
    runner.parent.mkdir(parents=True)
    shutil.copyfile(m.ROOT / "scripts/windows/run_moex_forward.ps1", runner)
    helper = "save_moex_algopack_token.ps1"
    shutil.copyfile(m.ROOT / "scripts/windows" / helper, runner.parent / helper)
    harness = r"""
    $env:LOCALAPPDATA=$PWD.Path
    $env:MOEX_ALGOPACK_TOKEN=$null
    if ($env:OS -eq 'Windows_NT') {
        & ./scripts/windows/save_moex_algopack_token.ps1 -SecureToken ([Net.NetworkCredential]::new('', 'synthetic-only').SecurePassword)
    } else {
        New-Item -ItemType Directory ml-geek -Force | Out-Null
        New-Item -ItemType File ml-geek/MoexAlgoPackToken.xml -Force | Out-Null
        function Import-Clixml { [pscredential]::new('test',([Net.NetworkCredential]::new('', 'synthetic-only').SecurePassword)) }
    }
    if (Test-Path wait.txt) { $env:MOEX_ALGOPACK_TOKEN='override-only' }
    $before=$env:MOEX_ALGOPACK_TOKEN
    function Get-Command { [pscustomobject]@{Source='fake'} }
    function Start-Process {
        param($FilePath,$ArgumentList,$WorkingDirectory,$WindowStyle,[switch]$PassThru,$RedirectStandardOutput)
        $expected=if ($before) { $before } else { 'synthetic-only' }
        if ($env:MOEX_ALGOPACK_TOKEN -ne $expected) { throw 'missing child credential' }
        Set-Content -LiteralPath $RedirectStandardOutput -Value $ArgumentList
        $obj=[pscustomobject]@{ExitCode=0;Id=0}
        Add-Member -InputObject $obj -MemberType ScriptMethod -Name WaitForExit -Value {
            if ($args.Count) {
                Set-Content -LiteralPath wait.txt -Value $args[0]
                return $args[0] -eq 900000
            }
        }
        return $obj
    }
    function taskkill.exe { Set-Content -LiteralPath timeout.txt -Value simulated }
    & ./scripts/windows/run_moex_forward.ps1 -Slot post_main
    if ($before -ne $env:MOEX_ALGOPACK_TOKEN) { exit 91 }
    exit $LASTEXITCODE
    """
    for option, ms, code in [("", 900000, 0), (" -MaxRuntimeMin 2", 120000, 124)]:
        script = tmp_path / "harness.ps1"
        script.write_text(harness.replace("-Slot post_main", "-Slot post_main" + option))
        result = subprocess.run(
            [
                shell,
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script),
            ],
            cwd=tmp_path,
            check=False,
        )
        wait = int((tmp_path / "wait.txt").read_text())
        print("runner", option, wait, result.returncode)
        assert (wait, result.returncode) == (ms, code)
        assert (tmp_path / "timeout.txt").exists() == (code == 124)
    log = next(tmp_path.glob("logs/moex_forward/*/post_main.log")).read_text(encoding="utf-8-sig")
    assert "synthetic-only" not in log and "override-only" not in log
    assert "--slot post_main" in log and "exit=124" in log


def test_missing_tables():
    for table, expected in [
        ({}, None),
        ({"securities": {"columns": [], "data": []}}, 0),
        ({"securities": {"columns": ["SECID"], "data": [["A"], ["B"]]}}, 2),
    ]:
        summary = m.highlights({"forts_rfud": table})
        assert summary["forts_rfud"] == expected
        assert summary["MX"]["groups_count"] is None


@pytest.mark.parametrize(
    "value,source",
    [(None, "iss_public"), ("  ", "iss_public"), ("  mock-credential  ", "algopack_apim")],
)
def test_auth(tmp_path, monkeypatch, capsys, value, source):
    monkeypatch.setattr(m, "ROOT", tmp_path)
    if value is not None:
        monkeypatch.setenv("MOEX_ALGOPACK_TOKEN", value)
    calls = []

    def get(url, headers):
        calls.append((url, headers.get("Authorization")))
        r = io.BytesIO(RAW.replace(b'"d"', b'"2026-12-18"'))
        r.status_code = 200
        r.headers = {}
        return r

    client = Mock()
    client.get.side_effect = get
    monkeypatch.setattr(m, "opener", lambda ca: client)
    assert m.main(["--slot", "smoke", "--include-intraday", "--date", "2026-12-20"]) == 0
    captured = capsys.readouterr()
    assert "mock-credential" not in captured.out + captured.err
    p = Path(json.loads(captured.out)["snapshot_dir"])
    meta = json.loads((p / "meta.json").read_bytes())
    assert meta["futoi_source"] == source
    assert meta["highlights"]["MX"]["lag_calendar_days"] == 2
    assert len(calls) == 19
    auth = 0
    for url, header in calls:
        if source == "algopack_apim" and "/futoi/" in url:
            assert url.startswith("https://apim.moex.com/iss/analyticalproducts/futoi/securities")
            assert header == "Bearer mock-credential"
            auth += 1
        else:
            assert url.startswith("https://iss.moex.com/iss/") and header is None
    assert auth == (13 if source == "algopack_apim" else 0)
    for file in (p / "meta.json", p.parents[2] / "health_status-smoke.json"):
        assert b"mock-credential" not in file.read_bytes()
    print(source, auth, len(calls) - auth)


def test_error_table(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(m, "ROOT", tmp_path)
    bad = b'{"ok":{"columns":[],"data":[]},"problem":{"columns":["ERROR_MESSAGE"],"data":[["denied"]]}}'

    def get(url, headers):
        r = io.BytesIO(bad if "latest" in url else RAW)
        r.status_code = 200
        r.headers = {}
        return r

    client = Mock()
    client.get.side_effect = get
    monkeypatch.setattr(m, "opener", lambda ca: client)
    assert m.main(["--slot", "pre_open"]) == 1
    p = Path(json.loads(capsys.readouterr().out)["snapshot_dir"])
    meta = json.loads((p / "meta.json").read_bytes())
    d = meta["datasets"]["futoi_all_latest"]
    assert meta["errors_count"] == 1 and d["error"] == "MoexApiError"
    assert (
        d["tables"] == {"ok": 0, "problem": 1}
        and gzip.decompress((p / d["file"]).read_bytes()) == bad
    )
    assert meta["highlights"]["MX"]["lag_calendar_days"] is None


def test_echo(tmp_path):
    r = io.BytesIO(b"synthetic-reflection")
    r.status_code = 200
    r.headers = {"Date": "synthetic-reflection"}
    client = Mock()
    client.get.return_value = r
    d, obj = m.collect(
        client, tmp_path, "futoi_all_latest", m.ISS + m.FUTOI + ".json", "synthetic-reflection"
    )
    assert d["error"] and not obj and "synthetic-reflection" not in json.dumps(d)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "body",
    [
        rb'{"synthetic\u002dreflection":{"columns":[],"data":[]}}',
        rb'{"futoi":{"columns":["ticker"],"data":[["synthetic\u002dreflection"]]}}',
    ],
)
def test_escaped_echo(tmp_path, body):
    r = io.BytesIO(body)
    r.status_code = 200
    r.headers = {}
    client = Mock()
    client.get.return_value = r
    d, obj = m.collect(
        client, tmp_path, "futoi_all_latest", m.ISS + m.FUTOI + ".json", "synthetic-reflection"
    )
    assert d["error"] and not obj and "synthetic-reflection" not in json.dumps(d)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "session,trade,expected",
    [
        ("2026-12-20", "2026-12-20", 0),
        ("2026-12-20", "2026-12-21", -1),
        ("2027-01-01", "2026-12-31", 1),
        ("2024-03-01", "2024-02-28", 2),
    ],
)
def test_lag_boundaries(session, trade, expected):
    data = {
        "futoi_all_latest": {"futoi": {"columns": ["ticker", "tradedate"], "data": [["MX", trade]]}}
    }
    lag = m.highlights(data, session)["MX"]["lag_calendar_days"]
    print(session, trade, lag)
    assert lag == expected


def test_real_exit_code(tmp_path):
    import shutil
    import subprocess
    import sys

    shell = shutil.which("powershell.exe") or shutil.which("pwsh")
    runner = tmp_path / "scripts/windows/run_moex_forward.ps1"
    runner.parent.mkdir(parents=True)
    shutil.copyfile(m.ROOT / "scripts/windows/run_moex_forward.ps1", runner)
    harness = tmp_path / "exit.ps1"
    harness.write_text(r"""
param($python, $expected)
$env:LOCALAPPDATA=$PWD.Path
function Get-Command { [pscustomobject]@{Source='fake'} }
function Start-Process {
    param($FilePath,$ArgumentList,$WorkingDirectory,$WindowStyle,[switch]$PassThru,$RedirectStandardOutput)
    $arguments = '-c "import time,sys;time.sleep(0.3);sys.exit(' + $expected + ')"'
    Microsoft.PowerShell.Management\Start-Process -FilePath $python -ArgumentList $arguments -PassThru -RedirectStandardOutput $RedirectStandardOutput -NoNewWindow
}
& ./scripts/windows/run_moex_forward.ps1 -Slot smoke
exit $LASTEXITCODE
""")
    for code in (0, 7):
        result = subprocess.run(
            [
                shell,
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(harness),
                sys.executable,
                str(code),
            ],
            cwd=tmp_path,
            check=False,
        )
        print("child", code, "runner", result.returncode)
        assert result.returncode == code


@pytest.mark.parametrize("mode", ["direct", "explicit_proxy"])
def test_forward_route(tmp_path, monkeypatch, capsys, mode):
    monkeypatch.setattr(m, "ROOT", tmp_path)
    monkeypatch.setattr(m.time, "sleep", Mock())
    monkeypatch.setenv("MOEX_ALGOPACK_TOKEN", "test-bearer")
    secret = "fixture-only"
    proxy = "http://user:" + secret + "@127.0.0.1:3128"
    monkeypatch.setenv("MOEX_HTTPS_PROXY", proxy if mode == "explicit_proxy" else "")
    factory = Mock()
    monkeypatch.setattr(httpx, "Client", factory)
    get = factory.return_value.get
    get.side_effect = [httpx.ConnectError(proxy), httpx.Response(200, content=RAW)] + [
        httpx.Response(200, content=RAW) for _ in range(6)
    ]
    assert m.main(["--slot", "smoke"]) == 0
    assert factory.call_count == 2
    for call in get.call_args_list:
        url = call.args[0]
        assert call.kwargs["headers"].get("Authorization") == (
            "Bearer test-bearer" if url.startswith(m.APIM + m.FUTOI) else None
        )
    summary = json.loads(capsys.readouterr().out)
    assert summary["transport_mode"] == mode and summary["retries"] == 1
    with capsys.disabled():
        print(mode, summary["retries"])
    if mode == "explicit_proxy":
        for r in [
            httpx.Response(200, content=RAW, headers={"Date": secret}),
            httpx.Response(200, json={"echo": proxy}),
            httpx.Response(200, content=b'{"echo":"fixture\\u002donly"}'),
        ]:
            get.side_effect = None
            get.return_value = r
            assert m.main(["--slot", "smoke"]) == 1
            output = capsys.readouterr()
            folder = Path(json.loads(output.out)["snapshot_dir"])
            assert not list(folder.glob("*.gz"))
            assert secret not in output.out + output.err
        for f in tmp_path.rglob("*.json"):
            assert secret not in f.read_text() and "test-bearer" not in f.read_text()


def test_forward_private_errors(monkeypatch):
    proxy = TEST_PROXY
    monkeypatch.setenv("MOEX_HTTPS_PROXY", proxy)
    factory = Mock(side_effect=ValueError(proxy))
    monkeypatch.setattr(httpx, "Client", factory)
    with pytest.raises(ValueError) as err:
        m.opener(m.CA)
    assert proxy not in str(err.value) and "fixture-only" not in str(err.value)
    factory.side_effect = None
    factory.return_value.get.side_effect = httpx.ProxyError(proxy)
    with pytest.raises(ConnectionError) as err:
        m.opener(m.CA).get(m.ISS, {})
    assert "fixture-only" not in str(err.value) and err.value.__context__ is None


@pytest.mark.parametrize(
    "streams,expected", [("AA", 1), ("AB", 2), ("ABA", 2), ("?", None), ("A?", None)]
)
def test_stream_count(monkeypatch, streams, expected):
    from scripts.collectors import download_algopack_eq_dev as eq

    monkeypatch.setenv("MOEX_ALGOPACK_TOKEN", "test-bearer")
    factory = Mock()
    monkeypatch.setattr(httpx, "Client", factory)
    pool = {"A": object(), "B": object()}
    for client in (m.opener(m.CA), eq.API()):
        for key in streams:
            ext = {"network_stream": pool[key]} if key in pool else {}
            factory.return_value.get.return_value = httpx.Response(200, json={}, extensions=ext)
            if isinstance(client, eq.API):
                client.page("obstats", "SBER", eq.START, eq.START, 0)
            else:
                client.get(m.ISS, {})
        print(type(client).__name__, streams, client.connections)
        assert client.connections == expected
