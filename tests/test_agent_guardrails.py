import importlib
import os
import shutil
import subprocess
from datetime import date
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



@pytest.fixture
def history(tmp_path, monkeypatch):
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
                "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES"):
        monkeypatch.delenv(key, raising=False)

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
             "-c", "commit.gpgsign=false", "-c", "core.hooksPath=.no-hooks", *args],
            cwd=tmp_path, text=True,
        ).strip()

    def write(name, text):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf8")

    def commit(stamp):
        for key in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
            monkeypatch.setenv(key, stamp)
        git("add", "-A")
        git("commit", "-qm", "fixture")

    git("init", "-q", "-b", "main")
    write("note.md", HEADER + "first")
    for path in ("archive/old.md", "remediation-plan/old.md"):
        write(path, HEADER + "old")
    write("src/trading_model/types.py", "from dataclasses import dataclass\n@dataclass\nclass A:\n    a: int\n")
    commit("2026-01-02T10:00:00+03:00")
    git("switch", "-qc", "chore/test")
    return git, write, commit


@pytest.mark.parametrize(("stamp", "fails"), [
    ("2026-01-02T20:59:59Z", False),
    ("2026-01-02T21:00:00Z", True),
])
def test_committed_markdown_moscow_midnight(guard, history, tmp_path, stamp, fails):
    _, write, commit = history
    write("note.md", HEADER + "second\nupdated: 2099-12-31")
    commit(stamp)
    write("other.txt", "later")
    commit("2026-01-04T10:00:00Z")
    errors = list(guard.sync_errors(tmp_path, "main"))
    assert bool(errors) == fails
    if fails:
        assert "note.md" in errors[0] and "2026-01-03" in errors[0]


@pytest.mark.parametrize("staged", [False, True])
def test_dirty_markdown_date(guard, history, tmp_path, monkeypatch, staged):
    git, write, _ = history
    monkeypatch.setattr(guard, "today_moscow", lambda: date(2026, 1, 3))
    write("note.md", HEADER + "changed")
    if staged:
        git("add", "note.md")
    assert list(guard.sync_errors(tmp_path, "main"))
    write("note.md", HEADER.replace("01-02", "01-03") + "changed")
    if staged:
        git("add", "note.md")
    assert not list(guard.sync_errors(tmp_path, "main"))


def test_updated_cannot_regress(guard, history, tmp_path):
    _, write, commit = history
    write("note.md", HEADER.replace("01-02", "01-01"))
    commit("2026-01-01T10:00:00Z")
    assert list(guard.sync_errors(tmp_path, "main"))


def test_markdown_scope(guard, history, tmp_path):
    git, write, _ = history
    git("rm", "-q", "note.md")
    for path in ("new.md", "archive/old.md", "remediation-plan/old.md"):
        write(path, HEADER)
    git("add", "-A")
    assert not list(guard.sync_errors(tmp_path, "main"))


@pytest.mark.parametrize("declaration", ["    a: str", "    a: int\n    b: str"])
def test_types_fields_require_both_documents(guard, history, tmp_path, declaration):
    git, write, _ = history
    name = "src/trading_model/types.py"
    write(name, (tmp_path / name).read_text().replace("    a: int", declaration))
    for folder in ("docs/adr/", "docs/playbooks/"):
        assert f"{name} requires {folder}" in list(guard.sync_errors(tmp_path, "main"))
        write(folder + "new.md", HEADER)
        git("add", folder)
    assert not list(guard.sync_errors(tmp_path, "main"))
    git("rm", "-qf", "docs/adr/new.md")
    assert f"{name} requires docs/adr/" in list(guard.sync_errors(tmp_path, "main"))


def test_main_advanced(guard, history, tmp_path):
    git, write, commit = history
    write("branch.txt", "mine")
    commit("2026-01-02T11:00:00Z")
    git("switch", "-q", "main")
    write("foreign.py", "parser.add_argument('x')")
    commit("2026-01-03T11:00:00Z")
    git("switch", "-q", "chore/test")
    assert set(guard.changed(tmp_path, "main")) == {"branch.txt"}
    assert not list(guard.sync_errors(tmp_path, "main"))


