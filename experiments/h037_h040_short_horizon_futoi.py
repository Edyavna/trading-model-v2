"""Preregistered gross diagnostics for short equity horizons and Si positioning."""

import argparse
import json
import re
import sys
from collections import defaultdict
from contextlib import redirect_stdout
from datetime import date
from itertools import groupby
from math import isfinite, nan
from pathlib import Path

import numpy as np
import polars as pl

from experiments.h028_h030_futoi_commodities import (
    END,
    START,
    Observation,
    decision,
    intervals,
    metrics,
    series,
    snapshot,
    zscore,
)
from experiments.h033_h036_macro_algopack import (
    BOOK,
    TRADE,
    Flow,
    baskets,
    change,
    cross,
    factor,
    index_rows,
    same,
)
from experiments.h033_h036_macro_algopack import (
    PINS as MACRO_PINS,
)
from scripts.verify_data_manifest import verify

KEYS = ("H-037", "H-038", "H-039", "H-040")
PINS = MACRO_PINS.copy()
TABLES = (*PINS, "indices_daily", "universe_pit", "futoi_daily")
SEED = 37


def stock_panels(data, days):
    pit = baskets(data["universe_pit"], days)
    trade, book = index_rows(data[TRADE]), index_rows(data[BOOK])
    prices = defaultdict(dict)
    for (d, s), row in index_rows(data["stocks_daily_adjusted"]).items():
        prices[s][d] = row["close"]
    out = {k: [] for k in KEYS[:3]}
    for i in range(3, len(days) - 3):
        d = days[i]
        if d < START or days[i + 3] > END:
            continue
        panels = {k: [] for k in out}
        for s in pit[i].values():
            p = prices[s]
            c = change(p, d, days[i - 3])
            y = change(p, days[i + 3], days[i + 1])
            if not (isfinite(c) and isfinite(y)):
                continue
            window = [trade.get((day, s)) for day in days[i - 2 : i + 1]]
            current = window[-1]
            ob = book.get((d, s))
            check = float(np.mean([factor(row, True) for row in window]))
            flow = current.get("main_imbalance") if current else None
            for key, x, control, row in (
                ("H-037", check, c, current),
                ("H-038", -flow if flow is not None else nan, -c, current),
                ("H-039", factor(ob, False), c, ob),
            ):
                if isfinite(x):
                    ok = key == "H-037" and all(same(v) for v in window)
                    panels[key].append(Flow(d, s, x, y, control, same(row), ok))
        for key, panel in panels.items():
            if len(panel) >= 10 and all(
                np.ptp(col) > 0 for col in np.array([r[2:5] for r in panel]).T
            ):
                out[key].extend(panel)
    return out


def sector_rows(data, days):
    oil, metals, finance = (
        series(data["indices_daily"], s) for s in ("MOEXOG", "MOEXMM", "MOEXFN")
    )

    def relative(end, start):
        return 0.5 * (change(oil, end, start) + change(metals, end, start)) - change(
            finance, end, start
        )

    grouped = defaultdict(list)
    for row in data["futoi_daily"].filter(pl.col("ticker") == "Si").iter_rows(named=True):
        grouped[row["trade_session_date"]].append(row)
    history = [snapshot(grouped[d], n) for d, n in zip(days[:-1], days[1:], strict=True)]
    rows = []
    for i in range(20, len(days) - 11):
        d = days[i]
        if d < START or days[i + 11] > END:
            continue
        window = history[i - 19 : i + 1]
        if any(v is None or not isfinite(v[0]) for v in window):
            continue
        z = zscore(window)
        c = relative(d, days[i - 20])
        y = relative(days[i + 11], days[i + 1])
        if z and all(map(isfinite, (z[0], c, y))):
            rows.append(Observation(d, "Si", z[0], y, c, days[i - 19] >= "2025-01-01" and z[1]))
    return rows


def build(data):
    days = sorted(series(data["indices_daily"], "IMOEX"))
    return {**stock_panels(data, days), "H-040": sector_rows(data, days)}


def score(key, rows, bootstrap=True):
    if key == "H-040":
        return metrics(rows, 10, bootstrap=bootstrap, seed=SEED)
    result = cross(rows, False)
    if bootstrap:
        # Keep the original daily ranks and resample whole dates, including tied tails.
        blocks = []
        for _, group in groupby(rows, key=lambda x: x.day):
            daily = cross(list(group), False)
            blocks.append((daily["rank_ic"], 1, daily["spread"] or 0, daily["spread_dates"], 0, 1))
        result["rank_ic_ci"], result["spread_ci"] = intervals(np.asarray(blocks), 5, seed=SEED)
    return result


def summarize(key, rows):
    result = score(key, rows)
    annual = {
        str(y): score(key, [r for r in rows if r.day.startswith(str(y))], False)
        for y in range(2022, 2026)
    }
    limits = ["uncertified_publication_timing"]
    if key == "H-040":
        result["certified_2025"] = score(key, [r for r in rows if r.certified])
    else:
        limits.append("partial_adjustment")
        for field, label in [
            ("certified", "same_day_systime"),
            ("window", "same_day_systime_window"),
        ]:
            if field == "window" and key != "H-037":
                continue
            excluded = {r.day for r in rows if not getattr(r, field)}
            result[label] = score(key, [r for r in rows if r.day not in excluded])
    result.update(
        evaluated=True,
        horizon=10 if key == "H-040" else 2,
        annual=annual,
        limitations=limits + ["gross_only", "no_trading_permission"],
        status=decision(
            result["rank_ic"],
            result["rank_ic_ci"][0],
            result["control_rank_ic"],
            [a["rank_ic"] for a in annual.values()],
        ),
    )
    return result


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("run_id")
    run = parser.parse_args(argv).run_id
    if not re.fullmatch(r"sh-[0-9]{8}-[A-Za-z0-9][A-Za-z0-9_-]*", run):
        raise ValueError("Invalid run ID")
    date.fromisoformat(run[3:11])
    root = Path.cwd()
    folder = root / "artifacts" / "runs" / run
    with redirect_stdout(sys.stderr):
        if folder.exists():
            raise FileExistsError(folder)
        verify(root)
        files = json.loads((root / "data/manifest.json").read_bytes())["files"]
        hashes = {f["path"]: f["sha256"] for f in files}
        paths = {name: f"data/processed/{name}.parquet" for name in TABLES}
        if not set(paths.values()) <= hashes.keys():
            raise ValueError("Missing manifest input")
        if any(hashes[paths[name]] != sha for name, sha in PINS.items()):
            raise ValueError("Unexpected SHA-256")
        folder.mkdir(parents=True, exist_ok=False)
        panel = build({name: pl.read_parquet(root / path) for name, path in paths.items()})
        report = dict(
            run_id=run,
            sha256={name: hashes[path] for name, path in paths.items()},
            results={k: summarize(k, v) for k, v in panel.items()},
        )
        payload = json.dumps(report, allow_nan=False)
        (folder / "report.json").write_text(payload, encoding="utf8")
    print(payload)


if __name__ == "__main__":
    main()
