import importlib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HEADER = "---\ndate: 2026-01-01\ndate_kind: created\nupdated: 2026-01-02\n---\n"


@pytest.fixture
def guard(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    return importlib.import_module("check_agent_guardrails")


@pytest.mark.parametrize(
    "code",
    [
        "def simulate(): pass",
        "for trade in trades:\n cash -= cost\n positions[t] += quantity",
        "while active:\n self.cash += pnl",
        "open('data/lockbox/x')",
        "Path('data') / 'lockbox'",
        "read('data/lock' + 'box')",
    ],
)
def test_forbidden(guard, code):
    assert list(guard.code_errors("experiments/a.py", code))


def test_clean(guard):
    assert not list(guard.code_errors("experiments/a.py", "for row in positions: print(row)"))
    assert not list(guard.code_errors("src/trading_model/a.py", "def simulate(): pass"))
    assert list(guard.code_errors("src/trading_model/a.py", "open('data/lockbox/x')"))
    assert not list(guard.audit(ROOT))


@pytest.mark.parametrize(
    "bad",
    [
        "",
        HEADER.replace("01-01", "02-30"),
        HEADER.replace("01-02", "01-00"),
        HEADER.replace("01-02", "01-01").replace("date: 2026", "date: 2027"),
        HEADER.replace("updated", "other"),
        HEADER.replace("date_kind", "date"),
        HEADER.replace("created", "[]"),
        HEADER[:-4],
    ],
)
def test_header(guard, bad):
    assert not guard.valid_header(bad)
    assert guard.valid_header(HEADER)


@pytest.mark.parametrize(
    "target",
    [
        "missing.md",
        "data/a.json",
        "artifacts/x",
        "experiments/registry.csv",
        "C:/foo",
        "/home/me",
        "../ml-geek/file",
        "data/lockbox/a",
    ],
)
def test_links(guard, target):
    assert list(guard.link_errors("a.md", f"[bad]({target})", {target} - {"missing.md"}))


def test_markdown(guard):
    doc = "[ok](abc%20(1).md#x)\n~~~py\n[x](bad)\n~~~\n```\n[x](bad)\n```"
    assert not list(guard.link_errors("a.md", doc, {"abc (1).md"}))
    assert list(guard.link_errors("a.md", doc, set()))


@pytest.mark.parametrize(
    "name,limit",
    [
        ("AGENTS.md", 10000),
        ("STATE.md", 6000),
        ("experiments/LEADERBOARD.md", 5000),
        ("docs/research/new.md", 15000),
        ("docs/roles/x.md", 15000),
    ],
)
def test_limits(guard, name, limit):
    assert guard.limit(name) == limit
    assert not guard.oversize(name, "a" * limit)
    assert guard.oversize(name, "a" * limit + "b")


def test_history(guard):
    assert len(guard.HISTORY) == 4
    for name, ceiling in guard.HISTORY.items():
        assert not guard.oversize(name, "\r\n" * ceiling)
        assert guard.oversize(name, "a" * (ceiling + 1))


def test_secret(guard):
    assert guard.secret("https://" + "user:pass" + "@example.org")
    assert guard.secret("TINVEST_TOKEN=" + "a" * 50)
    assert not guard.secret("TINVEST_TOKEN=")


def test_modes(guard, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected diff")

    monkeypatch.setattr(guard, "changed", forbidden)
    assert not list(guard.sync_errors(ROOT, None))
    monkeypatch.setattr(guard, "changed", lambda *_: {"cli.py": "+parser.add_argument('x')"})
    assert list(guard.sync_errors(ROOT, "base"))
    assert guard.required_errors(set())
    assert guard.total_error(50001)
    assert not guard.total_error(50000)


@pytest.mark.parametrize("psr", ["0.899", "0.90", "nan", "1.01", ""])
def test_psr(monkeypatch, psr):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    governance = importlib.import_module("check_governance")
    errors = list(
        governance.check_card(
            f"## Status\n- Status: stage2_passed\n## Validation\n- PSR: {psr}\n", 0
        )
    )
    assert any("PSR" in error for error in errors) == (psr != "0.90")


def test_reproducible(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    registry = importlib.import_module("sync_registry")
    (tmp_path / "experiments").mkdir()
    (tmp_path / "experiments/trial-evidence.json").write_text("[]")
    state = tmp_path / "STATE.md"
    state.write_text(HEADER)
    registry.sync(tmp_path)
    before = state.read_bytes()
    (tmp_path / "artifacts").mkdir()
    (tmp_path / "artifacts/live_collector_status.json").write_text("invalid")
    registry.sync(tmp_path)
    assert state.read_bytes() == before


@pytest.mark.parametrize("base", [None, "base-ref"])
def test_verify_entrypoint(guard, monkeypatch, base):
    verify = importlib.import_module("verify_all")
    commands = []

    def record(args, **kwargs):
        commands.append(args[1:])
        return guard.subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(verify.subprocess, "run", record)
    flags = ["--diff-base", base] if base else []
    monkeypatch.setattr("sys.argv", ["verify_all.py", "--metadata-only", *flags])
    assert verify.main() == 0
    assert ["scripts/check_agent_guardrails.py", *flags] in commands
    assert ["scripts/check_governance.py"] in commands
    assert ["scripts/verify_data_manifest.py", "--metadata-only"] in commands


def test_manifest_and_ignored_link(guard):
    assert not list(
        guard.link_errors("a.md", "[manifest](data/manifest.json)", {"data/manifest.json"})
    )
    assert not list(guard.documents(ROOT, guard.files(ROOT)))


def test_local_extra_run(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    registry = importlib.import_module("sync_registry")
    (tmp_path / "experiments").mkdir()
    (tmp_path / "experiments/trial-evidence.json").write_text("[]")
    state = tmp_path / "STATE.md"
    state.write_text(HEADER)
    board = tmp_path / "experiments/LEADERBOARD.md"
    registry.sync(tmp_path)
    before = state.read_bytes(), board.read_bytes()
    (tmp_path / "artifacts").mkdir()
    (tmp_path / "artifacts/stage1-test.json").write_text(
        '{"run_id":"fixture","results":{"H-001":{"status":"blocked"}}}'
    )
    registry.sync(tmp_path)
    assert (state.read_bytes(), board.read_bytes()) == before
    assert "fixture" in (tmp_path / "experiments/registry.csv").read_text()


def test_clean_checkout_without_generated_csv(tmp_path, guard, monkeypatch):
    governance = importlib.import_module("check_governance")
    monkeypatch.setattr(governance, "ROOT", tmp_path)
    monkeypatch.setattr(guard, "files", lambda root: set())
    monkeypatch.setattr(guard, "documents", lambda root, names: [])
    folder = tmp_path / "experiments"
    folder.mkdir()
    (folder / "trial-evidence.json").write_bytes(
        (ROOT / "experiments/trial-evidence.json").read_bytes()
    )
    assert governance.main() == 0
    (folder / "registry.csv").write_text("stale")
    assert governance.main() == 1


def test_lockbox_paths_are_rejected_before_io(tmp_path, monkeypatch, guard):
    names = {"data/lockbox", "data/lockbox/hidden.md", "DATA/LOCKBOX/secret.py"}
    monkeypatch.setattr(guard, "files", lambda root: names)
    assert len(list(guard.audit(tmp_path))) == len(names)
    assert all("prohibited" in error for error in guard.audit(tmp_path))


def test_real_diff_base(tmp_path, guard, monkeypatch):
    import subprocess
    import sys

    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(key, raising=False)

    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)

    git("init", "-q")
    script = tmp_path / "scripts/check_agent_guardrails.py"
    script.parent.mkdir()
    script.write_bytes(Path(guard.__file__).read_bytes())
    cli = tmp_path / "cli.py"
    cli.write_text("pass")
    git("add", "cli.py")
    git(
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=test@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "fixture",
    )
    cli.write_text("parser.add_argument('--new')")

    def run(*args):
        return subprocess.run(
            [sys.executable, str(script), *args], cwd=tmp_path, capture_output=True, text=True
        )

    assert run().returncode == 0
    failed = run("--diff-base", "HEAD")
    assert failed.returncode == 1
    assert "requires README.md" in failed.stdout and "requires STATE.md" in failed.stdout
