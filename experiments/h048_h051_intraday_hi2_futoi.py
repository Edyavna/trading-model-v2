"""Stage 1 only. Explicit run ID required for a separately authorized evaluation."""

import argparse
import hashlib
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
    START,
    Observation,
    decision,
    finite,
    intervals,
    metrics,
    observed_returns,
    risk_free,
    series,
    snapshot,
    zscore,
)
from experiments.h033_h036_macro_algopack import (
    TRADE,
    change,
    cross,
    factor,
    index_rows,
    positive,
)
from scripts.verify_data_manifest import verify

Evening = namedtuple("Evening", (*Observation._fields, "overnight"))
HI = "algopack_hi2_daily"
FO = "futoi_extended_daily"
TABLES = (
    "indices_daily",
    "universe_pit",
    "stocks_daily_adjusted",
    "risk_free_daily",
    "gldrub_daily",
    "cnyrub_daily",
    HI,
    FO,
)
SEED = 48
FIRST = "2022-03-28"


def members(frame, days):
    by_date = defaultdict(dict)
    for effective, rank, s in frame.select("effective_date", "liquidity_rank", "secid").iter_rows():
        ranks = by_date[str(effective)]
        if rank is not None and 1 <= rank <= 40:
            if rank in ranks or s in ranks.values():
                raise ValueError("Duplicate PIT key")
            ranks[rank] = s
    keys = sorted(by_date)
    return {
        d: sorted(by_date[keys[j - 1]].values()) if (j := bisect_right(keys, d)) else []
        for d in days
    }


def sessions(frame, *, start=START):
    local = pl.col("ts_utc").dt.convert_time_zone("Europe/Moscow")
    minute = local.dt.hour().cast(pl.Int16) * 60 + local.dt.minute()
    main = minute.is_between(600, 1120)
    eve = minute.is_between(1140, 1430)
    day = local.dt.date()
    data = (
        frame.filter(
            day.is_between(date.fromisoformat(start), date.fromisoformat(END)),
            day.dt.weekday() <= 5,
            ~pl.col("is_synthesized"),
            pl.col("volume_shares") > 0,
            pl.col("open").is_finite(),
            pl.col("open") > 0,
            pl.col("close").is_finite(),
            pl.col("close") > 0,
            main | eve,
        )
        .group_by(day.cast(pl.String).alias("day"), "secid")
        .agg(
            pl.col("open").sort_by("ts_utc").filter(main.sort_by("ts_utc")).first().alias("a"),
            pl.col("close").sort_by("ts_utc").filter(main.sort_by("ts_utc")).last().alias("b"),
            pl.col("close").sort_by("ts_utc").filter(eve.sort_by("ts_utc")).last().alias("c"),
        )
        .filter(pl.col("a").is_not_null())
        .collect()
    )
    return {(d, s): (a, b, c) for d, s, a, b, c in data.iter_rows()}


def eligible(rows):
    if len(rows) < 10:
        return False
    values = np.array([r[2:5] for r in rows])
    return np.isfinite(values).all() and (np.ptp(values, axis=0) > 0).all()


def evening(days, pit, bars, splits):
    calendar = [d for d in days if START <= d <= END and date.fromisoformat(d).weekday() < 5]
    result = []
    for d, n in zip(calendar[:-1], calendar[1:], strict=True):
        panel = []
        for s in pit[d]:
            if (n, s) in splits or (d, s) not in bars or (n, s) not in bars:
                continue
            a, b, c = bars[d, s]
            x, y, _ = bars[n, s]
            if not all(map(positive, (a, b, c, x, y))):
                continue
            if max(b / x, x / b, x / y, y / x) > 1.25:
                continue
            panel.append(Evening(d, s, 1 - c / b, y / x - 1, 1 - b / a, False, x / b - 1))
        if eligible(panel):
            result.extend(panel)
    return result


def hi2(days, pit, frame, adjusted):
    pairs = defaultdict(dict)
    cols = ["tradedate", "secid", "metric", "value", "systime"]
    for d, s, k, v, ts in (
        frame.select(cols).filter(pl.col("metric").is_in(["hhi_buy", "hhi_sell"])).iter_rows()
    ):
        item = pairs[d, s]
        if k in item:
            raise ValueError("Duplicate HI2 key")
        item[k] = (v, bool(ts) and d + " 00:00:00" <= ts <= d + " 23:59:59")
    values = {}
    for key, item in pairs.items():
        if len(item) == 2 and all(v is not None and isfinite(v) for v, _ in item.values()):
            values[key] = (
                item["hhi_buy"][0] - item["hhi_sell"][0],
                all(ok for _, ok in item.values()),
            )
    prices = defaultdict(dict)
    for (d, s), row in index_rows(adjusted).items():
        prices[s][d] = row["close"]
    out = []
    for i in range(20, len(days) - 11):
        d = days[i]
        if d < START or days[i + 11] > END:
            continue
        panel = []
        for s in pit[d]:
            window = [values[t, s] for t in days[i - 19 : i + 1] if (t, s) in values]
            c = change(prices[s], d, days[i - 20])
            y = change(prices[s], days[i + 11], days[i + 1])
            if len(window) >= 15 and isfinite(c) and isfinite(y):
                panel.append(
                    Observation(
                        d,
                        s,
                        float(np.mean([x for x, _ in window])),
                        y,
                        c,
                        len(window) == 20 and all(ok for _, ok in window),
                    )
                )
        if eligible(panel):
            out.extend(panel)
    return out


