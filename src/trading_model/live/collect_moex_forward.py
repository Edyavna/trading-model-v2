"""ISS snapshots. No trading or broker dependencies."""

import argparse
import gzip
import hashlib
import json
import os
import ssl
import time
from datetime import UTC, date, datetime
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx

from trading_model import moex_transport as transport

ROOT = Path(__file__).resolve().parents[3]
CA = ROOT / "configs/Russian_Trusted_Root_CA.cer"
ISS = "https://iss.moex.com/iss/"
APIM = "https://apim.moex.com/iss/"
FUTOI = "analyticalproducts/futoi/securities"
TICKERS = ("MX", "IMOEXF", "Si", "USDRUBF", "CR", "CNYRUBF", "BR", "GD", "NG", "SR", "GZ", "LK")
MARKETS = {
    "forts_rfud": "futures/markets/forts/boards/RFUD",
    "indices_all": "stock/markets/index",
    "equities_tqbr": "stock/markets/shares/boards/TQBR",
    "equities_tqtf": "stock/markets/shares/boards/TQTF",
    "fx_cets": "currency/markets/selt/boards/CETS",
}


EXTRA_TICKERS = ("GLDRUBF", "SBERF", "GAZPF", "MM", "RB", "SV", "Eu", "EURRUBF",
                 "NR", "GL", "CC", "BT")
ALGO = ("eq/tradestats", "eq/obstats", "eq/hi2", "fo/tradestats")
ALGO_PATH = "datashop/algopack/"
EXTRA_ISS = {
    "forts_ropt": "engines/futures/markets/options/boards/ROPT/securities",
    "bonds_tqob": "engines/stock/markets/bonds/boards/TQOB/securities",
    "bonds_tqcb": "engines/stock/markets/bonds/boards/TQCB/securities",
    "zcyc": "engines/stock/zcyc",
    "rusfar": "statistics/engines/stock/markets/index/rusfar",
    "sitenews": "sitenews",
    "events": "events",
}


def additional(day, intraday):
    for name, path in EXTRA_ISS.items():
        only = "&iss.only=securities,marketdata" if path.endswith("/securities") else ""
        yield name, ISS + path + ".json?iss.meta=off" + only
    if intraday:
        for ticker in EXTRA_TICKERS:
            yield f"futoi_intraday/{ticker}", ISS + f"{FUTOI}/{ticker}.json?from={day}&till={day}&iss.meta=off"


def algo_snapshot(client, folder, product, day, token):
    name = "algopack/" + product.replace("/", "_") + "_latest"
    url = APIM + ALGO_PATH + product + f".json?date={day}&latest=1&iss.meta=off"
    pages = []
    offset = 0
    total = columns = None
    stamps = []
    seen = set()
    error = None
    while True:
        suffix = f"_{offset}" if offset else ""
        target = url + (f"&start={offset}" if offset else "")
        page, obj = collect(client, folder, name + suffix, target, token)
        pages.append(page)
        if page["error"]:
            error = page["error"]
            break
        try:
            cursor = obj["data.cursor"]
            index = dict(zip(map(str.lower, cursor["columns"]), cursor["data"][0], strict=True))
            data = obj["data"]
            fields = list(map(str.lower, data["columns"]))
            if total is None:
                total, columns = index["total"], fields
            rows = data["data"]
            if (index["index"] != offset or index["total"] != total or fields != columns
                    or offset + len(rows) > total or not rows and offset < total
                    or len(pages) > 100 or page["sha256"] in seen):
                raise ValueError("Invalid cursor")
            seen.add(page["sha256"])
            time_index = fields.index("systime")
            try:
                current = [row[time_index] for row in rows]
                for stamp in current:
                    if not isinstance(stamp, str) or len(stamp) < 19:
                        raise ValueError("Invalid timestamp")
                    datetime.fromisoformat(stamp)
            except ValueError:
                error = "InvalidSystime"
                break
            stamps.extend(current)
            offset += len(rows)
            if offset == total:
                break
        except (KeyError, IndexError, TypeError, ValueError):
            error = "InvalidCursor"
            break
    return name, dict(pages[0], pages=pages, error=error, row_count=offset,
                      retries=sum(p["retries"] for p in pages), total=total,
                      max_systime=max(stamps, default=None))


def endpoints(day, intraday):
    yield "futoi_all_latest", ISS + FUTOI + ".json?iss.meta=off&latest=1"
    for name, path in MARKETS.items():
        yield (
            name,
            ISS + f"engines/{path}/securities.json?iss.meta=off&iss.only=securities,marketdata",
        )
    yield (
        "indicativerates",
        ISS + "statistics/engines/futures/markets/indicativerates/securities.json?iss.meta=off",
    )
    if intraday:
        for ticker in TICKERS:
            yield (
                f"futoi_intraday/{ticker}",
                ISS + f"{FUTOI}/{ticker}.json?from={day}&till={day}&iss.meta=off",
            )


