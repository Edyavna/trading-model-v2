"""Direct public Bank of Russia snapshots, independent of exchange and broker clients."""
import argparse
import gzip
import hashlib
import json
import math
import time
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from uuid import uuid4
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import httpx

ROOT = Path(__file__).resolve().parents[3]
BASE = Path("data/live_cbr")
SOURCES = {"ruonia": "hd_base/ruonia/dynamics/", "key_rate": "hd_base/KeyRate/",
           "xml_daily": "scripts/XML_daily.asp"}


class _Rows(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows = []
        self.cells = []
        self.parts = None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.cells = []
        elif tag == "td":
            self.parts = []

    def handle_data(self, data):
        if self.parts is not None:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == "td" and self.parts is not None:
            self.cells.append("".join(self.parts).strip())
            self.parts = None
        elif tag == "tr" and self.cells:
            self.rows.append(self.cells)


def iso(value):
    return datetime.strptime(value, "%d.%m.%Y").date().isoformat()


def number(value):
    result = float("".join(value.split()).replace(",", "."))
    if not math.isfinite(result):
        raise ValueError("Nonfinite value")
    return result


def positive_count(value):
    count = int("".join(value.split()))
    if count <= 0:
        raise ValueError("Invalid count")
    return count


def parse(name, raw):
    if name == "xml_daily":
        root = ElementTree.fromstring(raw)
        day = iso(root.attrib["Date"])
        currencies = [dict(date=day, code=v.findtext("CharCode"),
                           nominal=positive_count(v.findtext("Nominal")),
                           value=number(v.findtext("Value"))) for v in root.findall("Valute")]
        if (not {"USD", "EUR", "CNY"} <= {v["code"] for v in currencies}
                or any(not v["code"] or v["value"] <= 0 for v in currencies)):
            raise ValueError("Incomplete currency table")
        return currencies
    parser = _Rows()
    parser.feed(raw.decode("utf-8-sig"))
    parser.close()
    records = []
    for cells in parser.rows:
        if not cells[0][:1].isdigit():
            continue
        if len(cells) != (11 if name == "ruonia" else 2):
            raise ValueError("Unexpected rate table")
        row = dict(date=iso(cells[0]), rate=number(cells[1]))
        if name == "ruonia":
            row.update(volume_bln=number(cells[2]), trades=positive_count(cells[3]),
                       participants=positive_count(cells[4]), publication_date=iso(cells[-1]))
            if row["volume_bln"] <= 0 or row["publication_date"] < row["date"]:
                raise ValueError("Invalid RUONIA row")
        records.append(row)
    if not records or len({r["date"] for r in records}) != len(records):
        raise ValueError("Missing or duplicate rate dates")
    return sorted(records, key=lambda x: x["date"], reverse=True)


def atomic(path, content):
    temp = path.with_suffix("." + uuid4().hex + ".tmp")
    try:
        temp.write_bytes(content)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def fetch(client, info):
    for attempt in range(3):
        info.update(attempts=attempt + 1, http_status=None, received_at_utc=None)
        try:
            response = client.get(info["url"])
        except httpx.TransportError:
            if attempt == 2:
                raise
        else:
            status = response.status_code
            info.update(http_status=status, received_at_utc=datetime.now(UTC).isoformat())
            if status == 200:
                return response.content
            if status != 429 and status < 500:
                break
        if attempt < 2:
            time.sleep(2**attempt)
    raise ValueError("CBR request failed")


def collect(client, folder, started):
    datasets, parsed = {}, {}
    for name, path in SOURCES.items():
        info = datasets[name] = dict(url="https://www.cbr.ru/" + path, error=None,
                                     file=None, sha256=None)
        try:
            raw = fetch(client, info)
            filename = name + (".xml.gz" if name == "xml_daily" else ".html.gz")
            atomic(folder / filename, gzip.compress(raw, mtime=0))
            info.update(file=filename, sha256=hashlib.sha256(raw).hexdigest(), raw_bytes=len(raw))
            parsed[name] = parse(name, raw)
        except Exception as exc:
            info["error"] = type(exc).__name__
    atomic(folder / "parsed.json.gz", gzip.compress(json.dumps(parsed).encode(), mtime=0))
    errors = len(SOURCES) - len(parsed)
    summary = dict(session_date_msk=folder.parent.name, snapshot_dir=str(folder),
                   started_at_utc=started.isoformat(), finished_at_utc=datetime.now(UTC).isoformat(),
                   counts={k: len(v) for k, v in parsed.items()},
                   highlights={k: v[0] for k, v in parsed.items() if k != "xml_daily"},
                   errors_count=errors, status="error" if errors else "ok")
    atomic(folder / "meta.json", json.dumps(dict(summary, datasets=datasets), indent=2).encode())
    atomic(folder.parent.parent / "health_status.json", json.dumps(summary).encode())
    print(json.dumps({"status": summary["status"], "errors_count": errors}))
    return int(bool(errors))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=BASE)
    args = parser.parse_args(argv)
    start = datetime.now(UTC)
    day = str(start.astimezone(ZoneInfo("Europe/Moscow")).date())
    base = ROOT / BASE
    out = (ROOT / args.output_dir).resolve()
    folder = out / day / start.strftime("%Y%m%dT%H%M%S%fZ")
    if base.resolve() != base or not out.is_relative_to(base) or folder.resolve() != folder:
        parser.error("output must stay inside data/live_cbr")
    try:
        folder.mkdir(parents=True, exist_ok=False)
        with httpx.Client(verify=True, trust_env=False, follow_redirects=False,
                          timeout=httpx.Timeout(20, connect=10)) as client:
            return collect(client, folder, start)
    except OSError:
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