def futures(days, frame, code, prices, rates):
    days = [d for d in days if FIRST <= d <= END]
    if len(days) < 32:
        return []
    dates = list(map(date.fromisoformat, days))
    grouped = defaultdict(list)
    for r in frame.filter(pl.col("ticker") == code).iter_rows(named=True):
        d = r["trade_session_date"]
        if d and FIRST <= d <= END and FIRST <= r["tradedate"] <= d:
            grouped[d].append(r)
    hist = [snapshot(grouped[d], n) for d, n in zip(days[:-1], days[1:], strict=True)]
    momentum = observed_returns(
        np.array([prices[d] if positive(prices.get(d)) else np.nan for d in days], dtype=float), 20
    )
    out = []
    for i in range(20, len(days) - 11):
        d = days[i]
        if d < START:
            continue
        z = zscore(hist[i - 19 : i + 1])
        if z is None:
            continue
        y = change(prices, days[i + 11], days[i + 1]) - risk_free(dates[i + 1 : i + 12], rates)
        if all(map(isfinite, (z[0], y, momentum[i]))):
            same = all(
                all(
                    (r.get("systime") or "")[:10] == r["tradedate"]
                    for r in grouped[t]
                    if r["tradedate"] == max(v["tradedate"] for v in grouped[t])
                )
                for t in days[i - 19 : i + 1]
            )
            out.append(Observation(d, code, z[0], y, float(momentum[i]), same and z[1]))
    return out


def panels(rows):
    return [g for _, r in groupby(rows, key=lambda a: a.day) if eligible(g := list(r))]


def panel_stats(rows, h, bootstrap=False):
    groups = panels(rows)
    stats = cross([x for g in groups for x in g], False)
    if bootstrap:
        daily = [cross(g, False) for g in groups]
        blocks = np.array(
            [(r["rank_ic"], 1, r["spread"] or 0, r["spread_dates"], 0, 1) for r in daily]
        )
        stats["rank_ic_ci"], stats["spread_ci"] = intervals(blocks, h, seed=SEED)
    return stats


def summary(key, rows):
    h = 5 if key == "H-048" else 10

    def calc(group, boot=False):
        if key in ("H-048", "H-049"):
            return panel_stats(group, h, boot)
        return metrics(group, h, bootstrap=boot, seed=SEED)

    result = calc(rows, True)
    annual = {
        str(y): calc([r for r in rows if r.day.startswith(str(y))]) for y in range(2022, 2026)
    }
    result.update(
        annual=annual,
        block=h,
        seed=SEED,
        horizon=1 if h == 5 else 10,
        status=decision(
            result["rank_ic"],
            result["rank_ic_ci"][0],
            result["control_rank_ic"],
            [r["rank_ic"] for r in annual.values()],
        ),
    )
    if h == 5:
        result["structure"] = {
            k: float(np.mean([getattr(r, v) for r in rows])) if rows else None
            for k, v in (("overnight", "overnight"), ("intraday", "target"))
        }
    else:
        result["same_day_systime"] = calc([r for r in rows if r.certified])
        result["limitations"] = ["uncertified_publication_timing"]
        if key == "H-049":
            result["limitations"].append("partial_adjustment")
    return result


def corr(pairs):
    values = np.asarray(
        [
            (x, y)
            for x, y in pairs
            if x is not None and y is not None and isfinite(x) and isfinite(y)
        ]
    )
    if len(values) < 2 or not (np.ptp(values, axis=0) > 0).all():
        return None
    return finite(np.corrcoef(values.T)[0, 1])


def comparison(data, days, rows):
    if TRADE not in data:
        return None
    from experiments.h033_h036_macro_algopack import baskets

    pit = dict(zip(days, baskets(data["universe_pit"], days), strict=True))
    trade = index_rows(data[TRADE])
    indices = {d: i for i, d in enumerate(days)}
    ic, signals = [], []
    for group in panels(rows):
        d = group[0].day
        i = indices[d]
        left, right = [], []
        for r in group:
            if r.pair not in pit[d].values():
                continue
            x = float(
                np.mean([factor(trade.get((day, r.pair)), True) for day in days[i - 19 : i + 1]])
            )
            if isfinite(x):
                left.append(r)
                right.append(r._replace(signal=x))
        if eligible(left) and eligible(right):
            ic.append((cross(left, False)["rank_ic"], cross(right, False)["rank_ic"]))
            signals.append(corr([(a.signal, b.signal) for a, b in zip(left, right, strict=True)]))
    return dict(
        dates=len(ic),
        daily_ic_corr=corr(ic),
        signal_corr=float(np.mean(signals)) if signals else None,
    )