class ForwardClient(transport.StreamCounter):
    def __init__(self, ca):
        self.ctx = ssl.create_default_context(cafile=str(ca))
        super().__init__()
        self.client = transport.new_client(self.ctx, 25)

    def get(self, url, headers):
        try:
            r = self.client.get(url, headers=headers)
        except (httpx.TransportError, OSError):
            pass
        else:
            self.observe(r)
            return r
        raise ConnectionError("MOEX transport failed")

    def reconnect(self):
        self.close()
        self.client = transport.new_client(self.ctx, 25)

    def close(self):
        self.client.close()


def opener(ca):
    return ForwardClient(ca)


def now():
    return datetime.now(UTC).isoformat()


def atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix("." + uuid4().hex + ".tmp")
    try:
        tmp.write_bytes(data)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def save(path, obj):
    atomic(path, json.dumps(obj, ensure_ascii=False, indent=2).encode())


def fetch(client, d, token, *, guard=None):
    target = d["url"]
    headers = {}
    if token and target.startswith((APIM + FUTOI, APIM + ALGO_PATH)):
        headers["Authorization"] = "Bearer " + token
    for attempt in range(3):
        d.update(http_status=None, server_date_header=None, received_at_utc=None, retries=attempt)
        try:
            r = client.get(target, headers=headers)
        except (OSError, httpx.TransportError):
            if attempt == 2:
                break
            client.reconnect()
        else:
            raw = r.read()
            transport.check_echo(guard or token, r.headers, raw)
            d.update(
                http_status=r.status_code,
                server_date_header=r.headers.get("Date"),
                received_at_utc=now(),
            )
            if 200 <= r.status_code < 300:
                return raw
            if attempt == 2 or not (r.status_code == 429 or 500 <= r.status_code < 600):
                raise ValueError("HTTP failure")
        time.sleep(2**attempt)
    raise ConnectionError("MOEX retries exhausted")


def highlights(data, day=None):
    def rows(name, table=None):
        for key, t in data.get(name, {}).items():
            if table is None or key.lower() == table:
                for row in t["data"]:
                    yield dict(zip(map(str.lower, t["columns"]), row, strict=True))

    mx = [r for r in rows("futoi_all_latest") if r.get("ticker") == "MX"]
    groups = {str(r.get("clgroup")).upper(): r.get("pos") for r in mx}
    info = {k: (mx[0].get(k) if mx else None) for k in ("tradedate", "tradetime", "systime")}
    try:
        info["lag_calendar_days"] = (
            date.fromisoformat(day) - date.fromisoformat(info["tradedate"])
        ).days
    except (ValueError, TypeError):
        info["lag_calendar_days"] = None
    info.update(
        groups_count=len(groups) if data.get("futoi_all_latest") else None,
        yur_pos=groups.get("YUR"),
        fiz_pos=groups.get("FIZ"),
    )
    result = {
        "MX": info,
        "forts_rfud": sum(1 for _ in rows("forts_rfud", "securities"))
        if any(k.lower() == "securities" for k in data.get("forts_rfud", {}))
        else None,
    }
    for sec in ("IMOEX", "RUSFAR", "RVI", "MCFTR", "LQDT"):
        names = ("equities_tqbr", "equities_tqtf") if sec == "LQDT" else ("indices_all",)
        values = [
            r.get(k)
            for name in names
            for r in rows(name, "marketdata")
            if r.get("secid") == sec
            for k in ("currentvalue", "last", "marketprice", "closeprice")
        ]
        if values:
            result[sec] = next((v for v in values if v is not None), None)
    for key, table in (("forts_ropt", "securities"), ("bonds_tqob", "securities"),
                       ("bonds_tqcb", "securities"), ("zcyc", "yearyields"),
                       ("rusfar", "analytics"), ("events", "events"), ("sitenews", "sitenews")):
        if key in data:
            result["rusfar_rows" if key == "rusfar" else key] = len(data[key][table]["data"]) if table in data[key] else None
    if "forts_ropt" in data:
        codes = {r.get("secid") for k in ("marketdata", "securities") for r in rows("fx_cets", k)}
        for code in ("GLDRUB_TOM", "CNYRUB_TOM"):
            result[code] = code in codes
    return result


