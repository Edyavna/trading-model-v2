"""Run five fixed Stage 1 hypotheses on explicit development tables."""
import argparse
import hashlib
import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter

import numpy as np
import polars as pl

from trading_model.stage1 import (
    EVAL_END,
    EVAL_START,
    HORIZONS,
    agm_coverage,
    coefficients,
    forward_target,
    lag,
    residual,
    returns,
    summarize,
    trailing,
)

ROOT = Path(__file__).resolve().parents[1]
TABLES = ROOT / "data" / "processed"
WARMUP_START = "2022-03-28"
SPECS = {"H-001": 10, "H-002": 5, "H-004": 10, "H-005": None, "H-009": 5}


def write_json(path, payload):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    tmp.replace(path)


def load_panel(table, date_column="tradedate"):
    frame = pl.read_parquet(TABLES / f"{table}.parquet")
    dates = frame[date_column].cast(pl.String)
    if dates.null_count() or (dates < "2021-01-01").any() or (dates > EVAL_END).any():
        raise ValueError(f"{table} contains missing or out-of-range dates")
    if "asof" in frame.columns and frame.filter(
        pl.col("asof").is_null() | (pl.col("asof") >= pl.col(date_column))
    ).height:
        raise ValueError("Universe uses a date at or after its effective date")
    return frame


def matrix(frame, dates, tickers, value):
    wide = frame.select("tradedate", "secid", value).pivot(on="secid", index="tradedate", values=value)
    frame = pl.DataFrame({"tradedate": dates.tolist()}).join(wide, on="tradedate", how="left")
    return frame.select([pl.col(t).cast(pl.Float64) if t in frame.columns
                         else pl.lit(None, dtype=pl.Float64).alias(t) for t in tickers]).to_numpy()


def price_inputs(allow_partial=False, *, warmup_start=WARMUP_START):
    if not WARMUP_START <= warmup_start <= EVAL_START:
        raise ValueError(f"warmup_start must be between {WARMUP_START} and {EVAL_START}")
    universe = load_panel("universe_pit", "effective_date")
    stocks = load_panel("stocks_daily")
    indexes = load_panel("indices_daily")
    dates = np.array(indexes.filter(
        (pl.col("secid") == "IMOEX") & (pl.col("tradedate") >= warmup_start)
    )["tradedate"].sort().to_list())
    tickers = sorted(universe["secid"].unique().to_list())
    price_basis = "unadjusted"
    quality = TABLES / "corporate_actions_quality.json"
    if quality.is_file() and (allow_partial or json.loads(quality.read_text(encoding="utf-8")).get("complete")):
        checked = json.loads(quality.read_text(encoding="utf-8"))
        path = TABLES / "stocks_daily_adjusted.parquet"
        if not checked.get("source") or (
            hashlib.sha256(path.read_bytes()).hexdigest() != checked.get("sha256")
        ):
            raise ValueError("Adjusted prices are not backed by a verified coverage record")
        adjusted = load_panel("stocks_daily_adjusted")
        if adjusted.select("tradedate", "secid").sort(["tradedate", "secid"]).equals(
            stocks.select("tradedate", "secid").sort(["tradedate", "secid"])
        ):
            stocks = adjusted
            price_basis = "adjusted" if checked.get("complete") else "partial_adjustment"
        else:
            raise ValueError("Adjusted stock keys differ from the raw panel")
    close, opn, turnover = (matrix(stocks, dates, tickers, c) for c in ("close", "open", "value"))
    market, rgbi = matrix(indexes, dates, ["IMOEX", "RGBI"], "close").T[:, :, None]
    market_open = matrix(indexes, dates, ["IMOEX"], "open")
    membership = np.zeros_like(close, dtype=bool)
    ticker_idx = {ticker: i for i, ticker in enumerate(tickers)}
    snapshots = {}
    for row in universe.iter_rows(named=True):
        membership[dates.astype("U7") == row["effective_date"][:7], ticker_idx[row["secid"]]] = True
        snapshots[row["asof"]] = row["effective_date"][:7]
    membership[dates < EVAL_START] = False
    return dates, close, opn, turnover, market, market_open, rgbi, membership, tickers, snapshots, price_basis


def momentum(stocks, market, dates, tickers, snapshots, window=20):
    if not (TABLES / "sector_membership.parquet").is_file():
        return None
    sector = load_panel("sector_membership")
    sector = (sector.filter(pl.col("indexid") != "IMOEX")
              .sort(["weight", "indexid"], descending=[True, False], nulls_last=True)
              .unique(["tradedate", "secid"], keep="first"))
    use = sorted(sector["indexid"].unique().to_list())
    index = {x: i for i, x in enumerate(tickers)}
    indexes = matrix(load_panel("indices_daily"), dates, use, "close")
    score = np.full(stocks.shape, np.nan)
    for i, name in enumerate(use):
        x = residual(stocks, market, returns(indexes[:, i:i+1]))
        value = window * trailing(x, window) / trailing(x, window, np.std)
        membership = sector.filter(pl.col("indexid") == name)
        for key, subset in membership.group_by("tradedate"):
            month = snapshots.get(key[0])
            if month is None:
                continue
            rows = dates.astype("U7") == month
            cols = [index[t] for t in subset["secid"] if t in index]
            score[np.ix_(rows, cols)] = value[np.ix_(rows, cols)]
    return score


