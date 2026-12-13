"""Run repository checks via the current uv environment."""
import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--metadata-only", action="store_true")
    parser.add_argument('--diff-base')
    args = parser.parse_args()
    manifest_args = ("--metadata-only",) if args.metadata_only else ()
    diff = ("--diff-base", args.diff_base) if args.diff_base else ()
    checks = [
        ("scripts/check_agent_guardrails.py", *diff),
        ("-m", "ruff", "check", "src", "tests", "scripts", "experiments"),
        ("-m", "pytest"),
        ("scripts/verify_data_manifest.py", *manifest_args),
        ("scripts/check_governance.py",),
    ]
    failed = False
    for command in checks:
        print("Checking", " ".join(command), flush=True)
        failed |= subprocess.run([sys.executable, *command], cwd=ROOT, check=False).returncode != 0
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
