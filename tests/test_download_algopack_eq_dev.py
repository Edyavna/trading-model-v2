import json
import shutil
import ssl
import subprocess
from pathlib import Path
from unittest.mock import Mock

import httpx
import polars as pl
import pytest

from scripts.collectors import download_algopack_eq_dev as eq

T, B = "tradestats", "obstats"
D = "2025-12-15"
S = "SBER"


def bar(clock="10:00:00", v=1):
    return dict.fromkeys(eq.TRADE + eq.BOOK, v) | dict(
        secid=S, tradedate=D, tradetime=clock, systime=D + " " + clock
    )


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setenv("MOEX_ALGOPACK_TOKEN", "dummy-secret")
    factory = Mock()
    monkeypatch.setattr(httpx, "Client", factory)
    with eq.API() as a:
        yield a, factory


@pytest.mark.parametrize("day", ["2022-03-27", "2026-01-01", "2026-05-01"])
def test_bounds(api, day):
    a, f = api
    for start, end in [(day, D), (D, day), (day, day)]:
        with pytest.raises(ValueError):
            a.fetch(T, S, start, end)
    f.return_value.get.assert_not_called()


def page(rows, total=1, start=0):
    return httpx.Response(
        200,
        json={
            "data": {"columns": list(bar()), "data": [list(r.values()) for r in rows]},
            "data.cursor": {
                "columns": ["INDEX", "TOTAL", "PAGESIZE"],
                "data": [[start, total, 1000]],
            },
        },
    )


def test_transport(api, monkeypatch):
    a, f = api
    kw = f.call_args.kwargs
    assert kw["trust_env"] is kw["follow_redirects"] is False
    assert kw["verify"].verify_mode == ssl.CERT_REQUIRED and kw["verify"].check_hostname
    assert kw["timeout"].connect == 20 and kw["timeout"].read == 30
    for bad in ["../bad", "//evil", "x?x", "https://bad"]:
        with pytest.raises(ValueError):
            a.fetch(T, bad, D, D)
    with pytest.raises(ValueError):
        a.fetch("//evil", S, D, D)
    get = f.return_value.get
    get.assert_not_called()
    monkeypatch.setattr(eq.time, "sleep", lambda n: None)
    get.side_effect = [
        httpx.ConnectTimeout("timeout"),
        httpx.Response(429),
        httpx.Response(503),
        page([bar()]),
        page([], 1, 1),
    ]
    assert len(a.fetch(T, S, D, D)[0]) == 1
    assert f.call_count == 4
    for call in get.call_args_list:
        assert call.args[0] == "https://apim.moex.com/iss/datashop/algopack/eq/tradestats/SBER.json"
        assert call.kwargs["headers"]["Authorization"] == "Bearer dummy-secret"


def test_errors(api):
    a, f = api
    for body in [{"x": {"columns": ["ERROR_MESSAGE"]}}, {"echo": "dummy-secret"}]:
        f.return_value.get.return_value = httpx.Response(200, json=body)
        with pytest.raises(ValueError) as err:
            a.fetch(T, S, D, D)
        assert "dummy-secret" not in str(err.value)
    f.return_value.get.return_value = page([], 10)
    with pytest.raises(ValueError):
        a.fetch(T, S, D, D)


def test_pages(api):
    a, f = api
    rows = [bar(f"{i // 60:02}:{i % 60:02}:00") for i in range(1000)]
    get = f.return_value.get
    get.side_effect = [page(rows, 1000), page([], 1000, 1000)]
    assert len(a.fetch(T, S, D, D)[0]) == 1000
    assert [x.kwargs["params"]["start"] for x in get.call_args_list] == [0, 1000]


