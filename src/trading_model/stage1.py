"""Stage 1 research metrics for a fixed, date-bounded daily panel."""
from collections import Counter

import numpy as np
from scipy.stats import rankdata

EVAL_START = "2022-06-01"
EVAL_END = "2025-12-31"
HORIZONS = (1, 3, 5, 10, 20)
YEARS = ("2022", "2023", "2024", "2025")


def lag(x, n):
    result = np.full(x.shape, np.nan)
    result[n:] = x[:-n]
    return result


def trailing(x, n, reducer=np.mean):
    window = np.lib.stride_tricks.sliding_window_view(x, n, axis=0)
    out = np.full(x.shape, np.nan)
    out[n - 1:] = reducer(window, axis=-1)
    return out


def returns(x, n=1):
    return x / lag(x, n) - 1


def covariance(x, y, n):
    return trailing(x * y, n) - trailing(x, n) * trailing(y, n)


def coefficients(y, market, other=None):
    """OLS with intercept; the matrix on each row uses up to that row."""
    vm = covariance(market, market, 60)
    cm = covariance(y, market, 60)
    if other is None:
        return cm / np.where(vm > 1e-14, vm, np.nan)
    vo = covariance(other, other, 60)
    co = covariance(y, other, 60)
    cross = covariance(market, other, 60)
    det = vm * vo - cross**2
    det = np.where(det > 1e-18, det, np.nan)
    return (cm * vo - co * cross) / det, (co * vm - cm * cross) / det


def residual(y, market, other=None):
    if other is None:
        beta = lag(coefficients(y, market), 1)
        return y - lag(trailing(y, 60), 1) - beta * (market - lag(trailing(market, 60), 1))
    first, second = coefficients(y, market, other)
    return (y - lag(trailing(y, 60), 1)
            - lag(first, 1) * (market - lag(trailing(market, 60), 1))
            - lag(second, 1) * (other - lag(trailing(other, 60), 1)))


def forward_target(close, opening, market_close, market_open, beta, sigma, dates, n):
    """Signal at close t; enter at t+1 open; exit at t+n close within Dev."""
    if n < 1:
        raise ValueError("horizon must be at least one session")
    out = np.full(close.shape, np.nan)
    if n >= len(dates):
        return out
    valid = (dates[:-n] >= EVAL_START) & (dates[n:] <= EVAL_END)
    market_return = market_close[n:] / market_open[1:len(dates) - n + 1] - 1
    stock_return = close[n:] / opening[1:len(dates) - n + 1] - 1
    uninterrupted = np.lib.stride_tricks.sliding_window_view(np.isfinite(close), n + 1, axis=0).all(-1)
    horizon_sigma = np.where(sigma[:-n] > 0, sigma[:-n] * np.sqrt(n), np.nan)
    y = (stock_return - beta[:-n] * market_return) / horizon_sigma
    out[:-n] = np.where(valid[:, None] & uninterrupted, np.clip(y, -3.0, 3.0), np.nan)
    return out


def rank_day(score, target, control=None, min_names=10):
    valid = np.isfinite(score) & np.isfinite(target)
    if control is not None:
        valid &= np.isfinite(control)
    if valid.sum() < min_names:
        return None
    x, y = score[valid], target[valid]
    ranks, y_ranks = rankdata(x), rankdata(y)
    if np.ptp(ranks) == 0 or np.ptp(y_ranks) == 0:
        return None
    ic = float(np.corrcoef(ranks, y_ranks)[0, 1])
    control_ic = None
    if control is not None:
        z = rankdata(control[valid])
        if np.ptp(z) > 0:
            control_ic = float(np.corrcoef(z, y_ranks)[0, 1])
    # Tied signals stay together. If a bucket is empty, the date has no quintiles.
    buckets = np.floor(5 * (ranks - 0.5) / len(x)).astype(int)
    q = [float(y[buckets == k].mean()) for k in range(5)] if len(set(buckets)) == 5 else None
    return ic, q, control_ic, int(valid.sum())