def collect(client, folder, name, url, token, *, guard=None):
    if token and (name == "futoi_all_latest" or name.startswith("futoi_intraday/")):
        url = APIM + url.removeprefix(ISS)
    d = dict(
        url=url,
        file=None,
        http_status=None,
        server_date_header=None,
        received_at_utc=None,
        raw_bytes=0,
        sha256=None,
        tables={},
        row_count=0,
        error=None,
    )
    try:
        raw = fetch(client, d, token, guard=guard)
        transport.check_echo(token, raw)
        obj = json.loads(raw.decode("utf-8-sig"))
        transport.check_echo(guard or token, json.dumps(obj, ensure_ascii=False))
        file = name + ".json.gz"
        atomic(folder / file, gzip.compress(raw, mtime=0))
        d.update(file=file, raw_bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
        if not isinstance(obj, dict) or not obj:
            raise ValueError("missing tables")
        for key, t in obj.items():
            cols, rows = t["columns"], t["data"]
            if (
                not isinstance(cols, list)
                or not all(isinstance(c, str) for c in cols)
                or not isinstance(rows, list)
                or any(not isinstance(r, list) or len(r) != len(cols) for r in rows)
            ):
                raise ValueError("invalid table")
            d["tables"][key] = len(rows)
        d["row_count"] = sum(n for key, n in d["tables"].items() if not key.endswith(".cursor"))
        if any("ERROR_MESSAGE" in t["columns"] for t in obj.values()):
            d["error"] = "MoexApiError"
            return d, {}
        if name in EXTRA_ISS:
            expected = {"zcyc": {"params", "yearyields"}, "events": {"events"},
                        "sitenews": {"sitenews"}, "rusfar": {"analytics"}}
            if not expected.get(name, {"securities", "marketdata"}) <= obj.keys():
                d["error"] = "MissingTable"
                return d, {}
        return d, obj
    except Exception as exc:
        if token and token in str(d["server_date_header"]):
            d["server_date_header"] = None
        d["error"] = type(exc).__name__
        return d, {}


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--slot", required=True, choices=("pre_open", "post_main", "post_evening", "smoke")
    )
    parser.add_argument("--date", type=date.fromisoformat)
    parser.add_argument("--include-intraday", action="store_true")
    parser.add_argument("--extended", action="store_true")
    parser.add_argument("--include-algopack", action="store_true")
    parser.add_argument("--ca-file", type=Path, default=CA)
    parser.add_argument("--output-dir", type=Path, default=Path("data/live_moex"))
    args = parser.parse_args(argv)
    start = datetime.now(UTC)
    day = str(args.date or start.astimezone(ZoneInfo("Europe/Moscow")).date())
    slot = args.slot
    base = ROOT / "data/live_moex"
    out = (ROOT / args.output_dir).resolve()
    parent = out / day / slot
    if not out.is_relative_to(base) or parent.resolve() != parent:
        parser.error("output must stay inside data/live_moex")
    folder = parent / start.strftime("%Y%m%dT%H%M%S%fZ")
    folder.mkdir(parents=True, exist_ok=False)
    health = out / f"health_status-{slot}.json"
    try:
        last = json.loads(health.read_bytes()).get("last_ok_utc")
    except (OSError, ValueError, AttributeError):
        last = None
    client = opener(args.ca_file)
    token = os.environ.get("MOEX_ALGOPACK_TOKEN", "").strip()
    datasets, objects = {}, {}
    intraday = args.include_intraday or slot == "post_evening"
    extended = args.extended
    requested = args.include_algopack or (extended and slot in ("post_main", "post_evening"))
    algo_status = "missing_token" if requested else "disabled"
    algo_errors = 0
    source = "algopack_apim" if token else "iss_public"
    denied = None
    try:
        targets = list(endpoints(day, intraday))
        if extended:
            targets.extend(additional(day, intraday))
        for name, url in targets:
            auth = token if not denied else ""
            d, obj = collect(client, folder, name, url, auth, guard=token)
            if (extended and auth and name == "futoi_all_latest"
                    and d["http_status"] in (401, 403)):
                denied = d["http_status"]
                source = "iss_public"
                d, obj = collect(client, folder, name, url, "", guard=token)
            datasets[name], objects[name] = d, obj
        if requested and token:
            for product in ALGO:
                name, d = algo_snapshot(client, folder, product, day, token)
                datasets[name] = d
                algo_errors += int(bool(d["error"]))
            algo_status = "error" if algo_errors else "ok"
            if not algo_errors and any(d["row_count"] == 0 for k, d in datasets.items()
                                      if k.startswith("algopack/")):
                algo_status = "empty"
    finally:
        client.close()
    errors = sum(d["error"] is not None for d in datasets.values()) - algo_errors
    info = highlights(objects, day)
    if extended or requested:
        info["algopack"] = algo_status
    summary = dict(
        transport_mode=transport.mode(),
        connections=client.connections if isinstance(client, ForwardClient) else None,
        retries=sum(d["retries"] for d in datasets.values()),
        seconds=round((datetime.now(UTC) - start).total_seconds(), 3),
        rows_written=sum(d["row_count"] for d in datasets.values()),
        errors_count=errors, algopack_errors=algo_errors, algopack_status=algo_status,
        futoi_apim_denied=denied,
        status="error" if errors else "ok",
        slot=slot,
        snapshot_dir=str(folder),
    )
    finished = now()
    save(
        folder / "meta.json",
        dict(
            **summary,
            session_date_msk=day,
            started_at_utc=start.isoformat(),
            finished_at_utc=finished,
            host_tz=start.astimezone().tzname(),
            datasets=datasets,
            highlights=info,
            futoi_source=source,
        ),
    )
    save(
        health,
        dict(
            **summary,
            last_run_utc=finished,
            last_ok_utc=last if errors else finished,
            datasets_ok=len(datasets) - errors - algo_errors,
        ),
    )
    print(json.dumps(summary))
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