def test_math():
    rows = [
        bar("18:40:01", 10),
        bar("18:40:00", 3),
        bar() | dict(val_s=3, trades_s=0),
        bar("09:59:59", 0),
    ]
    t = eq.daily(T, rows).to_dicts()[0]
    assert (
        t["all_bars"],
        t["main_bars"],
        t["main_first_tradetime"],
        t["main_last_tradetime"],
        t["all_max_systime"],
    ) == (4, 2, "10:00:00", "18:40:00", D + " 18:40:01")
    assert (
        t["main_val_b"],
        t["main_val_s"],
        t["main_avg_s"],
        t["main_avg_b"],
        t["main_imbalance"],
        t["main_disb_mean"],
    ) == (4, 6, 2, 1, -0.2, 2)
    assert t["all_vol_s"] == 14 and t["main_trades_b"] == 4
    z = eq.daily(T, [bar("09:00:00", 0)]).to_dicts()[0]
    assert z["all_avg_s"] is z["all_imbalance"] is None and z["main_bars"] == 0
    b = eq.daily(B, rows).to_dicts()[0]
    for key in eq.BOOK:
        assert b["main_" + key + "_mean"] == (3 if key == "val_s" else 2)
        assert b["all_" + key + "_median"] == (3 if key == "val_s" else 2)
    assert b["all_spread_bbo_mean"] == 3.5
    assert eq.daily(T, rows[::-1]).equals(eq.daily(T, rows))


