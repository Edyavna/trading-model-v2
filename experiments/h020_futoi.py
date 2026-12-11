"""Run the preregistered H-020 one-session diagnostic."""
import json
import re
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from statistics import mean, stdev

import numpy as np
import polars as pl

ROOT = Path(__file__).resolve().parents[1]
FAMILIES = {"MX": "MIX", "Si": "Si", "BR": "BR", "SR": "SBRF", "GZ": "GAZR", "LK": "LKOH"}


def observations(ticker, positions, futures):
    daily = defaultdict(list)
    for row in futures.filter(pl.col("volume") > 0).to_dicts():
        daily[row["tradedate"]].append(row)
    days = sorted(daily)
    snapshots = defaultdict(list)
    for row in positions.to_dicts():
        snapshots[row["trade_session_date"]].append(row)
    history = {}
    for day, rows in snapshots.items():
        newest = max(row["tradedate"] for row in rows)
        pair = {row["clgroup"]: row for row in rows if row["tradedate"] == newest}
        if set(pair) != {"FIZ", "YUR"} or pair["FIZ"]["tradetime"] != pair["YUR"]["tradetime"]:
            continue
        available = max(max(row["systime"], newest + " " + row["tradetime"]) for row in pair.values())
        history[day] = (available, pair["YUR"]["pos"], pair["FIZ"]["pos"],
                        sum(row["pos_long"] for row in pair.values()))
    for i in range(20, len(days) - 1):
        entry, exit_day = days[i:i + 2]
        if not entry.startswith("2025"):
            continue
        window = days[i - 20:i]
        if any(d not in history or history[d][0] >= n + " 00:00:00"
               for d, n in zip(window, days[i - 19:i + 1], strict=True)):
            continue
        net = [history[d][1] for d in window]
        _, last, retail, oi = history[window[-1]]
        if oi <= 0 or stdev(net) == 0:
            continue
        delta = (last - net[-4]) / oi
        z = (last - mean(net)) / stdev(net)
        score = delta if abs(z) >= 1 and delta * z > 0 and retail * delta < 0 else 0
        series = [r for r in daily[window[-1]] if re.fullmatch(ticker + r"[FGHJKMNQUVXZ]\d", r["secid"])]
        if not series:
            continue
        code = min(series, key=lambda r: (-r["volume"], r["secid"]))["secid"]
        prices = [next((r["close"] for r in daily[d] if r["secid"] == code), None)
                  for d in (entry, exit_day)]
        if all(v is not None and np.isfinite(v) and v > 0 for v in prices):
            yield entry, exit_day, score, delta, prices[1] / prices[0] - 1


def main():
    directory = ROOT / "data/processed"
    positions = pl.read_parquet(directory / "futoi_daily.parquet")
    futures = pl.read_parquet(directory / "forts_daily.parquet")
    dates = defaultdict(list)
    for ticker, asset in FAMILIES.items():
        for entry, end, *values in observations(ticker, positions.filter(pl.col("ticker") == ticker),
                                                futures.filter(pl.col("assetcode") == asset)):
            dates[entry, end].append(values)
    correlations, controls, signed = [], [], []
    complete = sorted(key for key, rows in dates.items() if len(rows) == len(FAMILIES))
    used = []
    for key in complete:
        score, control, returns = zip(*dates[key], strict=True)
        ranks = [pl.Series(x, dtype=pl.Float64).rank().to_numpy() for x in (score, control, returns)]
        if any(np.ptp(x) == 0 for x in ranks):
            continue
        used.append(key[0])
        correlations.append(float(np.corrcoef(ranks[0], ranks[2])[0, 1]))
        controls.append(float(np.corrcoef(ranks[1], ranks[2])[0, 1]))
        signed.extend(float(np.sign(s) * r) for s, r in zip(score, returns, strict=True) if s)
    stats = dict(status="diagnostic_one_year", evaluated=True, complete=len(complete),
                 dates=len(used), first=used[0], last=used[-1], rank_ic=mean(correlations),
                 control_ic=mean(controls), icir=mean(correlations)/stdev(correlations),
                 active=len(signed), signed_mean=mean(signed))
    run = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    target = ROOT / "artifacts/runs" / run / "report.json"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps({"run_id": run, "results": {"H-020": stats}}, indent=2), encoding="utf-8")
    print(stats)


if __name__ == "__main__":
    main()

