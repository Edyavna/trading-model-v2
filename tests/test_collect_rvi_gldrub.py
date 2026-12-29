"""Offline ISS pages with a synthetic IMOEX calendar."""
import json
import ssl
import sys
from datetime import date, timedelta
from pathlib import Path

import httpx
import polars as pl
import pytest


@pytest.fixture
def daily(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path("scripts/collectors").resolve()))
    import download_rvi_gldrub_daily as collector

    out = tmp_path / "data/processed"
    out.mkdir(parents=True)
    dates = [str(date(2022, 3, 28) + timedelta(days=i)) for i in range(957)] + ["2025-12-30"]
    pl.DataFrame({"secid": ["IMOEX"] * 958, "tradedate": dates}).write_parquet(out / "indices_daily.parquet")
    return collector, out, dates


def collect(daily, fault=None, cli=None):
    collector, out, dates = daily
    calls = []

    def respond(request):
        params = request.url.params
        assert request.url.host == "iss.moex.com"
        assert (params["from"], params["till"]) == ("2021-01-01", "2025-12-31")
        gold = request.url.path.endswith("/CETS/securities/GLDRUB_TOM.json")
        assert gold or request.url.path.endswith("/RTSI/securities/RVI.json")
        fields = "BOARDID,SECID,TRADEDATE,OPEN,HIGH,LOW,CLOSE" + (",WAPRICE,NUMTRADES" if gold else "")
        assert params["history.columns"] == fields
        start = int(params["start"])
        calls.append((gold, start))
        assert start in (0, 500)
        rows = []
        for day in dates[::-1][start:start + 500]:
            row = ["CETS", "GLDRUB_TOM"] if gold else ["RTSI", "RVI"]
            rows.append(row + [day, 1, 3, 1, 2] + ([2, 4] if gold else []))
        cursor = [start, 958, 500]
        if gold and start and fault:
            fault(rows, cursor)
        return httpx.Response(200, json={
            "history": {"columns": fields.split(","), "data": rows},
            "history.cursor": {"data": [cursor]},
        })

    transport = httpx.MockTransport(respond)
    if cli is None:
        with httpx.Client(transport=transport) as client:
            collector.collect(client, out)
    else:
        def mock_client(ctx, read):
            assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname
            return httpx.Client(transport=transport)

        cli.setattr(collector, "ROOT", out.parent.parent)
        cli.setattr(collector, "proxy_url", lambda: True)
        cli.setattr(collector, "new_client", mock_client)
        cli.setattr(sys, "argv", ["collector", "--ca-file", "configs/Russian_Trusted_Root_CA.cer"])
        collector.main()
    assert calls == [(False, 0), (False, 500), (True, 0), (True, 500)]


def test_paginated_pair_and_manifest(daily, monkeypatch):
    import build_data_manifest as manifest

    _, out, dates = daily
    collect(daily)
    for name in ("rvi_daily", "gldrub_daily"):
        frame = pl.read_parquet(out / f"{name}.parquet")
        assert frame["tradedate"].to_list() == dates
        assert frame["close"].to_list() == [2] * 958
        print(name, frame.height, dates[0], dates[-1])
    assert frame["numtrades"].sum() == 958 * 4
    monkeypatch.setattr(manifest, "ROOT", out.parent.parent)
    monkeypatch.setattr(manifest, "OUT", out)
    monkeypatch.setattr(manifest, "universe", lambda: pytest.fail("unexpected analysis"))
    target = out.parent / "manifest.json"
    old = {"path": "data/processed/old.parquet", "sha256": "a" * 64}
    target.write_text(json.dumps({"files": [old]}))
    for _ in range(2):
        manifest.main(register_rvi_gldrub=True)
        files = json.loads(target.read_bytes())["files"]
        assert len(files) == 3 and files[0] == old
        for item in files[1:]:
            assert item["rows"] == 958
            assert item["commands"] == [
                "uv run --locked python scripts/collectors/download_rvi_gldrub_daily.py --ca-file <MOEX_CA>"
            ]


@pytest.mark.parametrize("field,value", [
    (2, "2026-01-05"), (2, "2020-12-31"), (0, "OTHER"), (1, "OTHER"),
    (2, "2025-12-30"), (6, 0), (6, -1), (6, None), (2, "2021-01-04"),
    ("cursor", 0),
], ids=["future", "past", "board", "secid", "duplicate", "zero", "negative", "null", "gap", "cursor"])
def test_invalid_pair_not_published(daily, field, value):
    def corrupt(rows, cursor):
        if field == "cursor":
            cursor[0] = value
        else:
            rows[0][field] = value

    with pytest.raises(ValueError):
        collect(daily, corrupt)
    assert list(daily[1].glob("*_daily.parquet")) == [daily[1] / "indices_daily.parquet"]


def test_cli_history_to_parquet(daily, monkeypatch):
    for close in (1.5, 2.5):
        def change(rows, cursor, value=close):
            rows[0][6] = value

        collect(daily, change, cli=monkeypatch)
        saved = pl.read_parquet(daily[1] / "gldrub_daily.parquet")
        observed = saved["close"][-501]
        print("ISS close", close, "Parquet close", observed)
        assert observed == close
