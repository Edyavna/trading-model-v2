"""Fixed additional Stage 1 signals with point-in-time inputs."""
import argparse
import json
from datetime import UTC, datetime

import numpy as np
import polars as pl
from stage1_ic_screener import ROOT, TABLES, load_panel, matrix, momentum, price_inputs, write_json

from trading_model.experiment import manifest_hash
from trading_model.stage1 import (
    EVAL_START,
    HORIZONS,
    YEARS,
    coefficients,
    forward_target,
    lag,
    rank_day,
    residual,
    returns,
    summarize,
    trailing,
)


def downside_beta(stock, market):
    """OLS beta on down-market observations within each trailing window."""
    active = market < 0
    weight = trailing(active.astype(float), 60)
    with np.errstate(divide="ignore", invalid="ignore"):
        avg_x = trailing(np.where(active, market, 0.), 60) / weight
        avg_y = trailing(np.where(active, stock, 0.), 60) / weight
        xy = trailing(np.where(active, market * stock, 0.), 60) / weight
        x2 = trailing(np.where(active, market**2, 0.), 60) / weight
        variance = x2 - avg_x**2
        return np.where((weight * 60 >= 15) & (variance > 1e-14),
                        (xy - avg_x * avg_y) / variance, np.nan)


def skewness(values, axis):
    centered = values - values.mean(axis=axis, keepdims=True)
    scale = np.sqrt(np.mean(centered**2, axis=axis))
    return np.mean(centered**3, axis=axis) / np.where(scale > 0, scale**3, np.nan)


def gate(metrics):
    years = sum(row["monotone"] for row in metrics["annual"].values())
    covered = sum(row["quintile_days"] >= 20 for row in metrics["annual"].values())
    return dict(monotone_years=years, covered_years=covered,
                numeric_pass=bool(metrics["rank_ic"] is not None and metrics["rank_ic"] >= .025
                                  and metrics["icir"] is not None and metrics["icir"] >= .30
                                  and years >= 3))


def observed_returns(series, horizon):
    result = returns(series, horizon)
    windows = np.lib.stride_tricks.sliding_window_view(np.isfinite(series), horizon + 1, axis=0)
    result[horizon:] = np.where(windows.all(-1), result[horizon:], np.nan)
    return result


def asset_results(days, stocks, opening, turnover, market, market_open, membership,
                  tickers, snapshots, basis, oil, gold, *, commodity_only=False):
    ret, mr = returns(stocks), returns(market)
    beta = coefficients(ret, mr)
    sigma = trailing(ret, 60, np.std)
    resid = residual(ret, mr)
    weakness = -returns(stocks, 5)
    quiet = trailing(turnover, 5) < lag(trailing(turnover, 20, np.median), 5)
    _, oil_exposure = coefficients(ret, mr, returns(oil))
    _, gold_exposure = coefficients(ret, mr, returns(gold))
    items = {
        "H-011": (momentum(ret, mr, days, tickers, snapshots, window=60), returns(stocks, 60), 10, 1),
        "H-012": (np.where(quiet, weakness, np.nan), weakness, 5, -1),
        "H-013": (-downside_beta(ret, mr), -beta, 10, 1),
        "H-014": (-trailing(resid, 60, skewness), -trailing(resid, 60, np.std), 10, 1),
        "H-015": (lag(oil_exposure, 1) * observed_returns(oil, 5), lag(oil_exposure, 1), 5, 1),
        "H-017": (lag(gold_exposure, 1) * observed_returns(gold, 5), lag(gold_exposure, 1), 5, 1),
    }
    if commodity_only:
        items = {key: items[key] for key in ("H-015", "H-017")}
    targets = {h: forward_target(stocks, opening, market, market_open, beta, sigma, days, h)
               for h in HORIZONS}
    results = {}
    for key, (signal, control, horizon, direction) in items.items():
        by_horizon = {str(h): summarize(signal, direction * targets[h], days, membership, control)
                      for h in HORIZONS}
        metrics = by_horizon[str(horizon)]
        gates = gate(metrics)
        status = ("insufficient_coverage" if gates["covered_years"] < 3 else
                  "diagnostic_partial_adjustment" if basis != "adjusted" else
                  "pass" if gates["numeric_pass"] else "kill")
        row = dict(status=status, evaluated=metrics["days"] > 0, price_basis=basis,
                   primary_horizon=horizon, horizons=by_horizon, gates=gates)
        if key == "H-012":
            row["unfiltered_reference"] = summarize(weakness, -targets[horizon], days, membership)
        results[key] = row
    return results


