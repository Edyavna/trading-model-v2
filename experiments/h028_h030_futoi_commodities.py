"""Preregistered pooled diagnostics. Importing never reads data or starts a run."""

import argparse
import json
import re
import sys
from collections import defaultdict
from contextlib import redirect_stdout
from datetime import date
from math import isfinite
from pathlib import Path
from typing import NamedTuple

import numpy as np
import polars as pl
from scipy.stats import rankdata

from experiments.h027_regime_lqdt import risk_free
from experiments.stage1_catalog import observed_returns
from scripts.verify_data_manifest import verify
from trading_model.experiment import manifest_hash

EXPECTED_SHA = "5c247577036a3bcc666618a1f3727071e058d1cd617e14e32564c59de45a93d1"
START, END = "2022-06-01", "2025-12-30"
STOCKS = {"SR": "SBER", "GZ": "GAZP", "LK": "LKOH"}
SECTORS = {"MOEXOG": "brent_rub_index_proxy", "MOEXMM": "gold_rub_index_proxy"}
TABLES = (
    "indices_daily",
    "risk_free_daily",
    "futoi_daily",
    "stocks_daily_adjusted",
    "commodities_rub_daily",
)


class Observation(NamedTuple):
    day: str
    pair: str
    signal: float
    target: float
    control: float
    certified: bool = False


def snapshot(rows, next_day):
    if not rows:
        return None
    latest = max(x["tradedate"] for x in rows)
    last = [x for x in rows if x["tradedate"] == latest]
    groups = {x["clgroup"]: x for x in last}
    if len(last) != 2 or set(groups) != {"YUR", "FIZ"}:
        return None
    a, b = groups["YUR"], groups["FIZ"]
    if not a["tradetime"] or a["tradetime"] != b["tradetime"]:
        return None
    if not all(v is not None and isfinite(v) for v in (a["pos"], a["pos_long"], b["pos_long"])):
        return None
    oi = a["pos_long"] + b["pos_long"]
    cutoff = next_day + " 00:00:00"
    if oi <= 0 or latest + " " + a["tradetime"] >= cutoff:
        return None
    return a["pos"] / oi, all(bool(x["systime"]) and x["systime"] < cutoff for x in last)


def zscore(window):
    if len(window) != 20 or any(x is None for x in window):
        return None
    p = np.asarray([x[0] for x in window])
    if not np.ptp(p):
        return None
    return float((p[-1] - p.mean()) / p.std(ddof=1)), all(x[1] for x in window)


def series(frame, code=None, column="close"):
    if code is not None:
        frame = frame.filter(pl.col("secid") == code)
    rows = frame.select("tradedate", column).filter(
        pl.col("tradedate").is_between(pl.lit("2022-03-28"), pl.lit(END))
    )
    values = dict(rows.iter_rows())
    if len(values) != rows.height:
        raise ValueError("Duplicate daily observations")
    return values


