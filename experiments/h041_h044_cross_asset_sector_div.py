"""Gross Stage 1 diagnostics for bonds, rotation, sectors and ex-dividend events."""

import argparse
import json
import re
import sys
from bisect import bisect_right
from collections import defaultdict, namedtuple
from contextlib import redirect_stdout
from datetime import date
from itertools import groupby
from math import isfinite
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
)
from experiments.h033_h036_macro_algopack import change, cross, index_rows, positive
from scripts.verify_data_manifest import verify

KEYS = ("H-041", "H-042", "H-043", "H-044")
SECTORS = ("MOEXOG", "MOEXFN", "MOEXMM", "MOEXCN", "MOEXIT", "MOEXEU", "MOEXTL", "MOEXCH", "MOEXRE")
PINS = {
    "stocks_daily_adjusted": EXPECTED_SHA,
    "dividends_reconciled": "4f228125f406bbcaee36921673d0c68e1ba19e775d7234656dd43b28e22614cb",
}
TABLES = (*PINS, "indices_daily", "risk_free_daily", "stocks_daily", "universe_pit")
SEED = 41
Event = namedtuple("Event", (*Observation._fields, "rf_excess"))


def valid(row):
    return all(map(isfinite, (row.signal, row.target, row.control)))


def events(data, days, market, rf):
    positions = {d: i for i, d in enumerate(days)}
    pit = defaultdict(set)
    for d, rank, s in (
        data["universe_pit"].select("effective_date", "liquidity_rank", "secid").iter_rows()
    ):
        members = pit[str(d)]
        if rank is not None and 1 <= rank <= 40:
            members.add(s)
    dates = sorted(pit)
    amounts = defaultdict(float)
    for s, ex, currency, a in (
        data["dividends_reconciled"]
        .select("secid", "ex_div_date", "currency", "amount")
        .iter_rows()
    ):
        if currency == "RUB" and positive(a) and str(ex) in positions:
            amounts[str(ex), s] += a
    raw = index_rows(data["stocks_daily"].select("tradedate", "secid", "close"))
    adjusted = defaultdict(dict)
    for (d, s), row in index_rows(
        data["stocks_daily_adjusted"].select("tradedate", "secid", "close")
    ).items():
        adjusted[s][d] = row["close"]
    rows = []
    for (d, s), amount in sorted(amounts.items()):
        i = positions[d]
        j = bisect_right(dates, d)
        if d < START or i < 21 or i + 21 >= len(days) or not j or s not in pit[dates[j - 1]]:
            continue
        cum = days[i - 1]
        price = raw.get((cum, s), {}).get("close")
        if not positive(price):
            continue
        start, end = days[i + 1], days[i + 21]
        stock = change(adjusted[s], end, start)
        y = stock - change(market, end, start)
        c = change(adjusted[s], cum, days[i - 21]) - change(market, cum, days[i - 21])
        row = Event(d, f"div:{s}", amount / price, y, c, False, stock - rf(i + 1, i + 21))
        if valid(row) and isfinite(row.rf_excess):
            rows.append(row)
    return rows


def build(data):
    prices = {s: series(data["indices_daily"], s) for s in ("IMOEX", "RGBI", "MCFTR", *SECTORS)}
    days = sorted(prices["IMOEX"])
    dates = list(map(date.fromisoformat, days))
    rates = {
        date.fromisoformat(d): v / 100
        for d, v in series(data["risk_free_daily"], "RUSFAR").items()
        if v is not None and isfinite(v)
    }

    def rf(a, b):
        return risk_free(dates[a : b + 1], rates)

    bonds, market = prices["RGBI"], prices["MCFTR"]
    out = {k: [] for k in KEYS}
    for i in range(60, len(days) - 21):
        d = days[i]
        if d < START or days[i + 21] > END:
            continue
        past, entry, end = days[i - 60], days[i + 1], days[i + 21]
        b60, m60 = change(bonds, d, past), change(market, d, past)
        b20 = change(bonds, end, entry)
        carry = rf(i - 60, i)
        bond = Observation(d, "RGBI", b60 - carry, b20 - rf(i + 1, i + 21), m60 - carry)
        if valid(bond):
            out["H-041"].append(bond)
        short = change(market, d, days[i - 20]) - change(bonds, d, days[i - 20])
        rotation = Observation(d, "rotation", m60 - b60, change(market, end, entry) - b20, short)
        if valid(rotation):
            out["H-042"].append(rotation)
        panel = []
        for code in SECTORS:
            p = prices[code]
            row = Observation(
                d, code, change(p, d, past), change(p, end, entry), change(p, d, days[i - 10])
            )
            if valid(row):
                panel.append(row)
        if len(panel) >= 8 and all(np.ptp(col) > 0 for col in np.array([r[2:5] for r in panel]).T):
            out["H-043"].extend(panel)
    out["H-044"] = events(data, days, market, rf)
    return out


def score(key, rows, bootstrap=True):
    if key != "H-043":
        return metrics(rows, 5 if key == "H-044" else 20, bootstrap=bootstrap, seed=SEED)
    result = cross(rows, False)
    if bootstrap:
        blocks = []
        for _, group in groupby(rows, key=lambda x: x.day):
            daily = cross(list(group), False)
            blocks.append((daily["rank_ic"], 1, daily["spread"] or 0, daily["spread_dates"], 0, 1))
        result["rank_ic_ci"], result["spread_ci"] = intervals(np.asarray(blocks), 20, seed=SEED)
    return result


def distribution(rows, block, field="target"):
    # Cluster by date; sums and counts preserve event weights for multi-event days.
    by_day = defaultdict(list)
    for row in rows:
        by_day[row.day].append(getattr(row, field))
    daily = np.array([(sum(v), len(v), 0, 1, 0, 1) for v in by_day.values()])
    values = np.array([getattr(row, field) for row in rows])
    return dict(
        dates=len(by_day),
        observations=len(rows),
        mean=float(values.mean()) if rows else None,
        median=float(np.median(values)) if rows else None,
        positive_share=float((values > 0).mean()) if rows else None,
        mean_ci=intervals(daily, block, seed=SEED)[0],
    )


def summarize(key, rows):
    result = score(key, rows)
    annual = {
        str(y): score(key, [r for r in rows if r.day.startswith(str(y))], False)
        for y in range(2022, 2026)
    }
    limits = ["gross_only", "no_trading_permission"]
    if key == "H-041":
        result["regime_positive"] = dict(
            positive=distribution([r for r in rows if r.signal > 0], 20),
            nonpositive=distribution([r for r in rows if r.signal <= 0], 20),
        )
    if key == "H-044":
        limits.insert(0, "partial_adjustment")
        result["event_level"] = dict(
            events=len(rows),
            dates=result["dates"],
            mcftr=distribution(rows, 5),
            rusfar=distribution(rows, 5, "rf_excess"),
        )
    result.update(
        evaluated=True,
        horizon=20,
        annual=annual,
        limitations=limits,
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
    if not re.fullmatch(r"ca-[0-9]{8}-[A-Za-z0-9][A-Za-z0-9_-]*", run):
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
