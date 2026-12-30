"""Preregistered gross diagnostics H-052 through H-055."""

import argparse
import json
import re
import sys
from collections import defaultdict, namedtuple
from contextlib import redirect_stdout
from datetime import date, timedelta
from math import isfinite, prod
from pathlib import Path

import numpy as np
import polars as pl
from scipy.stats import rankdata

from experiments.h028_h030_futoi_commodities import (
    END,
    Observation,
    decision,
    intervals,
    metrics,
    risk_free,
    series,
    snapshot,
    zscore,
)
from experiments.h033_h036_macro_algopack import change, positive
from experiments.h048_h051_intraday_hi2_futoi import FIRST, corr, digest, members, minute_bars
from scripts.verify_data_manifest import verify

PINS = (
    "d4be2b16ae52281738ffb171637e524b213e4438b66cb1cd0adb6d35b109c169",
    "9df7ff0df08c167bc6d0c626445143dfd9fe70ebc26d73c6592890b22334206e",
)
EXPECTED_DAYS = 958
SEED = 52
YEARS = ("2022", "2023", "2024", "2025")
BONDS = ("RGBITR", "RUCBTRNS")
TRACK = {"SBMX": "MCFTR", "GOLD": "GLDRUB_TOM", "SBGB": "RGBITR"}
PAIRS = {
    "GLDRUBF": ("GLDRUB_TOM", "2023-07-11"),
    "IMOEXF": ("SBMX", "2023-11-14"),
    "CNYRUBF": ("CNYRUB_TOM", "2022-12-05"),
}
TABLES = (
    "indices_daily",
    "macro_rates_zcyc_daily",
    "bonds_etfs_daily",
    "risk_free_daily",
    "gldrub_daily",
    "cnyrub_daily",
    "forts_daily",
    "forts_contracts",
    "forts_perpetual_daily",
    "universe_pit",
    "futoi_daily",
)


def mean(values):
    return float(np.mean(values)) if len(values) else None


def valid(*values):
    return all(x is not None and isfinite(x) for x in values)


def slope(frame):
    curve = frame.filter(pl.col("series") == "ZCYC")
    one, ten = [series(curve.filter(pl.col("tenor_years") == t), column="value") for t in (1, 10)]
    return {d: ten[d] - one[d] for d in one.keys() & ten.keys() if valid(one[d], ten[d])}


MIX_PATTERN = r"^MX([HMUZ])([0-9])$"


def standard_mix(frame):
    return frame.filter(pl.col("assetcode") == "MIX", pl.col("secid").str.contains(MIX_PATTERN))


def third_thursday(symbol):
    month, digit = re.fullmatch(MIX_PATTERN, symbol).groups()
    first = date(2020 + int(digit), {"H": 3, "M": 6, "U": 9, "Z": 12}[month], 1)
    return first + timedelta(days=14 + (3 - first.weekday()) % 7)


def spreads(days, frame, contracts, spot, rates):
    expiries = {}
    for symbol, first, expiry in (
        standard_mix(contracts).select("secid", "first_observed", "expiry_date").iter_rows()
    ):
        if symbol in expiries:
            raise ValueError("Duplicate MIX reference")
        expiries[symbol] = first, expiry if expiry is not None else third_thursday(symbol)
    best = {}
    for s, d, p in standard_mix(frame).select("secid", "tradedate", "close").iter_rows():
        first, expiry = expiries.get(s, (None, None))
        if expiry and first and str(first) <= d and positive(p):
            k = (expiry - date.fromisoformat(d)).days
            if k < 10 or not positive(spot.get(d)):
                continue
            mix_index = p / 100.0
            ratio = mix_index / spot[d]
            if not (0.5 <= ratio <= 2.0):
                raise ValueError("MIX scale mismatch")
            if d not in best or (k, s) < best[d][:2]:
                best[d] = (k, s, ratio)
    out = {}
    for d in days:
        rate = rates.get(date.fromisoformat(d))
        if d in best and valid(rate):
            k, _, ratio = best[d]
            out[d] = (ratio - 1.0) * (365.0 / k) - rate
    return out


def basis(days, spread):
    out = {}
    for i in range(4, len(days)):
        window = [spread.get(d) for d in days[i - 4 : i + 1]]
        if valid(*window):
            out[days[i]] = -mean(window)
    return out