def build(data):
    prices = {
        code: series(data[table], code)
        for table, codes in [
            ("indices_daily", ("MCFTR", "IMOEX", *SECTORS)),
            ("stocks_daily_adjusted", STOCKS.values()),
        ]
        for code in codes
    }
    days = sorted(prices["IMOEX"])
    if len(days) < 32:
        raise ValueError("Insufficient calendar")
    dates = list(map(date.fromisoformat, days))
    rates = {
        date.fromisoformat(d): v / 100
        for d, v in series(data["risk_free_daily"], "RUSFAR").items()
        if v is not None and isfinite(v)
    }

    def align(mapping):
        x = np.array([mapping.get(d) for d in days], dtype=float)
        return np.where(np.isfinite(x) & (x > 0), x, np.nan)

    close = {code: align(values) for code, values in prices.items()}
    momentum = {code: observed_returns(values, 20) for code, values in close.items()}
    commodity = {
        k: observed_returns(align(series(data["commodities_rub_daily"], column=v)), 20)
        for k, v in SECTORS.items()
    }
    grouped = defaultdict(list)
    for row in data["futoi_daily"].iter_rows(named=True):
        if START <= row["trade_session_date"] <= END:
            grouped[row["ticker"], row["trade_session_date"]].append(row)
    history = {
        t: [snapshot(grouped[t, d], n) for d, n in zip(days[:-1], days[1:], strict=True)]
        for t in ("MX", *STOCKS)
    }
    out = {"H-028": [], "H-029": [], "H-030": []}

    def add(key, obs):
        if all(map(isfinite, (obs.signal, obs.target, obs.control))):
            out[key].append(obs)

    for i in range(20, len(days) - 11):
        day = days[i]
        if day < START:
            continue

        def future(code, h, i=i):
            return close[code][i + 1 + h] / close[code][i + 1] - 1

        z = {t: zscore(values[i - 19 : i + 1]) for t, values in history.items()}
        strict = days[i - 19] >= "2025-01-01"
        if z["MX"] is not None:
            signal, ok = z["MX"]
            target = future("MCFTR", 10) - risk_free(dates[i + 1 : i + 12], rates)
            add(
                "H-028", Observation(day, "MX", signal, target, momentum["MCFTR"][i], strict and ok)
            )
        if all(z[t] is not None for t in STOCKS):
            panel = np.array(
                [
                    [z[t][0], future(code, 10) - future("IMOEX", 10), momentum[code][i]]
                    for t, code in STOCKS.items()
                ]
            )
            if np.isfinite(panel).all():
                certified = strict and all(z[t][1] for t in STOCKS)
                for code, values in zip(STOCKS.values(), panel - panel.mean(axis=0), strict=True):
                    add("H-029", Observation(day, code, *values, certified))
        if i + 21 < len(days):
            for code, signal in commodity.items():
                add(
                    "H-030",
                    Observation(
                        day,
                        code,
                        signal[i],
                        future(code, 20) - future("IMOEX", 20),
                        momentum[code][i] - momentum["IMOEX"][i],
                    ),
                )
    return out


def decision(ic, lower, control, annual):
    if (
        all(x is not None and isfinite(x) for x in (ic, lower, control))
        and ic >= 0.05
        and lower > 0
        and ic > control
        and sum(v is not None and v > 0 for v in annual) >= 3
    ):
        return "diagnostic_pass"
    return "diagnostic_fail"


def standard_rank(x):
    ranks = rankdata(x)
    return (ranks - ranks.mean()) / ranks.std() if np.ptp(ranks) > 0 else np.full(len(x), np.nan)


def finite(x):
    return float(x) if np.isfinite(x) else None


def interval(values):
    valid = values[np.isfinite(values)]
    return np.quantile(valid, [0.025, 0.975]).tolist() if len(valid) else [None, None]


