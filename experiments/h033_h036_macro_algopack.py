"""Stage 1 gross diagnostics. No portfolio or trading decisions."""

import argparse
import json
import re
import sys
from bisect import bisect_right
from collections import defaultdict, namedtuple
from contextlib import redirect_stdout
from datetime import date
from itertools import groupby
from math import isfinite, log, nan
from pathlib import Path

import numpy as np
import polars as pl

from experiments.h028_h030_futoi_commodities import (
    END,
    EXPECTED_SHA,
    START,
    Observation,
    decision,
    intervals,
    metrics,
    risk_free,
    series,
    standard_rank,
    zscore,
)
from scripts.verify_data_manifest import verify

KEYS = ("H-033", "H-034", "H-035", "H-036")
TRADE = "algopack_tradestats_daily"
BOOK = "algopack_obstats_daily"
PINS = {
    "stocks_daily_adjusted": EXPECTED_SHA,
    TRADE: "e55959dcf6f5bde6cab4c00b328892c247761998f2667d6999adc6138e93cd2d",
    BOOK: "581dafa94d58af15e0dbb98c5d54f9881cac2da3c9dd74e2cf2330cda63ae9ce",
}
TABLES = (*PINS, "indices_daily", "risk_free_daily", "universe_pit")
Flow = namedtuple("Flow", (*Observation._fields, "window"))


def positive(x):
    return x is not None and isfinite(x) and x > 0


def change(values, end, start):
    a, b = values.get(end), values.get(start)
    return a / b - 1 if positive(a) and positive(b) else nan


def baskets(frame, days):
    groups = defaultdict(dict)
    for d, k, s in frame.select("effective_date", "liquidity_rank", "secid").iter_rows():
        ranks = groups[str(d)]
        if k is not None and 1 <= k <= 20:
            if k in ranks or s in ranks.values():
                raise ValueError("Duplicate PIT member or rank")
            ranks[k] = s
    dates = sorted(groups)
    return [groups[dates[j - 1]] if (j := bisect_right(dates, d)) else {} for d in days]


def index_rows(frame):
    rows = {(r["tradedate"], r["secid"]): r for r in frame.iter_rows(named=True)}
    if len(rows) != frame.height:
        raise ValueError("Duplicate daily key")
    return rows


def same(row):
    return (row.get("main_max_systime") or "")[:10] == row["tradedate"]


def market(rows, basket, d):
    values = []
    for rank, s in basket.items():
        row = rows.get((d, s))
        if rank <= 10 and row and (x := row["main_imbalance"]) is not None and isfinite(x):
            values.append((x, same(row)))
    if len(values) < 8:
        return None
    return float(np.mean([x for x, _ in values])), all(ok for _, ok in values)


def factor(row, trade):
    if not row:
        return nan
    if not trade:
        x = row["main_imbalance_val_mean"]
        return x if x is not None and isfinite(x) else nan
    a, b = row["main_avg_b"], row["main_avg_s"]
    return log(a) - log(b) if positive(a) and positive(b) else nan


def build(data):
    days = sorted(series(data["indices_daily"], "IMOEX"))
    dates = list(map(date.fromisoformat, days))
    rgbi, market_close = (series(data["indices_daily"], s) for s in ("RGBI", "MCFTR"))
    rates = {
        date.fromisoformat(d): v / 100
        for d, v in series(data["risk_free_daily"], "RUSFAR").items()
        if v is not None and isfinite(v)
    }
    pit = baskets(data["universe_pit"], days)
    trade, book = index_rows(data[TRADE]), index_rows(data[BOOK])
    prices = defaultdict(dict)
    for key, row in index_rows(data["stocks_daily_adjusted"]).items():
        d, s = key
        prices[s][d] = row["close"]
    flow = [market(trade, b, d) for b, d in zip(pit, days, strict=True)]
    out = {k: [] for k in KEYS}
    for i in range(20, len(days) - 11):
        d = days[i]
        if not START <= d <= END:
            continue
        past, entry, exit_day = days[i - 20], days[i + 1], days[i + 11]
        c = change(market_close, d, past)
        y = change(market_close, exit_day, entry) - risk_free(dates[i + 1 : i + 12], rates)
        if isfinite(c) and isfinite(y):
            signal = change(rgbi, d, past)
            if isfinite(signal):
                out["H-033"].append(Observation(d, "RGBI", signal, y, c))
            z = zscore(flow[i - 19 : i + 1])
            if z and isfinite(z[0]):
                out["H-034"].append(Flow(d, "flow", z[0], y, c, flow[i][1], z[1]))
        for k, table in (("H-035", trade), ("H-036", book)):
            panel = []
            for s in pit[i].values():
                p = prices[s]
                c, y = change(p, d, past), change(p, exit_day, entry)
                x = float(
                    np.mean(
                        [
                            factor(table.get((day, s)), table is trade)
                            for day in days[i - 19 : i + 1]
                        ]
                    )
                )
                if all(map(isfinite, (x, y, c))):
                    panel.append(Observation(d, s, x, y, c, same(table[d, s])))
            if len(panel) >= 10 and all(
                np.ptp(col) > 0 for col in np.array([r[2:5] for r in panel]).T
            ):
                out[k].extend(panel)
    return out


def cross(rows, bootstrap):
    daily = []
    for _, group in groupby(rows, key=lambda r: r.day):
        x, y, c = np.array([r[2:5] for r in group]).T
        yr = standard_rank(y)
        lo, hi = np.quantile(x, [0.2, 0.8])
        spread = y[x >= hi].mean() - y[x <= lo].mean() if hi > lo else 0
        daily.append(
            (np.mean(standard_rank(x) * yr), np.mean(standard_rank(c) * yr), spread, hi > lo)
        )
    result = metrics([], 10, bootstrap=bootstrap)
    result["spread_dates"] = 0
    if daily:
        ic, control, spread, has = np.array(daily).T
        result.update(
            dates=len(daily),
            spread_dates=int(has.sum()),
            observations=len(rows),
            rank_ic=float(ic.mean()),
            control_rank_ic=float(control.mean()),
            delta_ic=float(ic.mean() - control.mean()),
            spread=float(spread.sum() / has.sum()) if has.sum() else None,
        )
        if bootstrap:
            ones = np.ones(len(ic))
            blocks = np.column_stack((ic, ones, spread, has, ones * 0, ones))
            result["rank_ic_ci"], result["spread_ci"] = intervals(blocks, 10, seed=33)
    return result


def summarize(key, rows):
    panel = key in KEYS[2:]

    def score(sample, bootstrap=True):
        return (
            cross(sample, bootstrap) if panel else metrics(sample, 10, bootstrap=bootstrap, seed=33)
        )

    result = score(rows)
    annual = {
        str(y): score([r for r in rows if r.day.startswith(str(y))], False)
        for y in range(2022, 2026)
    }
    limits = []
    if key != "H-033":
        limits.append("uncertified_publication_timing")
        rejected = {r.day for r in rows if not r.certified}
        result["same_day_systime"] = score([r for r in rows if r.day not in rejected])
    if key == "H-034":
        result["same_day_systime_window"] = score([r for r in rows if r.window])
    if panel:
        limits.append("partial_adjustment")
    result.update(
        evaluated=True,
        horizon=10,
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
    if not re.fullmatch(r"ma-[0-9]{8}-[A-Za-z0-9][A-Za-z0-9_-]*", run):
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
