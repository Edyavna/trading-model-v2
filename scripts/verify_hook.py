"""Select the local comparison branch for pre-commit."""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def diff_args(root):
    branch = subprocess.check_output(["git", "symbolic-ref", "HEAD"], cwd=root, text=True).strip()
    if branch == "refs/heads/main":
        return []
    subprocess.run(["git", "show-ref", "--verify", "--quiet", "refs/heads/main"], cwd=root, check=True)
    return ["--diff-base", "main"]


if __name__ == "__main__":
    try:
        args = diff_args(ROOT)
    except subprocess.CalledProcessError:
        sys.exit("Verification requires an attached branch and local main")
    raise SystemExit(subprocess.call([sys.executable, "scripts/verify_all.py", *args], cwd=ROOT))
