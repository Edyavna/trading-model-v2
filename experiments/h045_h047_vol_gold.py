"""Preregistered gross volatility and ruble gold diagnostics."""

import argparse
import json
import re
import sys
from collections import namedtuple
from contextlib import redirect_stdout
from datetime import date
from math import isfinite, nan, sqrt
from pathlib import Path

import numpy as np
import polars as pl

from experiments.h028_h030_futoi_commodities import (
    END,
    START,
    Observation,
    decision,
    finite,
    intervals,
    metrics,
    risk_free,
    series,
    standard_rank,
)
from experiments.h033_h036_macro_algopack import change, positive
from experiments.h041_h044_cross_asset_sector_div import valid
from scripts.verify_data_manifest import verify

PINS = {
    "rvi_daily": "093c2d059844dd9479bc672e9499a5c4ee99cf8ee61d39b437c29eacf5595a02",
    "gldrub_daily": "8a764ce441d45d953ebed1f49320736f5995262d39a0db4912f1de993129556f",
    "indices_daily": "3b830dafff79a10a7d0f6108bf116cc7459d84622b606deb080f3cc04ff62c6b",
    "risk_free_daily": "e1ec128bf03075d7bd086a507cb965451d5e705dd51fc0f3220557bd53f02167",
}
KEYS = ("H-045", "H-046", "H-047")
SEED = 45
H = 20
Row = namedtuple("Row", (*Observation._fields, "calm", "market_excess"))


def realized(prices):
    if len(prices) != 21 or not all(map(positive, prices)):
        return nan
    return 100 * sqrt(252) * np.std(np.diff(np.log(prices)), ddof=1)


def build(data):
    index = series(data["indices_daily"], "IMOEX")
    market = series(data["indices_daily"], "MCFTR")
    rvi = series(data["rvi_daily"], "RVI")
    gold = series(data["gldrub_daily"], "GLDRUB_TOM")
    days = sorted(index)
    dates = list(map(date.fromisoformat, days))
    rates = {
        date.fromisoformat(d): v / 100
        for d, v in series(data["risk_free_daily"], "RUSFAR").items()
        if v is not None and isfinite(v)
    }
    out = {k: [] for k in KEYS}
    for i in range(60, len(days) - 21):
        day, entry, end = days[i], days[i + 1], days[i + 21]
        if day < START or end > END:
            continue
        rv = realized([index[d] for d in days[i - 20 : i + 1]])
        window = [rvi.get(d) for d in days[i - 59 : i + 1]]
        level = window[-1] if window[-1] is not None else nan
        calm = None
        if all(v is not None and isfinite(v) for v in window):
            calm = bool(level <= np.median(window))
        carry = risk_free(dates[i + 1 : i + 22], rates)
        excess = change(market, end, entry) - carry
        past = risk_free(dates[i - 60 : i + 1], rates)
        triples = (
            (-level, excess, -rv),
            (level - rv, excess, -change(market, day, days[i - 20])),
            (
                change(gold, day, days[i - 60]) - past,
                change(gold, end, entry) - carry,
                change(market, day, days[i - 60]) - past,
            ),
        )
        for key, values in zip(KEYS, triples, strict=True):
            row = Row(day, key, *values, False, calm, excess)
            if valid(row):
                out[key].append(row)
    return out


def distribution(rows):
    y = np.array([r.target for r in rows])
    daily = np.array([(v, 1, 0, 1, 0, 1) for v in y])
    return dict(
        dates=len(rows),
        mean=float(y.mean()) if rows else None,
        median=float(np.median(y)) if rows else None,
        positive_share=float((y > 0).mean()) if rows else None,
        mean_ci=intervals(daily, H, seed=SEED)[0],
    )


def correlations(rows):
    pairs = [(r.target, r.market_excess) for r in rows if isfinite(r.market_excess)]
    result = dict(n_dates=len(pairs), spearman=None, pearson=None)
    if len(pairs) >= 2:
        gold, market = np.array(pairs).T
        if np.ptp(gold) > 0 and np.ptp(market) > 0:
            result.update(
                spearman=finite((standard_rank(gold) * standard_rank(market)).mean()),
                pearson=finite(np.corrcoef(gold, market)[0, 1]),
            )
    return result


def summarize(key, rows):
    result = metrics(rows, H, bootstrap=True, seed=SEED)
    yearly = {str(y): [r for r in rows if r.day.startswith(str(y))] for y in range(2022, 2026)}
    annual = {year: metrics(group, H) for year, group in yearly.items()}
    if key == "H-045":
        result["regime_calm"] = dict(
            calm=distribution([r for r in rows if r.calm is True]),
            high=distribution([r for r in rows if r.calm is False]),
        )
    else:
        result["regime_positive_vrp" if key == "H-046" else "regime_positive"] = dict(
            positive=distribution([r for r in rows if r.signal > 0]),
            nonpositive=distribution([r for r in rows if r.signal <= 0]),
        )
    if key == "H-047":
        means = {
            year: float(np.mean([r.target for r in group])) if group else None
            for year, group in yearly.items()
        }
        result["unconditional_gold"] = dict(distribution(rows), annual_mean=means)
        result["corr_with_mcftr"] = correlations(rows)
    result.update(
        evaluated=True,
        horizon=H,
        annual=annual,
        limitations=["gross_only", "no_trading_permission", "uncertified_publication_timing"],
        status=decision(
            result["rank_ic"],
            result["rank_ic_ci"][0],
            result["control_rank_ic"],
            [a["rank_ic"] for a in annual.values()],
        ),
    )
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id")
    run = parser.parse_args(argv).run_id
    if not re.fullmatch(r"vg-[0-9]{8}-[A-Za-z0-9][A-Za-z0-9_-]*", run):
        raise ValueError("Invalid run ID")
    date.fromisoformat(run[3:11])
    root = Path.cwd()
    folder = root / "artifacts" / "runs" / run
    if folder.exists():
        raise FileExistsError(folder)
    with redirect_stdout(sys.stderr):
        verify(root)
    files = json.loads((root / "data/manifest.json").read_bytes())["files"]
    hashes = {f["path"]: f["sha256"] for f in files}
    paths = {name: f"data/processed/{name}.parquet" for name in PINS}
    if any(hashes.get(paths[name]) != sha for name, sha in PINS.items()):
        raise ValueError("Missing input or unexpected SHA-256")
    data = {name: pl.read_parquet(root / path) for name, path in paths.items()}
    if len(series(data["indices_daily"], "IMOEX")) != 958:
        raise ValueError("Unexpected IMOEX calendar")
    folder.mkdir(parents=True, exist_ok=False)
    results = {k: summarize(k, rows) for k, rows in build(data).items()}
    payload = json.dumps(dict(run_id=run, sha256=PINS, results=results), allow_nan=False)
    (folder / "report.json").write_text(payload, encoding="utf-8")
    print(payload)


if __name__ == "__main__":
    main()
