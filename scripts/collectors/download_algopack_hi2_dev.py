"""Download all HI2 metrics on the IMOEX development calendar."""
import gzip
import hashlib
import json
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

import polars as pl

if __package__:
    from . import dev_snapshot as dev
else:
    import dev_snapshot as dev

LAST = "2025-12-30"
CACHE = dev.ROOT / "tmp/hi2-dev"
FIELDS = "tradedate tradetime secid metric value reference systime".split()


def dedup(rows):
    index = {}
    for row in rows:
        key = (row["tradedate"], row["secid"], row["metric"])
        if index.setdefault(key, row) != row:
            raise ValueError("Conflicting HI2 observation")
    return list(index.values())


def checked(rows, day):
    for row in rows:
        row.setdefault("reference", None)
        if (set(row) != set(FIELDS) or row["tradedate"] != day
                or not row["secid"] or not row["metric"]):
            raise ValueError("Invalid HI2 identity")
        datetime.strptime(row["tradetime"], "%H:%M:%S")
        if row["systime"] is not None:
            datetime.fromisoformat(row["systime"])
        if row["value"] is not None and type(row["value"]) is not int:
            raise ValueError("Invalid metric")
    return dedup(rows)


def fetch(get, day):
    dev.bounds(day, day, dev.START, LAST)
    rows = dev.paged(get, "datashop/algopack/eq/hi2.json", {"date": day}, "data")
    result = checked(rows, day)
    if len(result) != len(rows):
        raise ValueError("Duplicate HI2 keys invalidate cursor coverage")
    return result


def cached(get, day, folder):
    dev.bounds(day, day, dev.START, LAST)
    path = folder / (day + ".json.gz")
    if path.exists():
        digest, raw = gzip.decompress(path.read_bytes()).split(b"\n", 1)
        if digest != hashlib.sha256(raw).hexdigest().encode():
            raise ValueError("Corrupt cache")
        return checked(json.loads(raw), day)
    rows = fetch(get, day)
    if not rows:
        return []
    raw = json.dumps(rows, ensure_ascii=False, allow_nan=False).encode()
    folder.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=folder, delete=False) as tmp:
        pending = Path(tmp.name)
        tmp.write(gzip.compress(hashlib.sha256(raw).hexdigest().encode() + b"\n" + raw, mtime=0))
    pending.replace(path)
    return rows


def main(argv=None):
    end = dev.options(argv, dev.START, LAST)
    days = dev.calendar(dev.OUT, dev.START, end)
    if end == LAST and len(days) != 958:
        raise ValueError("Incomplete IMOEX calendar")
    chunks = []
    with dev.connection(True) as get:
        for i, day in enumerate(days, 1):
            rows = cached(get, day, CACHE)
            if rows:
                chunks.append(pl.DataFrame(rows, schema={k: pl.Int64 if k == "value" else pl.String
                                                         for k in FIELDS}, strict=True))
            if i % 50 == 0 or not rows:
                print(i, day, len(rows), flush=True)
    frame = pl.concat(chunks).sort("tradedate", "secid", "metric").rechunk()
    dev.publish(frame, dev.OUT / "algopack_hi2_daily.parquet")


if __name__ == "__main__":
    main()
