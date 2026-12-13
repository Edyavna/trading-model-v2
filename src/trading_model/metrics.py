"""Scale-consistent risk measures using daily excess returns."""
import math

import numpy as np
from scipy.integrate import quad
from scipy.stats import kurtosis, norm, skew

from .types import MOSCOW

TRADING_DAYS = 252


def sharpe(returns):
    values = np.asarray(returns, dtype=float)
    if len(values) < 2:
        return None
    std = float(values.std(ddof=1))
    return float(values.mean() / std) if std > 0 else None


def _moments(returns):
    sr = sharpe(returns)
    if sr is None or len(returns) < 4:
        return None
    s, k = skew(returns, bias=False), kurtosis(returns, fisher=False, bias=False)
    variance = 1 - s * sr + (k - 1) * sr**2 / 4
    return (sr, math.sqrt(variance)) if variance > 0 and math.isfinite(variance) else None


def psr(returns, benchmark_daily=0.):
    moments = _moments(returns)
    if moments is None:
        return None
    sr, scale = moments
    return float(norm.cdf((sr - benchmark_daily) * math.sqrt(len(returns) - 1) / scale))


def deflated_threshold(n_eff, trial_sharpe_std_daily):
    if (not math.isfinite(n_eff) or not math.isfinite(trial_sharpe_std_daily)
            or n_eff < 1 or trial_sharpe_std_daily < 0):
        raise ValueError("Invalid trial statistics")
    if n_eff == 1 or trial_sharpe_std_daily == 0:
        return 0.

    def tail_difference(x):
        return -math.expm1(n_eff * norm.logcdf(x)) - math.exp(n_eff * norm.logsf(x))

    expected_maximum, _ = quad(tail_difference, 0, np.inf, epsabs=1e-11)
    return trial_sharpe_std_daily * expected_maximum


def dsr(returns, n_eff, trial_sharpe_std_daily):
    if n_eff > 1 and (trial_sharpe_std_daily is None or trial_sharpe_std_daily <= 0):
        return None
    return psr(returns, deflated_threshold(n_eff, trial_sharpe_std_daily or 0.))


def effective_trials(correlations):
    matrix = np.asarray(correlations, dtype=float)
    if (matrix.ndim != 2 or matrix.shape[0] != matrix.shape[1] or not matrix.size
            or not np.isfinite(matrix).all() or not np.allclose(matrix, matrix.T)
            or not np.allclose(np.diag(matrix), 1)):
        raise ValueError("Expected a finite trial correlation matrix")
    values = np.linalg.eigvalsh(matrix)
    if values.min() < -1e-8:
        raise ValueError("Trial correlation matrix is not positive semidefinite")
    return float(np.clip(values.sum()**2 / (values @ values), 1, len(values)))


def minimum_track_record(returns, benchmark_daily=0., probability=.90):
    moments = _moments(returns)
    if moments is None or moments[0] <= benchmark_daily:
        return None
    sr, scale = moments
    return math.ceil(1 + (norm.ppf(probability) * scale / (sr - benchmark_daily))**2)