def h031_corr(days, frame, signal):
    groups = defaultdict(list)
    for r in frame.filter(pl.col("ticker") == "MX").iter_rows(named=True):
        if r["trade_session_date"] and r["tradedate"] <= r["trade_session_date"]:
            groups[r["trade_session_date"]].append(r)
    hist = []
    pairs = []
    for i, d in enumerate(days):
        cutoff = (
            days[i + 1] if i + 1 < len(days) else str(date.fromisoformat(d) + timedelta(days=1))
        )
        hist.append(snapshot(groups[d], cutoff))
        z = zscore(hist[-20:])
        if z and d in signal:
            pairs.append((signal[d], z[0]))
    return dict(
        N=len(pairs), pearson=corr(pairs), spearman=corr(rankdata(pairs, axis=0)) if pairs else None
    )


def excess(days, prices, rates):
    dates = list(map(date.fromisoformat, days))
    out = {}
    for i, d in enumerate(days[:-21]):
        y = change(prices, days[i + 21], days[i + 1])
        if isfinite(y):
            out[d] = y - risk_free(dates[i + 1 : i + 22], rates)
    return out


def forward(days, prices, rates, signal):
    targets = excess(days, prices, rates)
    rows = []
    for i in range(20, len(days) - 21):
        d = days[i]
        control = change(prices, d, days[i - 20])
        if valid(signal.get(d), targets.get(d), control):
            rows.append(Observation(d, "time", signal[d], targets[d], control))
    return rows


def premia(days, prices, rates):
    benchmarks = ("MCFTR", "GLDRUB_TOM")
    x = {s: excess(days, prices[s], rates) for s in (*BONDS, *benchmarks)}
    out = {y: {} for y in YEARS}
    for y in YEARS:
        for s in BONDS:
            dates = [d for d in x[s] if d.startswith(y)]
            item = dict(N=len(dates), mean=mean([x[s][d] for d in dates]))
            for k in benchmarks:
                pairs = [(x[s][d], x[k][d]) for d in dates if d in x[k]]
                item[k] = dict(N=len(pairs), pearson=corr(pairs))
            out[y][s] = item
    return out


def tracking(days, prices):
    out = {y: {} for y in YEARS}
    for s, k in TRACK.items():
        by_year = defaultdict(list)
        for d, n in zip(days[:-1], days[1:], strict=True):
            pair = (change(prices[s], n, d), change(prices[k], n, d))
            if valid(*pair):
                by_year[d[:4]].append(pair)
        for y in YEARS:
            pairs = by_year[y]
            out[y][s] = dict(
                benchmark=k,
                N=len(pairs),
                mean=mean([a - b for a, b in pairs]),
                cumulative=prod(1 + a for a, _ in pairs) - prod(1 + b for _, b in pairs)
                if pairs
                else None,
                pearson=corr(pairs),
            )
    return out


Carry = namedtuple("Carry", (*Observation._fields, "spot_minus_fut", "funding_sum", "rusfar_cost"))


def carry(days, spot, fut, rates):
    dates = list(map(date.fromisoformat, days))
    settle = {d: r["settleprice"] for d, r in fut.items()}
    swap = {d: r["swaprate"] for d, r in fut.items()}
    rows = []
    for i in range(9, len(days) - 11):
        d = days[i]
        window = days[i - 9 : i + 12]
        if not all(positive(settle.get(u)) and valid(swap.get(u)) for u in window):
            continue
        if not all(positive(spot.get(u)) for u in window[9:]) or not positive(fut[d]["close"]):
            continue
        sig = mean([swap[u] / settle[u] for u in window[:10]])
        a, b = days[i + 1], days[i + 11]
        delta = change(spot, b, a) - change(settle, b, a)
        funding = sum(swap[days[k]] / settle[days[k - 1]] for k in range(i + 2, i + 12))
        cost = risk_free(dates[i + 1 : i + 12], rates)
        rows.append(
            Carry(
                d,
                "carry",
                sig,
                delta + funding - cost,
                fut[d]["close"] / spot[d] - 1,
                False,
                delta,
                funding,
                cost,
            )
        )
    return rows


