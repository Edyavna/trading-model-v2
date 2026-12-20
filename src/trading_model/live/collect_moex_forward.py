"""Direct ISS snapshots. No trading or broker dependencies."""

import argparse
import gzip
import hashlib
import json
import os
import ssl
import time
from datetime import UTC, date, datetime
from http.client import HTTPException
from pathlib import Path
from urllib import request
from urllib.error import HTTPError
from uuid import uuid4
from zoneinfo import ZoneInfo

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


class DirectHTTPS(request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def opener(ca):
    ctx = ssl.create_default_context()
    ctx.load_verify_locations(cafile=str(ca))
    return request.build_opener(
        request.ProxyHandler({}), request.HTTPSHandler(context=ctx), DirectHTTPS()
    )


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


def fetch(client, d, token):
    target = d["url"]
    if token and target.startswith(APIM + FUTOI):
        target = request.Request(target)
        target.add_unredirected_header("Authorization", "Bearer " + token)
    for attempt in range(3):
        d.update(http_status=None, server_date_header=None, received_at_utc=None)
        try:
            with client.open(target, timeout=25) as r:
                d.update(http_status=r.status, server_date_header=r.headers.get("Date"))
                raw = r.read()
                d["received_at_utc"] = now()
                return raw
        except HTTPError as exc:
            d.update(
                http_status=exc.code,
                server_date_header=exc.headers.get("Date"),
                received_at_utc=now(),
            )
            exc.close()
            if attempt == 2 or not (exc.code == 429 or 500 <= exc.code < 600):
                raise
        except (OSError, HTTPException):
            if attempt == 2:
                raise
        time.sleep(2**attempt)
    raise RuntimeError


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
    return result


def collect(client, folder, name, url, token):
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
        raw = fetch(client, d, token)
        if token and (token.encode() in raw or token in str(d["server_date_header"])):
            d["server_date_header"] = None
            raise ValueError("credential echo")
        obj = json.loads(raw.decode("utf-8-sig"))
        if token and token in json.dumps(obj, ensure_ascii=False):
            raise ValueError("encoded credential echo")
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
    for name, url in endpoints(day, args.include_intraday or slot == "post_evening"):
        datasets[name], objects[name] = collect(client, folder, name, url, token)
    errors = sum(d["error"] is not None for d in datasets.values())
    summary = dict(
        rows_written=sum(d["row_count"] for d in datasets.values()),
        errors_count=errors,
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
            highlights=highlights(objects, day),
            futoi_source="algopack_apim" if token else "iss_public",
        ),
    )
    save(
        health,
        dict(
            **summary,
            last_run_utc=finished,
            last_ok_utc=last if errors else finished,
            datasets_ok=len(datasets) - errors,
        ),
    )
    print(json.dumps(summary))
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