def evaluate(agm, allow_partial=False, *, warmup_start=WARMUP_START):
    outcome = {hyp: {"status": "blocked_missing_data"} for hyp in SPECS}
    outcome["H-005"] = {"status": "insufficient_event_coverage" if not agm["passes"]
                        else "blocked_event_estimator_unavailable", "coverage": agm}
    if not all((TABLES / f"{table}.parquet").is_file()
               for table in ("universe_pit", "stocks_daily", "indices_daily")):
        return outcome
    dates, close, opening, turnover, market, market_open, rgbi, members, names, snaps, price_basis = (
        price_inputs(allow_partial, warmup_start=warmup_start)
    )
    ret, mr, rg = returns(close), returns(market), returns(rgbi)
    beta = coefficients(ret, mr)
    sigma = trailing(ret, 60, np.std)
    mom = momentum(ret, mr, dates, names, snaps)
    reversal = -returns(close, 3)
    reversal = np.where((lag(returns(close, 60), 1) > 0) & (abs(ret) <= 0.12), reversal, np.nan)
    shock = turnover >= 2.5 * lag(trailing(turnover, 20, np.median), 1)
    ivol = -trailing(residual(ret, mr), 60, np.std)
    _, rate_beta = coefficients(ret, mr, rg)
    rb = lag(rate_beta, 1)
    impulse = returns(rgbi, 5)
    active = abs(impulse) >= lag(trailing(impulse, 60, np.std), 1)
    factors = {
        "H-001": (mom, returns(close, 20)),
        "H-002": (np.where(shock, reversal, np.nan), reversal),
        "H-004": (ivol, -sigma),
        "H-009": (np.where(active, rb * impulse, np.nan), rb),
    }
    targets = {h: forward_target(close, opening, market, market_open, beta, sigma, dates, h)
               for h in HORIZONS}
    for hyp, (signal, control) in factors.items():
        if signal is None:
            continue
        metrics = {str(n): summarize(signal, targets[n], dates, members, control) for n in HORIZONS}
        main = metrics[str(SPECS[hyp])]
        ic, icir = main["rank_ic"], main["icir"]
        cover = sum(value["quintile_days"] >= 20 for value in main["annual"].values())
        monotone = sum(value["monotone"] for value in main["annual"].values())
        passed = ic is not None and abs(ic) >= 0.025 and icir is not None and icir >= 0.30 and monotone >= 3
        status = ("insufficient_coverage" if cover < 3 else
                  f"diagnostic_{price_basis}" if price_basis != "adjusted" else "pass" if passed else "kill")
        outcome[hyp] = {"status": status, "primary_horizon": SPECS[hyp],
                        "price_basis": price_basis, "horizons": metrics}
    return outcome


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--coverage-only", action="store_true")
    parser.add_argument("--allow-partial-adjustment", action="store_true")
    parser.add_argument("--warmup-start", default=WARMUP_START)
    args = parser.parse_args()
    clock = perf_counter()
    evidence_path = ROOT / "configs" / "verified_dividend_disclosures.json"
    evidence = json.loads(evidence_path.read_text(encoding="utf-8-sig"))
    events = evidence["events"]
    coverage = agm_coverage(events)
    print(f"H-005 coverage: {coverage}", flush=True)
    if args.coverage_only:
        return
    with np.errstate(divide="ignore", invalid="ignore"):
        result = evaluate(coverage, args.allow_partial_adjustment, warmup_start=args.warmup_start)
    artifacts = ROOT / "artifacts"
    artifacts.mkdir(exist_ok=True)
    inputs = {table: hashlib.sha256(path.read_bytes()).hexdigest()
              for table in ("stocks_daily", "stocks_daily_adjusted", "indices_daily", "sector_membership",
                            "universe_pit", "dividends")
              if (path := TABLES / f"{table}.parquet").is_file()}
    for label, path in {
        "disclosures": evidence_path,
        "protocol": ROOT / "docs" / "research" / "stage1-first-five.md",
        "screener": Path(__file__),
        "metrics": ROOT / "src" / "trading_model" / "stage1.py",
        "corporate_actions_quality": TABLES / "corporate_actions_quality.json",
    }.items():
        if path.is_file():
            inputs[label] = hashlib.sha256(path.read_bytes()).hexdigest()
    run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    report = {
        "run_id": run_id, "warmup_start": args.warmup_start,
        "inputs": inputs, "results": result, "seconds": perf_counter() - clock,
    }
    report_path = artifacts / "runs" / run_id / "report.json"
    report_path.parent.mkdir(parents=True)
    write_json(report_path, report)
    subprocess.run([sys.executable, ROOT / "scripts" / "sync_registry.py"], check=True)
    print(json.dumps({hyp: item["status"] for hyp, item in result.items()}), flush=True)
    print(f"Run {run_id}: {report['seconds']:.2f} seconds", flush=True)


if __name__ == "__main__":
    main()