def test_hook_branch_selection(guard, history, tmp_path):
    hook = importlib.import_module("verify_hook")
    git, _, _ = history
    assert hook.diff_args(tmp_path) == ["--diff-base", "main"]
    git("switch", "-q", "main")
    assert hook.diff_args(tmp_path) == []
    git("switch", "-q", "--detach")
    with pytest.raises(subprocess.CalledProcessError):
        hook.diff_args(tmp_path)
    git("branch", "-m", "main", "renamed")
    git("switch", "-q", "chore/test")
    with pytest.raises(subprocess.CalledProcessError):
        hook.diff_args(tmp_path)


def test_branch_verification_config():
    ci = (ROOT / ".github/workflows/ci.yml").read_text()
    assert "ref: ${{ github.event.pull_request.head.sha || github.sha }}" in ci
    for pattern in ("fix/**", "feat/**", "chore/**"):
        assert pattern in ci
    assert "origin/main" in ci and "github.event.pull_request.base.sha" in ci
    assert "scripts/verify_hook.py" in (ROOT / ".pre-commit-config.yaml").read_text()


def windows_git_bash():
    git = shutil.which("git")
    if not git:
        raise FileNotFoundError("Git for Windows not found on PATH")
    # Git hooks can resolve git.exe inside mingw64/bin or mingw64/libexec/git-core.
    folder = Path(git).resolve().parent
    if folder.name.lower() == "git-core":
        folder = folder.parent
    root = folder.parent
    if root.name.lower() in {"mingw64", "mingw32", "clangarm64", "usr"}:
        root = root.parent
    for relative in ("bin/bash.exe", "usr/bin/bash.exe"):
        candidate = root / relative
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(f"Git Bash not found under {root} (git: {git})")


@pytest.mark.parametrize("relative", [
    "cmd/git.exe", "bin/git.exe", "mingw64/bin/git.exe", "mingw64/libexec/git-core/git.exe",
])
def test_windows_git_bash(tmp_path, monkeypatch, relative):
    root = tmp_path / "Git with spaces"
    git = root / relative
    git.parent.mkdir(parents=True)
    git.touch()
    monkeypatch.setattr(shutil, "which", lambda _: str(git))
    with pytest.raises(FileNotFoundError, match="Git Bash not found"):
        windows_git_bash()
    for path in ("usr/bin/bash.exe", "bin/bash.exe"):
        bash = root / path
        bash.parent.mkdir(parents=True, exist_ok=True)
        bash.touch()
        assert windows_git_bash() == bash.resolve()


@pytest.mark.parametrize(("event", "ref", "expected"), [
    ("push", "refs/heads/main", []),
    ("push", "refs/heads/fix/test", ["--diff-base", "origin/main"]),
    ("push", "refs/heads/feat/test", ["--diff-base", "origin/main"]),
    ("push", "refs/heads/chore/test", ["--diff-base", "origin/main"]),
    ("pull_request", "refs/pull/42/merge", ["--diff-base", "base-sha"]),
])
def test_ci_verify_arguments(event, ref, expected):
    import textwrap

    bash = windows_git_bash() if os.name == "nt" else "bash"
    script = (ROOT / ".github/workflows/ci.yml").read_text().split("run: |")[-1]
    command = 'uv() { printf "%s\\n" "$@"; }\n' + textwrap.dedent(script)
    args = subprocess.check_output(
        [bash, "-eu", "-c", command], text=True,
        env={**os.environ, "GITHUB_EVENT_NAME": event, "GITHUB_REF": ref, "BASE": "base-sha"},
    ).splitlines()
    assert args == ["run", "--locked", "--extra", "dev", "python",
                    "scripts/verify_all.py", "--metadata-only", *expected]
    print(event, ref, args)


def test_core_budget(guard):
    sizes = {name: guard.size((ROOT / name).read_text(encoding="utf8")) for name in guard.CORE}
    print("AGENTS.md", sizes["AGENTS.md"], "CORE", sum(sizes.values()))
    assert sizes["AGENTS.md"] <= 10_000 and sum(sizes.values()) <= 50_000


@pytest.mark.parametrize("base", ["main", "origin/main"])
def test_tags_cannot_shadow_comparison_branches(guard, history, tmp_path, base):
    git, write, commit = history
    git("update-ref", "refs/remotes/origin/main", "refs/heads/main")
    write("branch.txt", "mine")
    commit("2026-01-03T11:00:00Z")
    git("-c", "tag.gpgSign=false", "tag", base)
    assert set(guard.changed(tmp_path, base)) == {"branch.txt"}
