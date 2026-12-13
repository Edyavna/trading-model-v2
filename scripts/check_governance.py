"""Check preregistration, trial accounting, and evidence for promoted hypotheses."""

import csv
import math
import re

from sync_registry import FIELDS, ROOT, snapshot

PREREGISTRATION = (
    "Hypothesis",
    "Control",
    "Data",
    "Availability",
    "Evaluation",
    "Costs",
    "Metrics",
    "Thresholds",
    "Trial budget",
)
SIGN_OFF = ("Critic", "Review reference", "Verdict")
MIN_DSR = {"stage2_passed": 0.65, "stage3_passed": 0.90, "stage4_passed": 0.90}


def fields_in(text, heading):
    text = text.replace("\r\n", "\n")
    section = re.search(rf"(?m)^## {re.escape(heading)}\s*\n(.*?)(?=^#|\Z)", text, re.S | re.M)
    return dict(re.findall(r"(?m)^- ([^:\n]+): *([^\n]+)$", section[1])) if section else {}


def filled(fields, names):
    return all(
        fields.get(name, "").strip().lower() not in {"", "todo", "tbd", "pending", "-"}
        for name in names
    )


def check_card(text, recorded_trials):
    header = fields_in(text, "Status")
    prereg = fields_in(text, "Pre-Registration")
    if not filled(prereg, PREREGISTRATION) or not filled(header, ("Status", "N_trials")):
        yield "incomplete status or Pre-Registration"
    trial_value = header.get("N_trials", "")
    if not trial_value.isdecimal() or int(trial_value) != recorded_trials:
        yield "N_trials does not match recorded evaluations"
    minimum = MIN_DSR.get(header.get("Status"))
    if minimum is None:
        return
    sign_off = fields_in(text, "Critic Sign-Off")
    if (
        not filled(sign_off, SIGN_OFF)
        or sign_off.get("Verdict") != "pass"
        or sign_off.get("Critic") == header.get("Maker")
        or not filled(header, ("Maker",))
    ):
        yield "missing independent Critic Sign-Off"
    gate = fields_in(text, "Validation")
    if header["Status"] == "stage2_passed":
        try:
            psr = float(gate.get("PSR", "nan"))
        except ValueError:
            psr = math.nan
        if not 0.90 <= psr <= 1:
            yield "PSR must be in [0.90, 1.00] for stage2_passed"
    if gate.get("Lookahead") != "pass":
        yield "lookahead check must pass"
    try:
        dsr = float(gate.get("DSR", "nan"))
    except ValueError:
        dsr = math.nan
    if not minimum <= dsr <= 1:
        yield f"DSR must be in [{minimum:.2f}, 1.00] for {header['Status']}"


def main():
    from check_agent_guardrails import documents, files, safe_file

    names = files(ROOT)
    errors = list(documents(ROOT, names))
    try:
        rows, _, _ = snapshot(ROOT)
        registry = ROOT / "experiments" / "registry.csv"
        if registry.is_file():
            with registry.open(newline="", encoding="utf-8") as file:
                reader = csv.DictReader(file)
                expected = [{key: str(value) for key, value in row.items()} for row in rows]
                if reader.fieldnames != list(FIELDS) or list(reader) != expected:
                    errors.append("registry.csv is inconsistent; run sync_registry.py")
        elif rows != snapshot(ROOT, local=False)[0]:
            errors.append("registry.csv is missing; run sync_registry.py")
        counts = {}
        previous = 0
        for row in rows:
            hypothesis = row["hypothesis"]
            counts[hypothesis] = counts.get(hypothesis, 0) + row["n_trials"] - previous
            previous = row["n_trials"]
        for path in (
            ROOT / f
            for f in sorted(names)
            if f.startswith("experiments/hypotheses/") and f.endswith(".md") and safe_file(ROOT, f)
        ):
            raw = path.read_bytes()
            if path.name == "_template.md" and len(raw.splitlines()) > 60:
                errors.append("_template.md: exceeds 60 lines")
            if re.fullmatch(r"H-\d{3}", path.stem):
                for error in check_card(raw.decode("utf-8"), counts.get(path.stem, 0)):
                    errors.append(f"{path.name}: {error}")
    except (OSError, ValueError, KeyError, TypeError) as error:
        errors.append(str(error))
    for error in errors:
        print(error)
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
