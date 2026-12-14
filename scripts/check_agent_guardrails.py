"""Offline repository checks. Paths come from Git, never from a filesystem walk."""

import argparse
import ast
import posixpath
import re
import subprocess
from datetime import date, datetime
from pathlib import Path
from urllib.parse import unquote
from zoneinfo import ZoneInfo

MOSCOW = ZoneInfo("Europe/Moscow")

ROOT = Path(__file__).resolve().parents[1]
CORE = {"AGENTS.md", "rules.md", "STATE.md", *(f"docs/playbooks/0{i}.md" for i in range(1, 6))}
REQUIRED = CORE | {
    "README.md",
    "experiments/LEADERBOARD.md",
    "CLAUDE.md",
    "GEMINI.md",
    ".cursor/rules/agents.mdc",
    "archive/v1-research/POSTMORTEM.md",
    "docs/roles/engineering-critic.md",
    "docs/roles/red-team-critic.md",
    *(f"docs/adr/ADR-00{i}.md" for i in range(1, 6)),
}
HISTORY = {
    "docs/research/h005-coverage-followup.md": 48483,
    "docs/research/h019-opening-execution-protocol.md": 32121,
    "docs/research/stage1-catalog.md": 15299,
    "docs/research/step22-backtest-engine.md": 19341,
}
ABS = re.compile(r"(?i)(?:\b[a-z]:[\\/]|/(?:home|users)/|\.\.[\\/]ml-geek\b)")


def git(root, *args):
    return subprocess.check_output(["git", *args], cwd=root).decode("utf8")


def files(root):
    return set(git(root, "ls-files", "-z").split("\0")) - {""}


def header_updated(text):
    lines = text.splitlines()
    if not lines or lines[0] != "---" or "---" not in lines[1:]:
        return None
    values = {}
    for line in lines[1 : lines.index("---", 1)]:
        match = re.fullmatch(r"(date|date_kind|updated): +(['\"]?)([\w-]+)\2 *", line)
        if not match or match[1] in values:
            return None
        values[match[1]] = match[3]
    try:
        if values["date_kind"] not in {"created", "cataloged"}:
            return None
        if not all(
            re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", values[k]) for k in ("date", "updated")
        ):
            return None
        updated = date.fromisoformat(values["updated"])
        return updated if date.fromisoformat(values["date"]) <= updated else None
    except (ValueError, KeyError):
        return None


def valid_header(text):
    return header_updated(text) is not None


def size(text):
    return len(text.replace("\r\n", "\n").encode())


def limit(name):
    return {"AGENTS.md": 10000, "STATE.md": 6000, "experiments/LEADERBOARD.md": 5000}.get(
        name, HISTORY.get(name, 15000)
    )


def oversize(name, text):
    return size(text) > limit(name)


def total_error(total):
    return total > 50000


def required_errors(names):
    return [f"missing {f}" for f in sorted(REQUIRED - names)]


def targets(line):
    definition = re.match(r"^ {0,3}\[[^]]+\]:\s*(\S+)", line)
    if definition:
        yield definition[1].strip("<>")
    for m in re.finditer(r"\]\(\s*", line):
        depth = 0
        escaped = False
        for i in range(m.end(), len(line)):
            c = line[i]
            if escaped:
                escaped = False
            elif c == "\\":
                escaped = True
            elif c == "(":
                depth += 1
            elif c == ")" and depth:
                depth -= 1
            elif c == ")":
                yield re.split(r"""\s+["']""", line[m.end() : i].strip())[0].strip("<>")
                break


def link_errors(name, text, names):
    fence = ""
    for number, line in enumerate(text.splitlines(), 1):
        if fence:
            if re.fullmatch(r" {0,3}" + re.escape(fence) + fence[0] + "* *", line):
                fence = ""
            continue
        opening = re.match(r"^ {0,3}(\x60{3,}|~{3,})", line)
        if opening:
            fence = opening[1]
            continue
        if ABS.search(line):
            yield f"{name}:{number} external path"
        for target in targets(re.sub(r"(\x60+).*?\1", "", line)):
            if target.startswith(("https://", "http://", "mailto:", "#")):
                continue
            path = (
                unquote(re.split("[?#]", target)[0])
                .replace("\\(", "(")
                .replace("\\)", ")")
                .replace("\\", "/")
            )
            dest = posixpath.normpath(posixpath.join(posixpath.dirname(name), path))
            if (
                not path
                or path.startswith("/")
                or ABS.search(path)
                or dest.startswith(("../", "artifacts/"))
                or (dest.startswith("data/") and dest != "data/manifest.json")
                or dest == "experiments/registry.csv"
                or (dest not in names and not any(f.startswith(dest + "/") for f in names))
            ):
                yield f"{name}:{number} invalid local link"


