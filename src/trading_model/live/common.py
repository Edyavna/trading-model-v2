"""Live storage and session clock."""
import json
import os
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

MOSCOW = timezone(timedelta(hours=3))
LIVE = Path("data/live")
CACHE = LIVE / "instrument_cache.json"
SIZES = {"50k": 50_000, "200k": 200_000, "500k": 500_000, "1m": 1_000_000}


def utc_now():
    return datetime.now(UTC)


def timestamp(value):
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("Missing timezone")
    return parsed.astimezone(UTC)


def quote(value):
    return int(value.get("units", 0)) + int(value.get("nano", 0)) / 1e9


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as file:
        pending = Path(file.name)
        try:
            json.dump(value, file, ensure_ascii=False, allow_nan=False)
            file.write("\n")
        except Exception:
            file.close()
            pending.unlink(missing_ok=True)
            raise
    try:
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)


def append_rows(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    # A newline isolates any interrupted final record from the next append.
    with path.open("ab", buffering=0) as file:
        for row in rows:
            data = json.dumps(row, allow_nan=False).encode()
            file.write(b"\n" + data + b"\n")
        os.fsync(file.fileno())


def read_rows(path):
    if not path.exists():
        return
    with path.open("rb") as file:
        for line in file:
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if isinstance(row, dict):
                yield row


def session_day():
    return utc_now().astimezone(MOSCOW).date()


def finish(rows, errors=0, status="ok", **details):
    failed = errors > 0 or (rows == 0 and status == "ok")
    if failed and status == "ok":
        status = "job_failed"
    print(json.dumps(dict(rows_written=rows, errors_count=errors, status=status, **details)))
    return int(failed)