def test_cli_resume_build(tmp_path, monkeypatch, api):
    a, f = api
    monkeypatch.setattr(eq, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(eq, "OUT", tmp_path)
    pl.DataFrame(
        {
            "secid": [S, S, "GAZP"],
            "liquidity_rank": [1, 1, 41],
            "effective_date": ["2022-03-24", "2025-12-01", D],
        }
    ).write_parquet(tmp_path / "universe_pit.parquet")
    assert eq.pairs() == [(S, "2022-03"), (S, "2025-11"), (S, "2025-12")]
    assert eq.bounds("2022-03") == ("2022-03-28", "2022-03-31")
    for m in ["2022-02", "2026-01"]:
        with pytest.raises(ValueError):
            eq.bounds(m)
    get = f.return_value.get
    get.side_effect = [page([bar()]), page([], 1, 1), page([], 0)]
    args = ["--backfill", "--tickers", S, "--months", "2025-12", "--max-tasks", "1"]
    for _ in range(3):
        eq.main(args)
    assert get.call_count == 3
    assert json.loads((eq.CACHE / B / S / "2025-12.meta.json").read_text())["status"] == "empty"
    eq.main(["--build"])
    path = tmp_path / "algopack_tradestats_daily.parquet"
    assert pl.read_parquet(path)["all_val_b"][0] == 1
    assert pl.read_parquet(tmp_path / "algopack_obstats_daily.parquet").is_empty()
    cp = eq.CACHE / T / S / "2025-12.parquet"
    pl.concat([pl.read_parquet(cp)] * 2).write_parquet(cp)
    with pytest.raises(ValueError):
        eq.main(["--build"])
    cp.unlink()
    get.side_effect = [page([bar(v=2)]), page([], 1, 1)]
    eq.main(args)
    eq.main(["--build", "--products", T])
    print("val_b", 1, pl.read_parquet(path)["all_val_b"][0])
    assert pl.read_parquet(path)["all_val_b"][0] == 2


def test_market():
    runner = Path("scripts/windows/run_algopack_dev_backfill.ps1")
    code = runner.read_text()
    assert "Russian Standard Time" in code and "finally" in code
    shell = shutil.which("pwsh") or shutil.which("powershell")
    if shell:
        check = code[code.index("function Test-Market") : code.index("# Clock")]
        result = subprocess.check_output(
            [
                shell,
                "-NoProfile",
                "-Command",
                check
                + """
foreach($d in '2025-12-15 09:19','2025-12-15 09:20','2025-12-19 20:15','2025-12-19 20:16','2025-12-20 12:00'){Test-Market ([datetime]$d)}
""",
            ],
            text=True,
        )
        assert result.split() == ["False", "True", "True", "False", "False"]


def test_duplicate_and_outside():
    for rows in [
        [bar(), bar()],
        [bar() | dict(tradedate="2026-01-01")],
        [bar() | dict(tradedate="2022-03-27")],
    ]:
        with pytest.raises(ValueError):
            eq.validate(pl.DataFrame(rows))


def test_probe(api, capsys):
    a, f = api
    f.return_value.get.side_effect = [page([], 0) for _ in range(6)]
    eq.main(["--probe"])
    report = json.loads(capsys.readouterr().out)
    for p in (T, B):
        assert list(report[p]) == list(eq.DATES)
        assert report[p][D]["rows"] == 0 and report[p][D]["secid"] == S


def test_limits(api, monkeypatch):
    a, f = api
    delays = []
    monkeypatch.setattr(eq.time, "sleep", delays.append)
    get = f.return_value.get
    get.return_value = httpx.Response(302, headers={"Location": "https://example.com"})
    with pytest.raises(ValueError):
        a.fetch(T, S, D, D)
    assert get.call_count == 1
    get.side_effect = ssl.SSLError("test")
    with pytest.raises(RuntimeError):
        a.fetch(T, S, D, D)
    assert delays == [1, 2, 4, 8] and get.call_count == 6


def test_book_sensitivity():
    for product, field in [(B, "all_imbalance_val_mean"), (T, "all_disb_mean")]:
        values = [eq.daily(product, [bar(v=x)])[field][0] for x in (0, 1, -1)]
        print(field, values)
        assert values == [0, 1, -1]
    for b, s, expected in [(1, 0, 1), (0, 1, -1), (1, 1, 0), (0, 0, None)]:
        assert eq.daily(T, [bar() | dict(val_b=b, val_s=s)])["all_imbalance"][0] == expected


def test_fractional():
    r = bar() | dict(val_b=1.75, val_s=None, disb=None)
    t = eq.daily(T, [r]).to_dicts()[0]
    print("fraction", t["all_val_b"], t["all_avg_b"])
    assert t["all_val_b"] == t["all_avg_b"] == 1.75
    assert t["all_val_s"] is t["all_imbalance"] is t["all_avg_s"] is t["all_disb_mean"] is None
    assert eq.daily(T, [r, bar("11:00:00")])["main_val_s"][0] is None
    assert eq.daily(B, [bar() | dict(levels_b=None)])["main_levels_b_mean"][0] is None


def test_filter_changes(tmp_path, monkeypatch, api):
    monkeypatch.setattr(eq, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(eq, "OUT", tmp_path)
    pl.DataFrame(
        {"secid": [S, "LKOH"], "liquidity_rank": [1, 2], "effective_date": [D, D]}
    ).write_parquet(tmp_path / "universe_pit.parquet")
    get = api[1].return_value.get
    get.return_value = page([], 0)
    for s, m, p in [
        (S, "2025-12", T),
        ("LKOH", "2025-12", T),
        ("LKOH", "2025-11", T),
        ("LKOH", "2025-11", B),
    ]:
        get.reset_mock()
        eq.main(["--backfill", "--tickers", s, "--months", m, "--products", p])
        get.assert_called_once()
        url = get.call_args.args[0]
        start = get.call_args.kwargs["params"]["from"]
        print(url, start)
        assert url.endswith(f"/{p}/{s}.json") and start == m + "-01"


def test_runner_override():
    shell = shutil.which("pwsh") or shutil.which("powershell")
    code = Path("scripts/windows/run_algopack_dev_backfill.ps1").read_text()
    assert "if ((Test-Market $now) -and !$AllowMarketHours)" in code
    if shell:
        # Substitute a fixed clock and a harmless command before any credential access.
        prefix = code[: code.index("$root =")]
        clock = next(line for line in prefix.splitlines() if line.startswith("$now ="))
        body = (
            prefix.replace(clock, "$now = [datetime]'2025-12-15 12:00'") + "Write-Output 'started'"
        )
        script = (
            "$runner = {"
            + body
            + "}\ntry { & $runner --probe } catch { 'blocked' }\n& $runner -AllowMarketHours --probe"
        )
        output = subprocess.check_output([shell, "-NoProfile", "-Command", script], text=True)
        print(output)
        assert output.split() == ["blocked", "started"]


def test_task_budget(tmp_path, monkeypatch, api):
    monkeypatch.setattr(eq, "OUT", tmp_path)
    pl.DataFrame({"secid": [S], "liquidity_rank": [1], "effective_date": [D]}).write_parquet(
        tmp_path / "universe_pit.parquet"
    )
    get = api[1].return_value.get
    get.return_value = page([], 0)
    for n in (1, 2):
        monkeypatch.setattr(eq, "CACHE", tmp_path / f"cache{n}")
        get.reset_mock()
        eq.main(["--backfill", "--max-tasks", str(n)])
        count = len(list(eq.CACHE.glob("*/*/*.parquet")))
        print("max_tasks", n, "new checkpoints", count, "requests", get.call_count)
        assert count == get.call_count == n
    with pytest.raises(ValueError):
        eq.main(["--backfill", "--max-tasks", "0"])


@pytest.mark.parametrize("field,bad", [("tradetime", "18:5:00"), ("systime", D + " 8:05:00")])
def test_strict_stamps(api, field, bad):
    a, f = api
    rows = [bar("18:05:00"), bar("18:10:00") | {field: bad}]
    f.return_value.get.side_effect = [page(rows, 2), page([], 2, 2)]
    with pytest.raises(ValueError):
        a.fetch(T, S, D, D)
    with pytest.raises(ValueError):
        eq.daily(T, rows)


def test_whole_rubles(tmp_path):
    path = tmp_path / T / S / "2025-12.parquet"
    path.parent.mkdir(parents=True)
    df = eq.daily(T, [bar()])
    df.cast({k: pl.Int64 for k in df.columns if "_val_" in k}).write_parquet(path)
    path.with_suffix(".meta.json").write_text(
        json.dumps(dict(task=[T, S, "2025-12"], status="ok", sha256=eq.digest(path)))
    )
    restored = eq.read(path)
    assert restored.schema == df.schema and restored.equals(df)


@pytest.mark.parametrize("mode", ["direct", "explicit_proxy"])
def test_eq_route(monkeypatch, capsys, mode):
    secret = "fixture-only"
    proxy = "http://user:" + secret + "@127.0.0.1:3128"
    monkeypatch.setenv("MOEX_HTTPS_PROXY", proxy if mode == "explicit_proxy" else "")
    monkeypatch.setenv("MOEX_ALGOPACK_TOKEN", "test-bearer")
    factory = Mock()
    monkeypatch.setattr(httpx, "Client", factory)
    get = factory.return_value.get
    get.return_value = page([], 0)
    eq.main(["--probe"])
    out = capsys.readouterr()
    assert json.loads(out.out)["transport_mode"] == mode
    assert factory.call_args.kwargs["proxy"] == (proxy if mode == "explicit_proxy" else None)
    assert secret not in out.out + out.err
    print(mode, get.call_count)
    if mode == "explicit_proxy":
        with eq.API() as api:
            for resp in [
                httpx.Response(200, json={"echo": proxy}),
                httpx.Response(200, json={"echo": secret}),
                httpx.Response(200, headers={"Date": secret}),
            ]:
                get.return_value = resp
                with pytest.raises(ValueError) as err:
                    api.fetch(T, S, D, D)
                assert secret not in str(err.value)
        factory.side_effect = ValueError(proxy)
        with pytest.raises(ValueError) as err:
            eq.API()
        assert secret not in str(err.value)


@pytest.mark.parametrize("runner", ["run_moex_forward", "run_algopack_dev_backfill"])
def test_proxy_runner(tmp_path, runner):
    shell = shutil.which("powershell.exe") or shutil.which("pwsh")
    assert shell
    code = Path("scripts/windows/" + runner + ".ps1").read_text()
    # Replace only the actual launcher, leaving the environment and finally intact.
    if runner == "run_moex_forward":
        code = code.replace("    $launcher =", "    $code=0; return\n    $launcher =")
        marker = "    $code=0; return"
        flags = "-Slot smoke"
    else:
        marker = "    $p = [Diagnostics.Process]::Start($info)"
        flags = "-AllowMarketHours --build"
    code = code.replace(
        marker,
        "    [IO.File]::WriteAllText((Join-Path $PWD 'seen'),[string]$env:MOEX_HTTPS_PROXY); return",
    )
    path = tmp_path / "scripts/windows/test.ps1"
    path.parent.mkdir(parents=True)
    path.write_text(code)
    harness = tmp_path / "test.ps1"
    harness.write_text(
        r"""
$env:LOCALAPPDATA=$PWD.Path
New-Item -ItemType Directory ml-geek | Out-Null
function Get-Command { [pscustomobject]@{Source='fake'} }
'{"MOEX_HTTPS_PROXY":"local-fixture"}' | Set-Content ml-geek/live_env.json
foreach($initial in $null,'override'){
 $env:MOEX_HTTPS_PROXY=$initial
 & ./scripts/windows/test.ps1 FLAGS
 if($env:MOEX_HTTPS_PROXY -ne $initial){exit 7}
 $actual=Get-Content seen -Raw
 if($initial -and $actual -ne 'override'){exit 8}
 if(!$initial -and $actual -ne 'local-fixture'){exit 9}
}
""".replace("FLAGS", flags)
    )
    result = subprocess.run(
        [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(harness)],
        cwd=tmp_path,
        capture_output=True,
    )
    assert result.returncode == 0
    assert b"local-fixture" not in result.stdout + result.stderr
    print(runner, "loaded override restored")


def test_algopack_manifest(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path("scripts/collectors").resolve()))
    import build_data_manifest as manifest

    out = tmp_path / "data/processed"
    out.mkdir(parents=True)
    monkeypatch.setattr(manifest, "ROOT", tmp_path)
    monkeypatch.setattr(manifest, "OUT", out)

    def forbidden(*args):
        raise AssertionError("Price analysis is outside the inventory")

    monkeypatch.setattr(manifest, "universe", forbidden)
    monkeypatch.setattr(manifest, "gaps", forbidden)
    report = out / "archive_quality_report.json"
    report.write_bytes(b"untouched")
    commands = ("download_algopack_eq_dev.py --backfill", "download_algopack_eq_dev.py --build")
    names = ["algopack_tradestats_daily", "algopack_obstats_daily"]
    base = {"path": "data/processed/old.parquet", "kind": "daily_or_reference", "rows": 7}
    target = out.parent / "manifest.json"
    target.write_text(json.dumps({"version": 1, "files": [base]}))
    sample = out / "algopack/tradestats/2024-10-15-SBER.parquet"
    sample.parent.mkdir(parents=True)
    pl.DataFrame({"n": [1]}).write_parquet(sample)
    with pytest.raises(FileNotFoundError):
        manifest.main(register_algopack_eq=True)
    assert json.loads(target.read_bytes())["files"] == [base]
    for size in (1, 2):
        for name in names:
            assert manifest.DAILY[name] == commands
            pl.DataFrame({"n": range(size)}).write_parquet(out / f"{name}.parquet")
        manifest.main(register_algopack_eq=True)
        files = json.loads(target.read_bytes())["files"]
        assert len(files) == 3 and files[0] == base
        for name in names:
            entry, = (r for r in files if r["path"] == f"data/processed/{name}.parquet")
            print(name, entry["rows"], len(files))
            assert entry["commands"] == [f"uv run --locked python scripts/collectors/{c}" for c in commands]
            assert entry["rows"] == size and entry["sha256"] == eq.digest(out / f"{name}.parquet")
        assert report.read_bytes() == b"untouched"