def summarize(scores, targets, dates, masks, control=None, min_days=20):
    visible = np.isfinite(scores) & np.isfinite(targets) & masks
    if control is not None:
        visible &= np.isfinite(control)
    top_sets = {}
    for i in np.flatnonzero(visible.sum(axis=1) >= 10):
        columns = np.flatnonzero(visible[i])
        ranks = rankdata(scores[i, columns])
        top_sets[i] = set(columns[ranks > 0.8 * len(columns) + 0.5])
    churn = [1 - len(group & top_sets[i - 1]) / len(top_sets[i - 1])
             for i, group in top_sets.items() if group and top_sets.get(i - 1)]
    days = [(day[:4], metric) for index, day in enumerate(dates)
            if (metric := rank_day(np.where(masks[index], scores[index], np.nan),
                                   targets[index], None if control is None else control[index])) is not None]
    ics = [m[0] for _, m in days]
    sd = np.std(ics, ddof=1) if len(ics) > 1 else 0
    annual = {}
    for year in YEARS:
        metrics = [m for yr, m in days if yr == year]
        quints = [m[1] for m in metrics if m[1] is not None]
        average = np.mean(quints, axis=0).tolist() if len(quints) >= min_days else None
        annual[year] = {
            "days": len(metrics), "quintile_days": len(quints),
            "rank_ic": float(np.mean([m[0] for m in metrics])) if metrics else None,
            "q1_q5": average,
            "q5_minus_q1": average[-1] - average[0] if average is not None else None,
            "monotone": average is not None and average[-1] > average[0]
            and all(b >= a for a, b in zip(average[:-1], average[1:], strict=True)),
        }
    controls = [m[2] for _, m in days if m[2] is not None]
    return {
        "days": len(days), "name_days": sum(m[3] for _, m in days),
        "eligible_dates": int((visible.sum(axis=1) > 0).sum()),
        "eligible_name_days": int(visible.sum()),
        "top_quintile_churn_pairs": len(churn),
        "top_quintile_churn_mean": float(np.mean(churn)) if churn else None,
        "rank_ic": float(np.mean(ics)) if ics else None,
        "icir": float(np.mean(ics) / sd) if sd > 0 else None,
        "control_rank_ic": float(np.mean(controls)) if controls else None,
        "annual": annual,
    }


def stage1_gate(metrics):
    """Apply ADR-005 to scores oriented in the preregistered direction."""
    covered = 0
    ordered = 0
    for row in metrics["annual"].values():
        if row["quintile_days"] < 20:
            continue
        covered += 1
        quintiles = row["q1_q5"]
        if quintiles is None or quintiles[-1] <= quintiles[0]:
            continue
        ranks = rankdata(quintiles)
        rho = np.corrcoef(np.arange(5), ranks)[0, 1]
        ordered += int(rho >= 0.70)

    ic, icir = metrics["rank_ic"], metrics["icir"]
    return {
        "policy": "ADR-005",
        "covered_years": covered,
        "ordered_spread_years": ordered,
        "numeric_pass": ic is not None and ic >= 0.025 and icir is not None and icir >= 0.15 and ordered >= 3,
    }


def agm_coverage(events):
    independent = {(e["entity_id"], e["record_date"]) for e in events
                   if e.get("meeting_kind", "annual") == "annual"
                   and EVAL_START <= e["record_date"] <= EVAL_END
                   and e.get("published_date") and e.get("agm_approved_date")
                   and e["agm_approved_date"] <= e["published_date"] < e["record_date"]}
    counts = Counter(day[:4] for _, day in independent)
    by_year = {year: counts[year] for year in YEARS}
    return {"independent_events": len(independent), "by_year": by_year,
            "passes": len(independent) >= 30 and min(by_year.values()) >= 5}