def circular_bootstrap_mean_interval(values, *, seed=0, repetitions=10_000, block=5):
    """95% interval of a mean using fixed-length circular blocks.

    For a paired comparison, pass one difference per shared observation.
    """
    values = np.asarray(values, dtype=float)
    if values.ndim != 1 or not values.size or not np.isfinite(values).all():
        raise ValueError("Expected a nonempty finite one-dimensional series")
    if type(block) is not int or block < 1 or type(repetitions) is not int or repetitions < 1:
        raise ValueError("Block length and repetitions must be positive integers")
    n = len(values)
    rng = np.random.default_rng(seed)
    starts = rng.integers(n, size=(repetitions, (n + block - 1) // block))
    indices = ((starts[:, :, None] + np.arange(block)) % n).reshape(repetitions, -1)[:, :n]
    return np.quantile(values[indices].mean(axis=1), [0.025, 0.975]).tolist()


def stationary_bootstrap(returns, *, seed=0, repetitions=1000, block=5):
    values = np.asarray(returns, dtype=float)
    totals = _stationary_log_totals(values, seed, repetitions, block)
    return np.quantile(np.expm1(totals), [.025, .975]).tolist() if totals is not None else None


def paired_bootstrap_interval(candidate, control, *, seed=19, repetitions=10_000, block=20):
    """95% interval of compounded return differences on shared resampled dates."""
    candidate, control = np.asarray(candidate, dtype=float), np.asarray(control, dtype=float)
    if candidate.ndim != 1 or candidate.shape != control.shape:
        raise ValueError("Expected paired one-dimensional return series of equal length")
    totals = _stationary_log_totals(np.column_stack((candidate, control)), seed, repetitions, block)
    if totals is None:
        return None
    candidate_total, control_total = np.expm1(totals).T
    return np.quantile(candidate_total - control_total, [.025, .975]).tolist()


def _stationary_log_totals(values, seed, repetitions, block):
    if (len(values) < 4 or not np.isfinite(values).all() or np.any(values <= -1)
            or block < 1 or repetitions < 10):
        return None
    rng = np.random.default_rng(seed)
    n = len(values)
    positions = rng.integers(n, size=repetitions)
    log_returns = np.log1p(values)
    totals = log_returns[positions].copy()
    for _ in range(1, n):
        reset = rng.random(repetitions) < 1 / block
        positions = (positions + 1) % n
        positions[reset] = rng.integers(n, size=int(reset.sum()))
        totals += log_returns[positions]
    return totals


def daily_rows(result):
    by_day = {}
    peak = result.initial_capital
    drawdown = 0.
    for row in result.equity:
        drawdown = max(drawdown, 1 - row.worst / peak)
        peak = max(peak, row.close)
        day = row.ts.astimezone(MOSCOW).date()
        by_day[day] = dict(session_date=day, equity=row.close, worst_drawdown_to_date=drawdown,
                           benchmark=row.benchmark, taxed_benchmark=row.taxed_benchmark,
                           after_tax=row.after_tax, cash_rub=row.cash_rub, lqdt_rub=row.lqdt_rub,
                           excess_equity=row.close / row.benchmark,
                           gross_rub=row.gross_rub, net_rub=row.net_rub,
                           dividend_receivable_rub=row.dividend_receivable_rub,
                           dividend_payable_rub=row.dividend_payable_rub, tax_liability_rub=row.tax_liability_rub,
                           lqdt_units=row.lqdt_units, lqdt_pending_rub=row.lqdt_pending_rub,
                           margin_deficit_rub=row.margin_deficit_rub,
                           cash_share=row.cash_rub / row.close if row.close > 0 else None)
    return list(by_day.values())


def _cagr(ratio, days):
    return float(ratio**(365 / days) - 1) if days > 0 and ratio > 0 else None


def summarize(result, *, n_eff=1., trial_sharpe_std_daily=None, seed=0, bootstrap_block_sessions=5):
    daily = daily_rows(result)
    initial = result.initial_capital
    equity = np.array([initial, *(row["equity"] for row in daily)])
    bench = np.array([initial, *(row["benchmark"] for row in daily)])
    ratio = equity / bench
    returns = np.diff(ratio) / ratio[:-1] if np.all(ratio > 0) else np.array([])
    days = (daily[-1]["session_date"] - daily[0]["session_date"]).days
    excess_cagr = _cagr(ratio[-1], days)
    dd = daily[-1]["worst_drawdown_to_date"]
    excess_dd = float(np.max(1 - ratio / np.maximum.accumulate(ratio)))
    raw_sr = sharpe(returns)
    downside = float(np.sqrt(np.mean(np.minimum(returns, 0.)**2))) if len(returns) else 0.
    after_tax_excess = daily[-1]["after_tax"] / bench[-1]
    by_year = {}
    for year in sorted({row["session_date"].year for row in daily}):
        idx = [i for i, row in enumerate(daily) if row["session_date"].year == year]
        by_year[str(year)] = float(ratio[idx[-1] + 1] / ratio[idx[0]] - 1) if ratio[idx[0]] > 0 else None
    return dict(
        total_return=float(equity[-1] / initial - 1),
        pure_alpha_return=float((equity[-1] - result.counters.get("interest_rub", 0.)) / initial - 1),
        excess_return=float(ratio[-1] - 1),
        excess_cagr=excess_cagr, after_tax_excess_cagr=_cagr(after_tax_excess, days),
        after_tax_excess_cagr_vs_taxed_cash=_cagr(daily[-1]["after_tax"] / daily[-1]["taxed_benchmark"], days),
        excess_sharpe=raw_sr * math.sqrt(TRADING_DAYS) if raw_sr is not None else None,
        excess_sortino=float(returns.mean() / downside * math.sqrt(TRADING_DAYS)) if downside else None,
        excess_calmar=excess_cagr / excess_dd if excess_dd and excess_cagr is not None else None,
        max_drawdown=float(dd), psr_0=psr(returns), dsr=dsr(returns, n_eff, trial_sharpe_std_daily),
        min_track_record_sessions=minimum_track_record(returns),
        block_bootstrap_95ci=stationary_bootstrap(returns, seed=seed, block=bootstrap_block_sessions),
        bootstrap_block_sessions=bootstrap_block_sessions,
        n_eff=n_eff, turnover_rub=sum(fill.notional for _, fill, _ in result.fills),
        regime_excess=by_year,
    )


def concentration(trade_pnl):
    """Profit removed from the observed result, without simulating reallocation."""
    values = tuple(trade_pnl)
    positive = sorted((pnl for pnl in values if pnl > 0), reverse=True)
    total = sum(positive)
    return dict(ex_top_5_trades_net=sum(values) - sum(positive[:5]),
                herfindahl_profit=sum((pnl / total)**2 for pnl in positive) if total else None)


def breakeven_extra_bps(evaluate, *, ceiling=200., iterations=12):
    """Re-run the same strategy under greater execution cost."""
    if evaluate(0.) <= 0:
        return 0.
    if evaluate(ceiling) > 0:
        return None
    low, high = 0., ceiling
    for _ in range(iterations):
        midpoint = (low + high) / 2
        if evaluate(midpoint) > 0:
            low = midpoint
        else:
            high = midpoint
    return low
