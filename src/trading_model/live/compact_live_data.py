"""Rebuild affected monthly live partitions from durable daily logs."""
import hashlib
from collections import Counter
from datetime import date
from pathlib import Path
from tempfile import NamedTemporaryFile

import polars as pl

from .common import LIVE, atomic_json, finish, read_rows, session_day, timestamp

KEY = ("secid", "orderbook_ts_utc", "received_at_utc")
KINDS = ("orderbook_l2", "short_capacity")


def partitions(kind, through, root=LIVE):
    by_month = {}
    counts = Counter()
    for path in sorted((root / "raw").glob(f"*/{kind}.jsonl")):
        day = date.fromisoformat(path.parent.name)
        if day > through:
            continue
        rows = by_month.setdefault(str(day)[:7], {})
        for row in read_rows(path):
            if "error" in row:
                counts[(str(day), row["secid"], row["phase"], "error")] += 1
            empty = (row.get("valid") is False and "error" not in row
                     and row.get("bids") == [] and row.get("asks") == []
                     and "orderbook_ts_utc" in row and row["orderbook_ts_utc"] is None)
            if not row.get("secid") or not row.get("received_at_utc"):
                continue
            if not empty and not row.get("orderbook_ts_utc"):
                continue
            received = timestamp(row["received_at_utc"])
            if not empty:
                stamp = timestamp(row["orderbook_ts_utc"])
                if row.get("valid") and not 0 <= (received - stamp).total_seconds() <= 5:
                    raise ValueError("Invalid fresh snapshot timestamp")
            key = tuple(row[field] for field in KEY)
            if key not in rows:
                counts[(str(day), row["secid"], row["phase"], bool(row["valid"]))] += 1
            rows[key] = row
    return by_month, counts


def atomic_parquet(path, frame):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as file:
        pending = Path(file.name)
    try:
        frame.write_parquet(pending, compression="zstd")
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)


def compact(through, root=LIVE):
    files, coverage = [], []
    for kind in KINDS:
        months, counts = partitions(kind, through, root)
        buckets = {(day, secid, phase) for day, secid, phase, _ in counts}
        for day, secid, phase in sorted(buckets):
            valid = counts[day, secid, phase, True]
            observed = valid + counts[day, secid, phase, False]
            errors = counts[day, secid, phase, "error"]
            coverage.append(dict(day=day, secid=secid, phase=phase, kind=kind,
                                 observed=observed, valid=valid, errors=errors,
                                 fresh_observed_pct=100 * valid / observed if observed else None))
        for month, rows in months.items():
            if not rows:
                continue
            path = root / "parquet" / kind / f"{month}.parquet"
            frame = pl.from_dicts(list(rows.values()), infer_schema_length=None).sort(list(KEY))
            atomic_parquet(path, frame)
            with path.open("rb") as file:
                checksum = hashlib.file_digest(file, "sha256").hexdigest()
            files.append(dict(path=path.relative_to(root).as_posix(), sha256=checksum, rows=len(rows)))
    atomic_json(root / "manifest.json", dict(version=1, through=str(through), files=files, coverage=coverage))
    return sum(entry["rows"] for entry in files)


def main():
    return finish(compact(session_day()))


if __name__ == "__main__":
    raise SystemExit(main())