def macro_pair(days, oil, rgbi):
    indexes = load_panel("indices_daily")
    tickers = ["MOEXOG", "MOEXFN"]
    closed = matrix(indexes, days, tickers, "close")
    opened = matrix(indexes, days, tickers, "open")
    horizon = 5
    past = returns((closed[:, 0] / closed[:, 1])[:, None], horizon)[:, 0]
    features = np.column_stack((np.ones(len(days)), observed_returns(oil, 5), returns(rgbi, 5), past))
    target = np.full(len(days), np.nan)
    target[:-horizon] = ((closed[horizon:, 0] / opened[1:len(days)-horizon+1, 0] - 1)
                         - (closed[horizon:, 1] / opened[1:len(days)-horizon+1, 1] - 1))
    forecast = np.full(len(days), np.nan)
    for i in range(60 + horizon, len(days)):
        stop = i - horizon
        x, y = features[stop-60:stop], target[stop-60:stop]
        if np.isfinite(x).all() and np.isfinite(y).all() and np.isfinite(features[i]).all():
            forecast[i] = features[i] @ np.linalg.lstsq(x, y, rcond=None)[0]
    forecast[days < EVAL_START] = np.nan
    eligible = np.isfinite(forecast) & np.isfinite(target) & np.isfinite(past)
    pooled = rank_day(forecast, target, past, min_names=20)
    monthly = [r[0] for month in np.unique(days.astype("U7"))
               if (r := rank_day(np.where(days.astype("U7") == month, forecast, np.nan),
                                 target, past, min_names=10)) is not None]
    annual = {}
    for year in YEARS:
        scores = np.where(days.astype("U4") == year, forecast, np.nan)
        row = rank_day(scores, target, past, min_names=20)
        quintiles = row[1] if row else None
        annual[year] = dict(days=row[3] if row else 0, quintile_days=row[3] if quintiles else 0,
                            rank_ic=row[0] if row else None, q1_q5=quintiles,
                            monotone=bool(quintiles and quintiles[-1] > quintiles[0]
                                          and all(np.diff(quintiles) >= 0)))
    sd = np.std(monthly, ddof=1) if len(monthly) > 1 else 0
    metrics = dict(days=int(eligible.sum()), rank_ic=pooled[0] if pooled else None,
                   control_rank_ic=pooled[2] if pooled else None, monthly_ic_count=len(monthly),
                   icir=float(np.mean(monthly) / sd) if sd > 0 else None, annual=annual)
    return dict(status="diagnostic_time_series", evaluated=pooled is not None,
                primary_horizon=horizon, metrics=metrics, gates=gate(metrics))


def momentum_controls(days, stock, opening, market, market_open, membership, basis):
    ret = returns(stock)
    beta = coefficients(ret, returns(market))
    sigma = trailing(ret, 60, np.std)
    target = forward_target(stock, opening, market, market_open, beta, sigma, days, 10)
    r20, r60 = returns(stock, 20), returns(stock, 60)
    results = {}
    for key, scores, control in (("H-018", r20, r60), ("H-019", r60, r20)):
        metrics = summarize(scores, target, days, membership, control)
        results[key] = dict(status="diagnostic_retrospective_control", evaluated=metrics["days"] > 0,
                            price_basis=basis, primary_horizon=10, metrics=metrics, gates=gate(metrics))
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--commodity-only", action="store_true")
    modes.add_argument("--momentum-controls", action="store_true")
    args = parser.parse_args()
    days, stock, opening, turnover, market, market_open, rgbi, membership, tickers, snapshots, basis = (
        price_inputs(True))
    commodity = pl.read_parquet(TABLES / "commodities_rub_daily.parquet")
    commodity = pl.DataFrame({"tradedate": days.tolist()}).join(commodity, on="tradedate", how="left")
    oil = commodity["brent_rub_index_proxy"].to_numpy()[:, None]
    gold = commodity["gold_rub_index_proxy"].to_numpy()[:, None]
    with np.errstate(divide="ignore", invalid="ignore"):
        if args.momentum_controls:
            results = momentum_controls(days, stock, opening, market, market_open, membership, basis)
        else:
            results = asset_results(days, stock, opening, turnover, market, market_open, membership,
                                    tickers, snapshots, basis, oil, gold, commodity_only=args.commodity_only)
            results["H-016"] = macro_pair(days, oil, rgbi)
    run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    path = ROOT / "artifacts" / "runs" / run_id / "report.json"
    path.parent.mkdir(parents=True)
    write_json(path, dict(run_id=run_id, data_manifest_sha256=manifest_hash(), results=results))
    print(path.as_posix())
    for key, row in sorted(results.items()):
        metrics = row.get("metrics") or row["horizons"][str(row["primary_horizon"])]
        print(json.dumps(dict(id=key, status=row["status"], days=metrics["days"],
                              rank_ic=metrics["rank_ic"], icir=metrics["icir"],
                              control=metrics["control_rank_ic"], **row["gates"])))


if __name__ == "__main__":
    main()
