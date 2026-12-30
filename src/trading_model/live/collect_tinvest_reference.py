"""Independent, read-only broker reference snapshots."""
import argparse
import gzip
import hashlib
import json
import os
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from .common import MOSCOW
from .preflight import open_client

ROOT = Path(__file__).resolve().parents[3]
BASE = Path("data/live_tinvest_ref")
WATCH = {"SBER", "GAZP", "LKOH", "LQDT", "GLDRUB_TOM", "TMOS", "SBMX", "EQMX",
         "IMOEXF", "USDRUBF", "CNYRUBF", "GLDRUBF", "SBERF", "GAZPF"}
FIELDS = ("uid", "classCode", "lot", "currency", "dlong", "dshort", "klong", "kshort",
          "initialMarginOnBuy", "initialMarginOnSell", "minPriceIncrement",
          "minPriceIncrementAmount", "apiTradeAvailableFlag", "buyAvailableFlag",
          "sellAvailableFlag", "shortEnabledFlag")


def now():
    return datetime.now(UTC).isoformat()


def atomic(path, content):
    tmp = path.with_suffix("." + uuid4().hex + ".tmp")
    try:
        tmp.write_bytes(content)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def requests(day):
    for method in ("Shares", "Etfs", "Currencies", "Futures"):
        yield method.lower(), method, {"instrumentStatus": "INSTRUMENT_STATUS_ALL"}
    start = datetime.combine(day, datetime.min.time(), UTC)
    yield "trading_schedules", "TradingSchedules", {
        "from": start.isoformat(), "to": (start + timedelta(days=1)).isoformat(), "exchange": "MOEX"}


def parse(raw, name, day):
    payload = json.loads(raw.decode("utf-8-sig"))
    proxy = os.environ.get("TINVEST_HTTPS_PROXY", "")
    password = urlsplit(proxy).password or ""
    decoded = json.dumps(payload, ensure_ascii=False).encode()
    for secret in (os.environ.get("TINVEST_TOKEN", "").strip(), proxy, password, unquote(password)):
        if secret and (secret.encode() in raw or secret.encode() in decoded):
            raise ValueError("Unsafe response")
    schedules = name == "trading_schedules"
    rows = payload["exchanges" if schedules else "instruments"]
    if not isinstance(rows, list) or not rows or any(not isinstance(x, dict) for x in rows):
        raise ValueError("Empty reference response")
    if schedules:
        if not any(d["date"][:10] == day for x in rows for d in x.get("days", [])):
            raise ValueError("Missing calendar")
    elif not all(x.get("uid") and x.get("ticker") for x in rows):
        raise ValueError("Missing identity")
    return rows


def snapshot(folder, day, started):
    datasets, counts, highlights = {}, {}, {}
    failed = False
    try:
        with open_client("public_l2") as client:
            for name, method, params in requests(day):
                info = datasets[name] = dict(received_at_utc=None, sha256=None, file=None, error=None)
                try:
                    raw = client.call_raw("InstrumentsService/" + method, params)
                    info["received_at_utc"] = now()
                    rows = parse(raw, name, str(day))
                    filename = name + ".json.gz"
                    atomic(folder / filename, gzip.compress(raw, mtime=0))
                    counts[name] = len(rows)
                    info.update(file=filename, sha256=hashlib.sha256(raw).hexdigest(),
                                raw_bytes=len(raw))
                    for item in rows:
                        if item.get("ticker") in WATCH:
                            highlights.setdefault(item["ticker"], []).append(
                                {field: item.get(field) for field in FIELDS})
                except Exception as exc:
                    info["error"] = type(exc).__name__
    except Exception:
        failed = True
    errors = int(failed) + sum(bool(item["error"]) for item in datasets.values())
    summary = dict(session_date_msk=str(day), started_at_utc=started.isoformat(),
                   finished_at_utc=now(), snapshot_dir=str(folder), counts=counts,
                   errors_count=errors, status="error" if errors else "ok", client_error=failed)
    meta = dict(summary, datasets=datasets, highlights=highlights)
    atomic(folder / "meta.json", json.dumps(meta, ensure_ascii=False, indent=2).encode())
    atomic(folder.parent.parent / "health_status.json", json.dumps(summary).encode())
    print(json.dumps({"status": summary["status"], "errors_count": errors, "counts": counts}))
    return int(bool(errors))


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--date", type=date.fromisoformat)
    parser.add_argument("--output-dir", type=Path, default=BASE)
    args = parser.parse_args(argv)
    started = datetime.now(UTC)
    day = args.date or started.astimezone(MOSCOW).date()
    base = ROOT / BASE
    out = (ROOT / args.output_dir).resolve()
    folder = out / str(day) / started.strftime("%Y%m%dT%H%M%S%fZ")
    if base.resolve() != base or not out.is_relative_to(base) or folder.resolve() != folder:
        parser.error("output must stay inside data/live_tinvest_ref")
    try:
        folder.mkdir(parents=True, exist_ok=False)
        return snapshot(folder, day, started)
    except OSError:
        print("Reference snapshot storage failure")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
