"""Rebuild research summaries from immutable run reports."""
import csv
import io
import json
import re
from datetime import date
from pathlib import Path
from tempfile import NamedTemporaryFile

ROOT = Path(__file__).resolve().parents[1]
FIELDS = ("run_id", "hypothesis", "status", "n_trials")
START = "<!-- registry:start -->"
END = "<!-- registry:end -->"


def is_evaluated(item):
    return item.get("evaluated", "horizon" in item or "horizons" in item)


def snapshot(root, *, local=True):
    artifacts = root / "artifacts"
    reports = {}
    evidence_path = root / "experiments" / "trial-evidence.json"
    evidence = json.loads(evidence_path.read_text(encoding="utf-8")) if evidence_path.is_file() else []
    archived = {entry["run_id"]: entry for entry in evidence}
    paths = []
    if local:
        paths = sorted(artifacts.glob("stage1-*.json")) + sorted(artifacts.glob("runs/*/report.json"))
    for path in paths:
        report = json.loads(path.read_text(encoding="utf-8"))
        run_id = report.get("run_id") if isinstance(report, dict) else None
        if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", run_id):
            raise ValueError(f"Invalid report identity or empty results: {path}")
        if "results" not in report:
            single = re.fullmatch(r"h([0-9]{3})-[A-Za-z0-9][A-Za-z0-9._-]*", run_id)
            status = report.get("status")
            if (not single or not isinstance(status, str) or not re.fullmatch(r"[a-z0-9_]+", status)
                    or report.get("evaluated", True) is not True):
                raise ValueError(f"Invalid single-hypothesis report: {path}")
            report["results"] = {f"H-{single[1]}": {"status": status, "evaluated": True}}
        if (not isinstance(report["results"], dict) or not report["results"]
                or any(not isinstance(item, dict) or not isinstance(item.get("status"), str)
                       for item in report["results"].values())):
            raise ValueError(f"Invalid report identity or empty results: {path}")
        if run_id in reports and reports[run_id] != report:
            raise ValueError(f"Conflicting reports for {run_id}")
        reports[run_id] = report
        if run_id in archived:
            results = {
                hypothesis: {"status": item["status"], "evaluated": is_evaluated(item)}
                for hypothesis, item in report["results"].items()
            }
            if results != archived[run_id]["results"]:
                raise ValueError(f"Trial evidence differs from local report: {run_id}")
    reports = archived | reports
    rows = []
    count = 0
    for run_id, report in sorted(reports.items()):
        for hypothesis, item in sorted(report["results"].items()):
            evaluated = is_evaluated(item)
            status = item["status"]
            if not isinstance(evaluated, bool) or not re.fullmatch(r"H-\d{3}", hypothesis):
                raise ValueError(f"Invalid result for {hypothesis} in {run_id}")
            if not re.fullmatch(r"[a-z0-9_]+", status):
                raise ValueError(f"Invalid status for {hypothesis} in {run_id}")
            count += evaluated
            rows.append(dict(run_id=run_id, hypothesis=hypothesis, status=status, n_trials=count))
    return rows, len(reports), count


def atomic_write(path, content):
    with NamedTemporaryFile(mode="w", encoding="utf-8", newline="", dir=path.parent,
                            delete=False) as file:
        temporary = Path(file.name)
        file.write(content)
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def sync(root=ROOT):
    rows, _, _ = snapshot(root)
    tracked, runs, trials = snapshot(root, local=False)
    registry = root / "experiments" / "registry.csv"
    if registry.is_file():
        with registry.open(newline="", encoding="utf-8") as file:
            existing = {(row["run_id"], row["hypothesis"]) for row in csv.DictReader(file)}
        if existing - {(row["run_id"], row["hypothesis"]) for row in rows}:
            raise ValueError("Existing registry contains attempts with missing source reports")
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=FIELDS)
    writer.writeheader()
    writer.writerows(rows)

    latest = {row["hypothesis"]: row for row in tracked}
    updated = date(2026, 12, 13)
    for row in tracked:
        stamp = re.search(r"(?:^|-)([0-9]{8})(?=T|-|$)", row["run_id"])
        if stamp:
            updated = max(updated, date.fromisoformat(stamp[1]))
    page = root / "experiments" / "LEADERBOARD.md"
    if page.exists():
        # A document may be updated after the last run, e.g. across midnight.
        header, separator, _ = page.read_text(encoding="utf-8").partition("\n---\n")
        if separator and header.startswith("---\n"):
            stamp = re.search(r"^updated: ([0-9]{4}-[0-9]{2}-[0-9]{2})$", header, re.MULTILINE)
            if stamp:
                updated = max(updated, date.fromisoformat(stamp[1]))
    leaderboard = [
        "---", "date: 2026-12-13", "date_kind: cataloged", f"updated: {updated}", "---", "",
        "# Последний статус гипотез", "", f"Прогонов: {runs}. N_trials: {trials}.", "",
        "| Гипотеза | Статус | Прогон |", "| --- | --- | --- |",
    ]
    for hypothesis, row in sorted(latest.items()):
        leaderboard.append(f"| {hypothesis} | `{row['status']}` | `{row['run_id']}` |")
    state_path = root / "STATE.md"
    state = state_path.read_text(encoding="utf-8")
    block = (f"{START}\n## Реестр экспериментов\n\n"
             f"Прогонов: {runs}. `N_trials={trials}`.\n{END}")
    if START in state or END in state:
        if state.count(START) != 1 or state.count(END) != 1 or state.index(START) > state.index(END):
            raise ValueError("Malformed generated registry block in STATE.md")
        state = state[:state.index(START)] + block + state[state.index(END) + len(END):]
    else:
        state = state.rstrip() + "\n\n" + block + "\n"
    atomic_write(registry, buffer.getvalue())
    atomic_write(page, "\n".join(leaderboard) + "\n")
    atomic_write(state_path, state)
    print(f"Reports: {runs}, N_trials={trials}")


if __name__ == "__main__":
    sync()
