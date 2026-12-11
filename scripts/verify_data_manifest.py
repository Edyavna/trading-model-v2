"""Validate optional development data manifest without accessing the holdout."""
import argparse
import hashlib
import json
import re
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]


def verify(root, metadata_only=False):
    manifest = root / "data" / "manifest.json"
    if not manifest.is_file():
        print("Data manifest pending step 1.2")
        return
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    if (payload.get("version") != 1
            or not "2021-01-01" <= payload["start"] <= payload["end"] <= "2025-12-31"):
        raise ValueError("Invalid manifest version or development range")
    files = payload["files"]
    if not isinstance(files, list) or not files:
        raise ValueError("Manifest files must be a non-empty list")
    seen = set()
    for entry in files:
        relative = PurePosixPath(entry["path"])
        expected = entry["sha256"]
        if (len(relative.parts) < 3 or relative.parts[:2] != ("data", "processed")
                or ".." in relative.parts or relative in seen
                or any(not re.fullmatch(r"[a-zA-Z0-9_.-]+", part) for part in relative.parts)
                or not re.fullmatch(r"[a-f0-9]{64}", expected)):
            raise ValueError(f"Invalid development manifest entry: {relative}")
        commands = entry["commands"]
        if not isinstance(commands, list) or not commands or not all(
            isinstance(command, str) and command.strip() for command in commands
        ):
            raise ValueError(f"Missing reproduction commands: {relative}")
        seen.add(relative)
        if metadata_only:
            continue
        path = root
        for part in relative.parts:
            path = path / part
            if path.is_symlink() or path.is_junction():
                raise ValueError(f"Manifest links are forbidden: {relative}")
        with path.open("rb") as file:
            actual = hashlib.file_digest(file, "sha256").hexdigest()
        if actual != expected:
            raise ValueError(f"SHA-256 mismatch: {relative}")
    mode = "metadata only" if metadata_only else "SHA-256"
    print(f"Data manifest verified: {len(seen)} files ({mode})")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--metadata-only", action="store_true")
    args = parser.parse_args()
    try:
        verify(ROOT, metadata_only=args.metadata_only)
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise SystemExit(str(error)) from error
