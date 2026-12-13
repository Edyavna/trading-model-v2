"""Paired, preregistered H-021 comparison on 2025 point-in-time EQ SuperCandles."""

import argparse
import hashlib
import json
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
from scipy.stats import rankdata
from stage1_ic_screener import ROOT, TABLES, price_inputs, write_json

from trading_model.metrics import circular_bootstrap_mean_interval
from trading_model.stage1 import coefficients, forward_target, rank_day, returns, trailing

SOURCE = "data/processed/algopack/eq/2025-h021-daily.json"


def load_source(root):
    manifest = json.loads((root / "data/manifest.json").read_bytes())
    entries = [item for item in manifest["files"] if item["path"] == SOURCE]
    if len(entries) != 1:
        raise ValueError(f"Expected one manifest entry for {SOURCE}")
    path = root
    for part in Path(SOURCE).parts:
        path = path / part
        if path.is_symlink() or path.is_junction():
            raise ValueError(f"Linked H-021 input is forbidden: {path}")
    if not path.is_file():
        raise ValueError(f"Missing {SOURCE}; restore it with the manifest command")
    payload = path.read_bytes()
    if hashlib.sha256(payload).hexdigest() != entries[0]["sha256"]:
        raise ValueError(f"SHA-256 mismatch for {SOURCE}")
    return json.loads(payload), entries[0]["sha256"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--diagnostic", action="store_true", help="Print results without recording a run")
    args = parser.parse_args()
    rows, source_hash = load_source(ROOT)
    by_day = defaultdict(list)
    for row in rows:
        by_day[row["day"]].append(row)
    dates, close, opening, _, market, mo, _, membership, names, _, basis = price_inputs(True)
    with np.errstate(divide="ignore", invalid="ignore"):
        ret = returns(close)
        target = forward_target(
            close,
            opening,
            market,
            mo,
            coefficients(ret, returns(market)),
            trailing(ret, 60, np.std),
            dates,
            1,
        )
    index = {t: j for j, t in enumerate(names)}
    calendar = sorted(by_day)
    next_day = dict(zip(calendar[:-1], calendar[1:], strict=True))
    observations = []
    for i, d in enumerate(dates[:-1]):
        if next_day.get(d) != dates[i + 1]:
            continue
        selected = []
        for r in by_day[d]:
            j = index[r["ticker"]]
            if not membership[i, j] or r["tradestats"] != "ready" or r["obstats"] != "ready":
                continue
            buy, sell = r["tradestats_values"]
            (book,) = r["obstats_values"]
            if np.isfinite([buy, sell, book]).all() and buy + sell > 0:
                selected.append((j, (buy - sell) / (buy + sell), book))
        if len(selected) < 10:
            continue
        cols, flow, book = zip(*selected, strict=True)
        score = (rankdata(flow) + rankdata(book)) / 2
        y = target[i, list(cols)]
        a = rank_day(score, y)
        b = rank_day(np.asarray(flow), y)
        if a is None or b is None:
            continue
        observations.append(
            dict(day=str(d), names=a[3], combined=a[0], flow=b[0], q_combined=a[1], q_flow=b[1])
        )
    if len(observations) < 20:
        raise ValueError("Insufficient evaluable days")
    result = dict(
        status="diagnostic_one_year",
        evaluated=True,
        days=len(observations),
        name_days=sum(r["names"] for r in observations),
        price_basis=basis,
    )
    for label in ("flow", "combined"):
        ic = np.array([r[label] for r in observations])
        groups = [r["q_" + label] for r in observations if r["q_" + label] is not None]
        result[label] = dict(
            ic=ic.mean(),
            icir=ic.mean() / ic.std(ddof=1),
            quintile_days=len(groups),
            quintiles=np.mean(groups, axis=0).tolist() if groups else None,
        )
    delta = np.array([r["combined"] - r["flow"] for r in observations])
    result.update(
        delta=delta.mean(),
        interval=circular_bootstrap_mean_interval(delta, seed=21, repetitions=10_000, block=5),
    )
    if args.diagnostic:
        print(json.dumps(dict(input_sha256=source_hash, result=result)))
        return
    run = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    folder = ROOT / "artifacts/runs" / run
    folder.mkdir(parents=True)
    inputs = [
        Path(__file__),
        ROOT / "experiments/hypotheses/H-021.md",
        TABLES / "stocks_daily_adjusted.parquet",
        TABLES / "universe_pit.parquet",
        TABLES / "indices_daily.parquet",
    ]
    write_json(
        folder / "report.json",
        dict(
            run_id=run,
            inputs={SOURCE: source_hash, **{p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in inputs}},
            results={"H-021": result},
            daily=observations,
        ),
    )
    print(run, json.dumps(result))


if __name__ == "__main__":
    main()