def forbidden(name):
    return name.lower().replace(chr(92), "/").split("/")[:2] == ["data", "lockbox"]


def safe_file(root, name):
    if forbidden(name):
        return False
    path = root
    for part in Path(name).parts:
        path = path / part
        if path.is_symlink() or path.is_junction():
            return False
    return path.is_file()


def documents(root, names):
    # A forced add must not turn an ignored artifact into a valid link.
    candidates = sorted(f for f in names if not f.lower().startswith("data/"))
    result = subprocess.run(
        ["git", "check-ignore", "--no-index", "-z", "--stdin"],
        input="".join(f + "\0" for f in candidates).encode(),
        cwd=root,
        capture_output=True,
    )
    if result.returncode not in (0, 1):
        raise ValueError("git check-ignore failed")
    visible = names - set(result.stdout.decode().split("\0"))
    yield from required_errors(names)
    total = 0
    for f in sorted(names):
        if not f.endswith((".md", ".mdc")) or f.startswith(
            ("archive/", "remediation-plan/", "data/")
        ):
            continue
        if not safe_file(root, f):
            yield f"{f}: unsafe document"
            continue
        text = (root / f).read_text(encoding="utf8")
        if f.endswith(".mdc"):
            if not text.startswith("---\nalwaysApply: true\n---\n"):
                yield f"{f}: alwaysApply required"
        elif not valid_header(text):
            yield f"{f}: invalid frontmatter"
        if f in {"CLAUDE.md", "GEMINI.md", ".cursor/rules/agents.mdc"} and (
            "AGENTS.md" not in text or not 3 <= len(text.splitlines()) <= 6
        ):
            yield f"{f}: invalid adapter"
        if oversize(f, text):
            yield f"{f}: exceeds {limit(f)} bytes"
        if f in CORE:
            total += size(text)
        yield from link_errors(f, text, visible)
    if total_error(total):
        yield "core documentation exceeds 50000 bytes"


def assigned(node):
    if isinstance(node, ast.Subscript):
        return assigned(node.value)
    if isinstance(node, ast.Attribute):
        return node.attr
    return getattr(node, "id", "")


def code_errors(name, text):
    tree = ast.parse(text)
    for n in ast.walk(tree):
        if (
            isinstance(n, ast.Constant)
            and isinstance(n.value, (str, bytes))
            and "lockbox" in str(n.value).lower()
        ):
            yield f"{name}:{n.lineno} lockbox"
        if (
            isinstance(n, ast.BinOp)
            and isinstance(n.op, ast.Add)
            and "lockbox"
            in "".join(str(x.value) for x in ast.walk(n) if isinstance(x, ast.Constant)).lower()
        ):
            yield f"{name}:{n.lineno} lockbox"
        if not name.startswith("experiments/"):
            continue
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.lower().lstrip(
            "_"
        ).startswith(("simulate", "backtest")):
            yield f"{name}:{n.lineno} ADR-003 simulator"
        if isinstance(n, (ast.For, ast.While, ast.AsyncFor)):
            for child in ast.walk(n):
                if isinstance(getattr(child, "ctx", None), ast.Store) and assigned(
                    child
                ).lower() in {
                    "cash",
                    "balance",
                    "holdings",
                    "positions",
                    "position",
                    "cash_rub",
                    "portfolio",
                    "equity",
                }:
                    yield f"{name}:{child.lineno} ADR-003 accounting"
                    break


def secret(text):
    return re.search(
        r"""(?ix)
        [a-z]+://[^\s/:@{}]+:[^\s/@{}]+@
        | \b(?:gh[pousr]_|github_pat_|sk-|t\.)[\w-]{25,}
        | -----BEGIN\ (?:RSA\ |OPENSSH\ |EC\ )?PRIVATE\ KEY-----
        | \b\w*(?:token|password|api_key|secret)["']?[ \t]*[:=][ \t]*["']?[\w./+-]{16,}
        | \bBearer\s+[\w.-]{20,}
        """,
        text,
    )


