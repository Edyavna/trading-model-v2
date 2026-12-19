"""Pure ADR-005 batch helpers. Importing does not calculate or write."""

import hashlib
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

import numpy as np
from scipy.stats import rankdata

from experiments.stage1_ic_screener import price_inputs, write_json
from trading_model.stage1 import (
    coefficients,
    forward_target,
    lag,
    rank_day,
    returns,
    stage1_gate,
    summarize,
    trailing,
)

HYPOTHESES = {"H-023": 10, "H-024": 5, "H-025": 20, "H-026": 20}
ROOT = Path(__file__).resolve().parents[1]


def _safe_div(a, b):
    return np.divide(a, b, out=np.full_like(a, np.nan, dtype=float), where=np.isfinite(b) & (b > 0))


EXPECTED_SHA = "5c247577036a3bcc666618a1f3727071e058d1cd617e14e32564c59de45a93d1"


def low_residual_vol(r, mr, beta):
    # Fit one slope per window and hold it fixed across its 60 returns.
    window = np.lib.stride_tricks.sliding_window_view
    out = np.full(r.shape, np.nan)
    out[59:] = -np.std(window(r, 60, axis=0) - beta[59:, :, None] * window(mr, 60, axis=0), axis=-1)
    return out


def reversal(close, market, beta):
    return -(returns(close, 5) - lag(beta, 1) * returns(market, 5))


def amihud(r, value):
    ratios = _safe_div(abs(r), value)
    valid = np.isfinite(ratios)
    count = trailing(valid, 20, np.sum)
    total = trailing(np.where(valid, ratios, 0.0), 20, np.sum)
    return _safe_div(total, np.where(count >= 15, count, np.nan))


def scaled_momentum(close, r):
    return _safe_div(returns(close, 60), trailing(r, 60, np.std))


def signals(close, market, value):
    if len(close) < 60:
        out = {k: np.full(close.shape, np.nan) for k in HYPOTHESES}
        if len(close) >= 20:
            out["H-025"] = amihud(returns(close), value)
        return out
    r, mr = returns(close), returns(market)
    beta = coefficients(r, mr)
    return {
        "H-023": low_residual_vol(r, mr, beta),
        "H-024": reversal(close, market, beta),
        "H-025": amihud(r, value),
        "H-026": scaled_momentum(close, r),
    }


def block_bootstrap_ci(values, block, samples=10000, seed=23):
    x = np.asarray(values, dtype=float)
    x = x[np.isfinite(x)]
    n = len(x)
    if not n:
        return [None, None]
    rng = np.random.default_rng(seed)
    starts = rng.integers(n, size=(samples, (n + block - 1) // block))
    sums = np.cumsum(np.r_[0.0, np.resize(x, n + block)])
    widths = np.minimum(block, n - np.arange(0, n, block))
    means = (sums[starts + widths] - sums[starts]).sum(axis=1) / n
    return np.quantile(means, [0.025, 0.975]).tolist()


def correlation(x, y):
    ok = np.isfinite(x) & np.isfinite(y)
    if ok.sum() < 2 or not np.ptp(x[ok]) or not np.ptp(y[ok]):
        return None
    return float(np.corrcoef(x[ok], y[ok])[0, 1])


def evaluate_batch(scores, targets, dates, masks, control, price_basis):
    results = {}
    series = {}
    for key, h in HYPOTHESES.items():
        score, target = scores[key], targets[h]
        metrics = summarize(score, target, dates, masks, control)
        gate = stage1_gate(metrics)
        for row in metrics["annual"].values():
            q = row["q1_q5"]
            row["rho"] = correlation(np.arange(5), rankdata(q)) if q else None
        daily = np.full(len(dates), np.nan)
        for i in range(len(dates)):
            day = rank_day(np.where(masks[i], score[i], np.nan), target[i], control[i])
            if day is not None:
                daily[i] = day[0]
        series[key] = daily
        ci = block_bootstrap_ci(daily, h)
        passed = gate["numeric_pass"] and ci[0] is not None and ci[0] > 0
        results[key] = dict(
            evaluated=True,
            status="adr005_numeric_pass" if passed else "failed_adr005",
            price_basis=price_basis,
            horizon=h,
            metrics=metrics,
            gates=gate,
            rank_ic_ci_95=ci,
        )
    matrix = {k: {j: correlation(x, y) for j, y in series.items()} for k, x in series.items()}
    return dict(results=results, correlation_matrix=matrix)


def write_report(folder, report):
    folder.mkdir(parents=True, exist_ok=False)
    write_json(folder / "report.json", report)


def run_batch(run_id):
    match = re.fullmatch(r"adr005-([0-9]{8})-[a-zA-Z0-9][a-zA-Z0-9_-]*", run_id)
    if not match:
        raise ValueError("invalid run_id")
    date.fromisoformat(match[1])
    folder = ROOT / "artifacts" / "runs" / run_id
    if folder.exists():
        raise FileExistsError(run_id)
    subprocess.run(
        [sys.executable, str(ROOT / "scripts/verify_data_manifest.py")], cwd=ROOT, check=True
    )
    path = ROOT / "data/processed/stocks_daily_adjusted.parquet"
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if digest != EXPECTED_SHA:
        raise ValueError("adjusted SHA mismatch")
    dates, c, o, v, m, mo, _, mask, _, _, basis = price_inputs(
        allow_partial=True, warmup_start="2022-03-28"
    )
    if basis not in ("partial_adjustment", "adjusted"):
        raise ValueError("missing adjusted prices")
    r = returns(c)
    beta = coefficients(r, returns(m))
    sigma = trailing(r, 60, np.std)
    targets = {
        h: forward_target(c, o, m, mo, beta, sigma, dates, h) for h in set(HYPOTHESES.values())
    }
    report = evaluate_batch(signals(c, m, v), targets, dates, mask, returns(c, 20), basis)
    report.update(run_id=run_id, inputs={"stocks_daily_adjusted": digest})
    write_report(folder, report)
    return report
