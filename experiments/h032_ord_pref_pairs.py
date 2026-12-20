"""H-032. Common / preferred share spread diagnostics on Dev only."""

import argparse
import json
import re
import sys
from contextlib import redirect_stdout
from datetime import date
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
    series,
)
from scripts.verify_data_manifest import verify
from trading_model.experiment import manifest_hash

MAIN = ("SBER/SBERP", "TATN/TATNP", "MTLR/MTLRP")
DIAGNOSTIC = "SNGS/SNGSP"
H, SEED = 10, 32


def features(ordinary, preferred):
    a, b = (np.where(np.isfinite(v) & (v > 0), v, np.nan) for v in (ordinary, preferred))
    with np.errstate(over="ignore", under="ignore", divide="ignore", invalid="ignore"):
        x = np.log(a / b)
        x[~np.isfinite(x)] = np.nan
        signal, control, target = (np.full_like(x, np.nan) for _ in range(3))
        for i in range(19, len(x)):
            window = x[i - 19 : i + 1]
            if not np.isfinite(window).all():
                continue
            if np.ptp(window) > 0:
                sd = window.std(ddof=1)
                if sd > 0:
                    signal[i] = (window.mean() - x[i]) / sd
            if i >= 20 and np.isfinite(x[i - 20]):
                control[i] = x[i] - x[i - 20]
        target[:-11] = (a[11:] / a[1:-10] - 1) - (b[11:] / b[1:-10] - 1)
    return x, signal, control, target


def build(calendar, stocks):
    days = sorted(series(calendar, "IMOEX"))
    if len(days) < 32:
        raise ValueError("Insufficient calendar")
    rows = []
    for pair in (*MAIN, DIAGNOSTIC):
        legs = []
        for code in pair.split("/"):
            prices = series(stocks, code)
            legs.append(np.array([prices.get(day) for day in days], dtype=float))
        _, s, c, y = features(*legs)
        for i in np.flatnonzero(np.isfinite(s) & np.isfinite(c) & np.isfinite(y)):
            if START <= days[i] <= END:
                rows.append(Observation(days[i], pair, s[i], y[i], c[i]))
    return sorted(rows, key=lambda r: r.day)


def active(rows):
    # intervals uses the first two columns as a ratio of block sums.
    dates, ix = np.unique([r.day for r in rows], return_inverse=True)
    daily = np.zeros((len(dates), 6))
    for i, r in zip(ix, rows, strict=True):
        if abs(r.signal) >= 1:
            daily[i, 0] += np.sign(r.signal) * r.target
            daily[i, 1] += 1
    total, count = daily[:, :2].sum(axis=0)
    ci, _ = intervals(daily, H, seed=SEED)
    return dict(
        observations=int(count), spread=float(total / count) if count else None, spread_ci=ci
    )


def summarize(rows):
    pool = [r for r in rows if r.pair in MAIN]

    def stats(sample):
        return metrics(sample, H, bootstrap=True, seed=SEED)

    result = stats(pool)
    annual = {
        str(year): metrics([r for r in pool if r.day.startswith(str(year))], H)
        for year in range(2022, 2026)
    }
    result.update(
        evaluated=True,
        horizon=H,
        direction=1,
        annual=annual,
        active=active(pool),
        pairs={pair: stats([r for r in pool if r.pair == pair]) for pair in MAIN},
        sngs_diagnostic=stats([r for r in rows if r.pair == DIAGNOSTIC]),
        limitations=[
            "partial_adjustment",
            "gross_only",
            "short_availability_unknown",
            "no_trading_permission",
        ],
        status=decision(
            result["rank_ic"],
            result["rank_ic_ci"][0],
            result["control_rank_ic"],
            [v["rank_ic"] for v in annual.values()],
        ),
    )
    return result


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("run_id")
    run = parser.parse_args(argv).run_id
    if not re.fullmatch(r"h032-[0-9]{8}-[A-Za-z0-9][A-Za-z0-9_-]*", run):
        raise ValueError("Invalid run ID")
    date.fromisoformat(run[5:13])
    root = Path.cwd()
    folder = root / "artifacts" / "runs" / run
    source = root / "data" / "processed"
    with redirect_stdout(sys.stderr):
        verify(root)
        files = json.loads((root / "data" / "manifest.json").read_text(encoding="utf8"))["files"]
        stocks = source / "stocks_daily_adjusted.parquet"
        calendar = source / "indices_daily.parquet"
        if not {stocks, calendar} <= {root / f["path"] for f in files}:
            raise ValueError("Missing manifest input")
        sha = manifest_hash(stocks)
        if sha != EXPECTED_SHA:
            raise ValueError("Unexpected adjusted price SHA-256")
        folder.mkdir(parents=True, exist_ok=False)
        rows = build(pl.read_parquet(calendar), pl.read_parquet(stocks))
        report = dict(run_id=run, adjusted_sha256=sha, results={"H-032": summarize(rows)})
        payload = json.dumps(report, allow_nan=False)
        (folder / "report.json").write_text(payload, encoding="utf8")
    print(payload)


if __name__ == "__main__":
    main()