def comparison_base(root, base):
    # A tag with the same short name otherwise takes precedence over a branch.
    base = {"main": "refs/heads/main", "origin/main": "refs/remotes/origin/main"}.get(base, base)
    sha = git(root, "rev-parse", "--verify", "--end-of-options", base + "^{commit}").strip()
    return git(root, "merge-base", sha, "HEAD").strip()


def changed(root, base):
    sha = comparison_base(root, base)
    paths = git(root, "diff", "--no-renames", "--name-only", "-z", sha, "--").split("\0")
    return {
        f: git(root, "--literal-pathspecs", "diff", "--no-ext-diff", "-U0", sha, "--", f)
        for f in paths if f and not f.startswith("data/") and not forbidden(f)
    }


def today_moscow():
    return datetime.now(MOSCOW).date()


def active_markdown(name):
    return name.endswith(".md") and not name.startswith(("archive/", "remediation-plan/", "data/"))


def updated_errors(root, base, docs):
    if not docs:
        return
    sha = comparison_base(root, base)
    existing = set(git(root, "ls-tree", "--name-only", "-z", sha, "--", *sorted(docs)).split("\0"))
    dirty = set(git(root, "diff", "--no-renames", "--name-only", "-z", "HEAD", "--").split("\0"))
    today = today_moscow()
    for name in sorted(docs & existing):
        old = header_updated(git(root, "show", f"{sha}:{name}"))
        current = header_updated((root / name).read_text(encoding="utf8"))
        if current is None:
            yield f"{name}: invalid frontmatter"
            continue
        if name in dirty:
            change_date = today
        else:
            stamp = git(root, "--literal-pathspecs", "log", "-1", "--format=%ct", "HEAD", "--", name)
            change_date = datetime.fromtimestamp(int(stamp), MOSCOW).date()
        minimum = max(old, change_date) if old else change_date
        if current < minimum:
            yield f"{name}: updated {current} must be >= {minimum}"


def sync_errors(root, base):
    if not base:
        return
    changes = changed(root, base)
    docs = {f for f in changes if active_markdown(f) and safe_file(root, f)}
    yield from updated_errors(root, base, docs)
    for f, diff in changes.items():
        if f == "src/trading_model/types.py" or (f.startswith("src/trading_model/") and re.search(
            r"(?m)^[+-](?:class [A-Z]|def [a-z]\w*\(.*\)\s*->)", diff
        )):
            for folder in ("docs/adr/", "docs/playbooks/"):
                if not any(k.startswith(folder) for k in docs):
                    yield f"{f} requires {folder}"
        if f.startswith("docs/research/") and re.search(r"(?m)^\+## (?:Результат|Results)", diff):
            for number in re.findall(r"(?:^|[-/])h(\d{3})(?=[-.])", f):
                if f"experiments/hypotheses/H-{number}.md" not in changes:
                    yield f"{f} requires H-{number} card"
        if f == ".env.example" or (
            f.endswith(".py")
            and not f.startswith("tests/")
            and re.search(r"(?m)^[+-].*(?:add_argument\(|os\.getenv\(|os\.environ\[)", diff)
        ):
            for required in sorted({"README.md", "STATE.md"} - changes.keys()):
                yield f"{f} requires {required}"
        if f.startswith("docs/adr/") and not any(k.startswith("docs/playbooks/") for k in changes):
            yield f"{f} requires playbook"
        if f.startswith("experiments/hypotheses/H-") and not any(
            k.startswith("docs/research/") for k in changes
        ):
            yield f"{f} requires report"


def audit(root, base=None):
    names = files(root)
    for f in sorted(names):
        if forbidden(f) or f.lower().endswith((".csv", ".jsonl", ".parquet")):
            yield f"{f}: prohibited file"
            continue
        path = root / f
        if not safe_file(root, f):
            yield f"{f}: missing or linked file"
            continue
        text = path.read_bytes().decode("utf8", "replace")
        if secret(text):
            yield f"{f}: possible credentials"
        if f.startswith(("experiments/", "src/trading_model/")):
            if f.endswith(".py"):
                yield from code_errors(f, text)
            elif not f.endswith(".md") and "lockbox" in text.lower():
                yield f"{f}: lockbox"
    yield from sync_errors(root, base)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--diff-base")
    errors = list(audit(ROOT, parser.parse_args().diff_base))
    for error in errors:
        print(error)
    raise SystemExit(bool(errors))