def premium(days, prices, rates, h):
    dates = list(map(date.fromisoformat, days))
    years = defaultdict(list)
    for i in range(len(days) - h - 1):
        if days[i] < START:
            continue
        a, b = i + 1, i + 1 + h
        rusfar_return = risk_free(dates[a : b + 1], rates)
        x, y, z = [change(p, days[b], days[a]) - rusfar_return for p in prices]
        if isfinite(x):
            years[days[i][:4]].append((x, y, z))
    out = {}
    for year, vals in years.items():

        def pair(k, vals=vals):
            return [(v[0], v[k]) for v in vals if isfinite(v[k])]

        out[year] = dict(
            count=len(vals),
            mean=float(np.mean([v[0] for v in vals])),
            mcftr_corr=corr(pair(1)),
            gold_corr=corr(pair(2)),
            mcftr_n=len(pair(1)),
            gold_n=len(pair(2)),
        )
    return out


def evaluate(data, bars, splits):
    days = sorted(series(data["indices_daily"], "IMOEX"))
    pit = members(data["universe_pit"], days)
    h49 = hi2(days, pit, data[HI], data["stocks_daily_adjusted"])
    rates = {
        date.fromisoformat(d): v / 100
        for d, v in series(data["risk_free_daily"], "RUSFAR").items()
        if v is not None and isfinite(v)
    }
    gold = series(data["gldrub_daily"], "GLDRUB_TOM")
    cny = series(data["cnyrub_daily"], "CNYRUB_TOM")
    market = series(data["indices_daily"], "MCFTR")
    out = {
        "H-048": summary("H-048", evening(days, pit, bars, splits)),
        "H-049": summary("H-049", h49),
        "H-050": summary("H-050", futures(days, data[FO], "GD", gold, rates)),
        "H-051": summary("H-051", futures(days, data[FO], "CR", cny, rates)),
    }
    out["H-049"]["h035"] = comparison(data, days, h49)
    out["H-051"]["premia"] = {
        str(h): premium(days, (cny, market, gold), rates, h) for h in (10, 20)
    }
    transfer = futures(days, data[FO], "IMOEXF", market, rates)
    out["H-051"]["imoexf"] = metrics([r for r in transfer if r.day >= "2024-01-01"], 10)
    return out


PINS = (
    "7c00eb2ac6616300130577777b1cb39be7903753c50deb67e698eb53ff1bea7b",
    "9df7ff0df08c167bc6d0c626445143dfd9fe70ebc26d73c6592890b22334206e",
)
EXPECTED_DAYS = 958


def digest(path):
    return hashlib.sha256(
        path.read_bytes().replace(b"\r\n", b"\n") if path.suffix == ".json" else path.read_bytes()
    ).hexdigest()


def minute_bars(root, files, *, start=START):
    bars = {}
    for path in sorted(files):
        if re.fullmatch(r"data/processed/bars_1m/202[2-5]/[^/]+\.parquet", path):
            batch = sessions(pl.scan_parquet(root / path), start=start)
            if bars.keys() & batch.keys():
                raise ValueError("Duplicate session")
            bars.update(batch)
    if not bars:
        raise ValueError("No minute coverage")
    return bars


def load(root):
    manifest = root / "data/manifest.json"
    actions = root / "configs/equity_action_evidence.json"
    if (digest(manifest), digest(actions)) != PINS:
        raise ValueError("Unexpected manifest or corporate actions")
    verify(root)
    files = {f["path"] for f in json.loads(manifest.read_bytes())["files"]}
    data = {}
    for name in (*TABLES, TRADE):
        path = f"data/processed/{name}.parquet"
        if path not in files:
            if name == TRADE:
                continue
            raise ValueError("Missing daily source")
        data[name] = pl.read_parquet(root / path)
    if len(series(data["indices_daily"], "IMOEX")) != EXPECTED_DAYS:
        raise ValueError("Invalid calendar")
    bars = minute_bars(root, files)
    splits = {(r["date"], r["secid"]) for r in json.loads(actions.read_bytes())["splits"]}
    return evaluate(data, bars, splits)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id")
    run = parser.parse_args(argv).run_id
    if not re.fullmatch(r"ih-[0-9]{8}-[A-Za-z0-9][A-Za-z0-9_-]*", run):
        raise ValueError("Invalid run ID")
    date.fromisoformat(run[3:11])
    root = Path.cwd()
    folder = root / "artifacts" / "runs" / run
    if folder.resolve() != folder or folder.exists():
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