def carry_stats(rows):
    pos = [r.target for r in rows if r.signal > 0]
    return dict(
        N=len(rows),
        N_pos=len(pos),
        mean_pos=mean(pos),
        mean=mean([r.target for r in rows]),
        **{k: mean([getattr(r, k) for r in rows]) for k in Carry._fields[-3:]},
    )


def summary(rows, h):
    result = metrics(rows, h, bootstrap=True, seed=SEED)
    years = YEARS[1:] if h == 10 else YEARS
    annual = {y: metrics([r for r in rows if r.day.startswith(y)], h) for y in years}
    return result | dict(
        annual=annual,
        horizon=h,
        block=h,
        seed=SEED,
        evaluated=True,
        status=decision(
            result["rank_ic"],
            result["rank_ic_ci"][0],
            result["control_rank_ic"],
            [r["rank_ic"] for r in annual.values()],
        ),
    )


def event_status(value, lower, control, annual):
    passed = (
        valid(value, lower, control)
        and value >= 0.0015
        and lower > 0
        and value > control
        and sum(valid(x) and x > 0 for x in annual) >= 3
    )
    return "diagnostic_pass" if passed else "diagnostic_fail"


Segments = namedtuple(
    "Segments", "evening_ret overnight_gap intraday_ret close_to_open_total eve_to_next_close"
)


def event_stats(rows):
    values = [v for _, v, _ in rows]
    blocks = np.array([(v, 1, 0, 1, 0, 1) for v in values])
    ci, _ = intervals(blocks, 5, seed=SEED)

    def stats(group):
        return dict(
            dates=len(group), obs=sum(r[2] for r in group), mean_excess=mean([r[1] for r in group])
        )

    return stats(rows) | dict(
        mean_excess_ci=ci, annual={y: stats([r for r in rows if r[0].startswith(y)]) for y in YEARS}
    )


def events(days, pit, bars, splits):
    calendar = [d for d in days if date.fromisoformat(d).weekday() < 5]
    audit = dict.fromkeys(YEARS, 0)
    segments = {"all": [], "events": []}
    event, control = [], []
    for d, n in zip(calendar[:-1], calendar[1:], strict=True):
        panel = []
        for s in pit[d]:
            if (n, s) in splits or (d, s) not in bars or (n, s) not in bars:
                continue
            a, b, c = bars[d, s]
            x, y, _ = bars[n, s]
            if not all(map(positive, (a, b, c, x, y))) or max(a / b, b / a, b / c, c / b) > 1.25:
                continue
            panel.append(
                (
                    Segments(c / b - 1, x / c - 1, y / x - 1, x / b - 1, y / c - 1),
                    b / a - 1,
                    max(b / x, x / b, x / y, y / x) > 1.25,
                )
            )
        if len(panel) < 10:
            continue
        base = mean([v.intraday_ret for v, _, _ in panel])
        primary, benchmark = [], []
        for v, main, jump in panel:
            audit[d[:4]] += int(jump)
            segments["all"].append(v)
            if v.evening_ret <= -0.015:
                primary.append(v.intraday_ret - base)
                segments["events"].append(v)
            if main <= -0.015:
                benchmark.append(v.intraday_ret - base)
        for group, out in ((primary, event), (benchmark, control)):
            if group:
                out.append((d, mean(group), len(group)))
    result = event_stats(event)
    comparison = event_stats(control)
    decomposition = {
        k: dict(
            N=len(group),
            **{field: mean([getattr(v, field) for v in group]) for field in Segments._fields},
        )
        for k, group in segments.items()
    }
    return result | dict(
        evaluated=True,
        horizon=1,
        block=5,
        seed=SEED,
        control=comparison,
        control_mean_excess=comparison["mean_excess"],
        session_decomposition=decomposition,
        future_filter_audit=dict(total=sum(audit.values()), annual=audit),
        status=event_status(
            result["mean_excess"],
            result["mean_excess_ci"][0],
            comparison["mean_excess"],
            [r["mean_excess"] for r in result["annual"].values()],
        ),
    )