def intervals(daily, h, *, seed=28):
    """Circular blocks, shared indices for IC and spread. Resample whole dates."""
    n = len(daily)
    if n < h:
        return [None, None], [None, None]
    rng = np.random.default_rng(seed)
    samples = []
    for _ in range(100):
        starts = rng.integers(n, size=(100, (n + h - 1) // h))
        ix = (starts[:, :, None] + np.arange(h)).reshape(100, -1)[:, :n] % n
        sums = daily[ix].sum(axis=1)
        with np.errstate(divide="ignore", invalid="ignore"):
            samples.append(
                np.column_stack(
                    (sums[:, 0] / sums[:, 1], sums[:, 2] / sums[:, 3] - sums[:, 4] / sums[:, 5])
                )
            )
    ic, spread = np.concatenate(samples).T
    return interval(ic), interval(spread)


def metrics(rows, h, *, bootstrap=False, seed=28):
    dates, first = np.unique([x.day for x in rows], return_index=True)
    stats = dict(
        dates=len(dates),
        observations=len(rows),
        rank_ic=None,
        control_rank_ic=None,
        delta_ic=None,
        spread=None,
    )
    if bootstrap:
        stats.update(rank_ic_ci=[None, None], spread_ci=[None, None])
    if not rows:
        return stats
    if not np.all(np.diff(first) > 0) or any(
        x.day > y.day for x, y in zip(rows[:-1], rows[1:], strict=True)
    ):
        raise ValueError("Expected chronological observations")
    s, y, c = np.array([(x.signal, x.target, x.control) for x in rows]).T
    yr = standard_rank(y)
    contribution = standard_rank(s) * yr
    ic = contribution.mean()
    control = (standard_rank(c) * yr).mean()
    if rows[0].pair in STOCKS.values():
        sizes = np.diff(np.r_[first, len(s)])
        if not np.all(sizes == 3):
            raise ValueError("Incomplete panel")
        lows = np.repeat(np.minimum.reduceat(s, first), sizes)
        highs = np.repeat(np.maximum.reduceat(s, first), sizes)
        top = (s == highs) & (highs > lows)
        bottom = (s == lows) & (highs > lows)

        def weights(mask):
            counts = np.repeat(np.add.reduceat(mask.astype(int), first), sizes)
            return mask / np.maximum(counts, 1)

        top, bottom = weights(top), weights(bottom)
    else:
        lo, hi = np.quantile(s, [0.2, 0.8])
        top, bottom = (s >= hi) & (hi > lo), (s <= lo) & (hi > lo)
    values = np.column_stack((contribution, np.ones(len(s)), top * y, top, bottom * y, bottom))
    daily = np.add.reduceat(values, first, axis=0)
    stats.update(rank_ic=finite(ic), control_rank_ic=finite(control), delta_ic=finite(ic - control))
    if top.sum() and bottom.sum():
        stats["spread"] = float(np.average(y, weights=top) - np.average(y, weights=bottom))
    if bootstrap:
        stats["rank_ic_ci"], stats["spread_ci"] = intervals(daily, h, seed=seed)
    return stats


def summarize(key, rows):
    h = 20 if key == "H-030" else 10
    result = metrics(rows, h, bootstrap=True)
    annual = {
        str(year): metrics([x for x in rows if x.day.startswith(str(year))], h)
        for year in range(2022, 2026)
    }
    result.update(
        evaluated=True,
        horizon=h,
        annual=annual,
        status=decision(
            result["rank_ic"],
            result["rank_ic_ci"][0],
            result["control_rank_ic"],
            [a["rank_ic"] for a in annual.values()],
        ),
    )
    if key == "H-030":
        result["pairs"] = {
            t: metrics([x for x in rows if x.pair == t], h, bootstrap=True) for t in SECTORS
        }
    else:
        result["limitations"] = ["uncertified_publication_timing"]
        result["certified_2025"] = metrics([x for x in rows if x.certified], h, bootstrap=True)
        if key == "H-029":
            result["limitations"].append("partial_adjustment")
    return result


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("run_id")
    run = parser.parse_args(argv).run_id
    if not re.fullmatch(r"fc-[0-9]{8}-[A-Za-z0-9][A-Za-z0-9_-]*", run):
        raise ValueError("Invalid run ID")
    date.fromisoformat(run[3:11])
    root = Path.cwd()
    folder = root / "artifacts" / "runs" / run
    source = root / "data" / "processed"
    with redirect_stdout(sys.stderr):
        verify(root)
        sha = manifest_hash(source / "stocks_daily_adjusted.parquet")
        if sha != EXPECTED_SHA:
            raise ValueError("Unexpected adjusted price SHA-256")
        folder.mkdir(parents=True, exist_ok=False)
        panel = build({name: pl.read_parquet(source / (name + ".parquet")) for name in TABLES})
        report = dict(
            run_id=run,
            adjusted_sha256=sha,
            results={key: summarize(key, rows) for key, rows in panel.items()},
        )
        payload = json.dumps(report, allow_nan=False)
        (folder / "report.json").write_text(payload, encoding="utf8")
    print(payload)


if __name__ == "__main__":
    main()