def evaluate(data, bars, splits):
    prices = {
        s: series(data[table], s)
        for table, codes in (
            ("indices_daily", ("IMOEX", "MCFTR")),
            ("bonds_etfs_daily", (*BONDS, *TRACK)),
            ("gldrub_daily", ("GLDRUB_TOM",)),
            ("cnyrub_daily", ("CNYRUB_TOM",)),
        )
        for s in codes
    }
    days = sorted(prices["IMOEX"])
    if len(days) != EXPECTED_DAYS:
        raise ValueError("Unexpected calendar")
    rates = {
        date.fromisoformat(d): v / 100
        for d, v in series(data["risk_free_daily"], "RUSFAR").items()
        if valid(v)
    }
    curve = slope(data["macro_rates_zcyc_daily"])
    a = summary(forward(days, prices["RGBITR"], rates, curve), 20)
    a.update(
        bond_premia=premia(days, prices, rates),
        etf_tracking=tracking(days, prices),
        limitations=["uncertified_publication_timing"],
    )
    sig = basis(
        days, spreads(days, data["forts_daily"], data["forts_contracts"], prices["IMOEX"], rates)
    )
    b = summary(forward(days, prices["MCFTR"], rates, sig), 20)
    b.update(
        h031_corr=h031_corr(days, data["futoi_daily"], sig),
        limitations=[
            "third_thursday_expiry_fallback",
            "uncertified_expiry_publication",
        ],
    )
    histories = {}
    for s, (spot, start) in PAIRS.items():
        frame = data["forts_perpetual_daily"].filter(pl.col("secid") == s)
        fut = {r["tradedate"]: r for r in frame.iter_rows(named=True)}
        if len(fut) != frame.height:
            raise ValueError("Duplicate perpetual")
        histories[s] = carry([d for d in days if d >= start], prices[spot], fut, rates)
    c = summary(histories["GLDRUBF"], 10)
    c.update(
        carry_diagnostics={
            PAIRS[s][0] + "/" + s: carry_stats(rows) for s, rows in histories.items()
        },
        limitations=["gross_only", "no_trading_permission", "missing_historical_specification"],
    )
    return {
        "H-052": a,
        "H-053": b,
        "H-054": c,
        "H-055": events(days, members(data["universe_pit"], days), bars, splits),
    }


def load(root):
    manifest = root / "data/manifest.json"
    actions = root / "configs/equity_action_evidence.json"
    if (digest(manifest), digest(actions)) != PINS:
        raise ValueError("Unexpected input pin")
    verify(root)
    files = {f["path"] for f in json.loads(manifest.read_bytes())["files"]}
    data = {}
    for name in TABLES:
        path = f"data/processed/{name}.parquet"
        if path not in files:
            raise ValueError("Missing daily source")
        frame = pl.scan_parquet(root / path)
        field = {"universe_pit": "effective_date", "forts_contracts": "first_observed"}.get(
            name, "tradedate"
        )
        if name in ("forts_contracts", "forts_daily"):
            frame = standard_mix(frame)
        data[name] = frame.filter(pl.col(field).cast(pl.String) <= pl.lit(END)).collect()
    splits = {
        (r["date"], r["secid"])
        for r in json.loads(actions.read_bytes())["splits"]
        if r["date"] <= END
    }
    return evaluate(data, minute_bars(root, files, start=FIRST), splits)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id")
    run = parser.parse_args(argv).run_id
    if not re.fullmatch(r"rb-[0-9]{8}-[A-Za-z0-9][A-Za-z0-9_-]*", run):
        raise ValueError("Invalid run ID")
    date.fromisoformat(run[3:11])
    root = Path.cwd()
    folder = root / "artifacts/runs" / run
    evidence = root / "experiments/trial-evidence.json"
    if (
        folder.resolve() != folder
        or folder.exists()
        or (
            evidence.exists() and any(x["run_id"] == run for x in json.loads(evidence.read_bytes()))
        )
    ):
        raise ValueError("Unsafe or reused run")
    with redirect_stdout(sys.stderr):
        results = load(root)
    payload = json.dumps(
        dict(run_id=run, sha256=PINS, results=results, gross_only=True, no_trading_permission=True),
        allow_nan=False,
    )
    folder.mkdir(parents=True, exist_ok=False)
    (folder / "report.json").write_text(payload, encoding="utf-8")
    print(payload)


if __name__ == "__main__":
    main()
