"""H-056. Predetermined SBMX / IMOEXF pair on the shared daily engine."""

import argparse
import json
import re
from collections import namedtuple
from datetime import date, datetime, time
from math import floor, isfinite, sqrt
from pathlib import Path

import numpy as np
import polars as pl

from experiments.h048_h051_intraday_hi2_futoi import digest
from scripts.verify_data_manifest import verify
from trading_model.accounting import AccountingConfig
from trading_model.data_view import Dataset
from trading_model.engine import BacktestEngine, EngineConfig
from trading_model.execution import ExecutionConfig
from trading_model.metrics import daily_rows, sharpe
from trading_model.types import MOSCOW, Bar, CashFundQuote, Instrument, Settlement

PINS = (
    "d4be2b16ae52281738ffb171637e524b213e4438b66cb1cd0adb6d35b109c169",
    "9df7ff0df08c167bc6d0c626445143dfd9fe70ebc26d73c6592890b22334206e",
)
FILE_COUNT = 461
TABLES = dict(
    bonds_etfs_daily="SBMX",
    forts_perpetual_daily="IMOEXF",
    lqdt_daily="LQDT",
    risk_free_daily="RUSFAR",
    indices_daily="MCFTR",
)
MULT = 10
Session = namedtuple("Session", "day spot settle swap fund rate index sv fv lv")
COSTS = {"base": (4, 8, 0.20), "stress": (6, 16, 0.25)}


def load(root):
    manifest = root / "data/manifest.json"
    if (digest(manifest), digest(root / "configs/equity_action_evidence.json")) != PINS:
        raise ValueError("Unexpected input pin")
    verify(root)
    files = {f["path"] for f in json.loads(manifest.read_bytes())["files"]}
    tables = {}
    for name, ticker in TABLES.items():
        path = f"data/processed/{name}.parquet"
        if len(files) != FILE_COUNT or path not in files:
            raise ValueError("Incomplete manifest")
        df = (
            pl.scan_parquet(root / path)
            .filter(
                pl.col("secid") == ticker,
                pl.col("tradedate")
                .cast(pl.String)
                .is_between(pl.lit("2023-11-14"), pl.lit("2025-12-30")),
            )
            .collect()
        )
        tables[ticker] = {
            date.fromisoformat(str(r["tradedate"])): r for r in df.iter_rows(named=True)
        }
        if not df.height or len(tables[ticker]) != df.height:
            raise ValueError("Missing or duplicate sessions")
    rows = []
    for d, f in sorted(tables["IMOEXF"].items()):
        s, fund = tables["SBMX"][d], tables["LQDT"][d]
        rate = tables["RUSFAR"][d]["close"] if d in tables["RUSFAR"] else None
        index = tables["MCFTR"][d]["close"]
        if (
            not isfinite(f["swaprate"])
            or not isfinite(index)
            or index <= 0
            or (d in tables["RUSFAR"] and not isfinite(rate))
        ):
            raise ValueError("Invalid daily input")
        rows.append(
            Session(
                d,
                s["close"],
                f["settleprice"],
                f["swaprate"],
                fund["close"],
                rate,
                index,
                int(s["volume"]),
                int(f["volume"]),
                int(fund["volume"]),
            )
        )
    return rows


def targets(equity, spot, future):
    contracts = round(0.7 * equity / (future * MULT))
    return {"SBMX": floor(contracts * future * MULT / spot), "IMOEXF": -contracts}


def trigger(month, drift, buffer, utilization):
    return month or drift > 0.05 or buffer < 0.15 or utilization > 0.8


def run_scenario(rows, capital, commission, spread, im, mode, control=None):
    instruments = (
        {control: Instrument(1)}
        if control
        else {
            "SBMX": Instrument(1),
            "IMOEXF": Instrument(1, MULT, True, rows[0].settle * MULT * im),
        }
    )
    cfg = AccountingConfig(
        target_aum_rub=capital,
        cash_mode=mode,
        segregated_im=True,
        lqdt_commission_bps=commission,
        lqdt_half_spread_bps=spread,
    )
    engine = BacktestEngine(
        EngineConfig(
            cfg,
            ExecutionConfig(
                commission_bps=commission, fixed_half_spread_bps=spread, impact_coeff=0
            ),
        ),
        instruments,
    )
    bars = []
    settlements = []
    for r in rows:
        start = datetime.combine(r.day, time(10), MOSCOW)
        end = datetime.combine(r.day, time(19), MOSCOW)
        for ticker, spec in instruments.items():
            price, vol = {
                "SBMX": (r.spot, r.sv),
                "IMOEXF": (r.settle, r.fv),
                "LQDT": (r.fund, r.lv),
            }[ticker]
            bars.append(
                Bar(
                    ticker,
                    start,
                    end,
                    price,
                    price,
                    price,
                    price,
                    vol,
                    vol * price * spec.multiplier,
                )
            )
            if spec.futures:
                settlements.append(Settlement(end, ticker, price, r.swap * spec.multiplier))
    rates = tuple((r.day, r.rate / 100) for r in rows if r.rate is not None)
    dataset = Dataset(
        tuple(bars),
        rates=rates,
        settlements=tuple(settlements),
        cash_fund_quotes=tuple(CashFundQuote(r.day, r.fund, r.lv) for r in rows),
        business_days=tuple(r.day for r in rows),
    )
    previous = None

    def policy(day, batch, ledger):
        nonlocal previous
        if control:
            return None if ledger.quantity(control) else {control: 1}
        new_month = previous is None or (previous.year, previous.month) != (day.year, day.month)
        previous = day
        spot, future = batch["SBMX"].close, batch["IMOEXF"].close
        equity = ledger.equity()
        cash = ledger.cash_rub + ledger.lqdt_rub
        drift = (
            abs(ledger.quantity("SBMX") * spot + ledger.quantity("IMOEXF") * MULT * future) / equity
        )
        if not ledger.quantity("IMOEXF") or trigger(
            new_month, drift, cash / equity, ledger.margin() / cash if cash > 0 else 1
        ):
            return targets(equity, spot, future)
        return None

    return engine.run_daily_targets(
        dataset, policy, [d for d, _ in rates], im, all_in=bool(control)
    )


def summarize(result):
    rows = daily_rows(result)
    initial = result.initial_capital
    c = result.counters

    def path(key):
        return np.array([initial] + [r[key] for r in rows])

    value = path("after_tax")

    def returns(v):
        return np.diff(v) / v[:-1]

    peak = np.maximum.accumulate(value)
    daily = returns(value)
    sr = sharpe((daily - returns(path("benchmark")))[1:])

    def periods(n):
        ends = {}
        for i, r in enumerate(rows, 1):
            ends[str(r["session_date"])[:n]] = i
        return dict(zip(ends, returns(value[[0, *ends.values()]]).tolist(), strict=True))

    monthly = list(periods(7).values())
    fills = [f for _, f, _ in result.fills]

    def flows(kind):
        return sum(v for _, _, k, v in result.cashflows if k == kind)

    return dict(
        total=rows[-1]["equity"] / initial - 1,
        after_tax=float(value[-1] / initial - 1),
        max_drawdown=float(max((peak - value) / peak)),
        sharpe_excess_rusfar=None if sr is None else sr * sqrt(252),
        annual=periods(4),
        monthly_positive_ratio=sum(m > 0 for m in monthly) / len(monthly),
        worst_day=float(min(daily[1:], default=0)),
        worst_month=min(monthly),
        turnover_rub=sum(f.notional for f in fills) + c["fund_turnover"],
        commission_rub=c["fees_rub"],
        spread_rub=sum(abs(f.price - f.reference) * f.notional / f.price for f in fills)
        + c["fund_spread"],
        tax_paid_rub=c["tax_paid_rub"],
        funding_total_rub=flows("funding"),
        variation_margin_total_rub=flows("variation_margin"),
        rebalance_count=c.get("rebalances", 0),
        margin_deficit_days=c["margin_deficit_days"],
        margin_calls=c.get("margin_calls", 0),
        forced_liquidations=c.get("margin_call_fills", 0),
        skips=result.skips,
    )


def verdict(r, c):
    checks = dict(
        outperform=r["after_tax"] > c["after_tax"],
        sharpe=(r["sharpe_excess_rusfar"] or 0) > 1,
        drawdown=r["max_drawdown"] <= 0.05,
        years=all(r["annual"][y] > c["annual"][y] for y in ("2024", "2025")),
        margin=not any(
            r[k] for k in ("margin_calls", "margin_deficit_days", "forced_liquidations")
        ),
    )
    return ("inconclusive" if all(checks.values()) else "stage2_fail"), checks


def evaluate(rows):
    benchmarks = {"MCFTR": rows[-1].index / rows[0].index - 1}

    def suite(capital):
        out = {}
        for label, cost in COSTS.items():
            for name, mode in [("zero_cash", "cash_zero"), ("lqdt", "lqdt")]:
                result = run_scenario(rows, capital, *cost, mode)
                out[f"{label}_{name}"] = summarize(result)
                if capital == 1000000 and label == "stress" and mode == "cash_zero":
                    last = result.equity[-1]
                    benchmarks.update(
                        RUSFAR=last.benchmark / capital - 1,
                        RUSFAR_taxed=last.taxed_benchmark / capital - 1,
                    )
            for ticker in ("SBMX", "LQDT"):
                out[f"control_{ticker.lower()}_{label}"] = summarize(
                    run_scenario(rows, capital, *cost, "cash_zero", ticker)
                )
        return out

    main = suite(1000000)
    status, checks = verdict(main["stress_zero_cash"], main["control_lqdt_stress"])
    return dict(
        status=status,
        checks=checks,
        evaluated=True,
        horizon=1,
        no_trading_permission=True,
        limitations=["missing_historical_specification", "unverified_cross_collateral_rules"],
        start=str(rows[0].day),
        end=str(rows[-1].day),
        sessions=len(rows),
        common=sum(r.rate is not None for r in rows),
        scenarios=main,
        diagnostic_100000=suite(100000),
        benchmarks=benchmarks,
    )


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("run_id")
    run = parser.parse_args(argv).run_id
    if not re.fullmatch(r"carry-[0-9]{8}-[A-Za-z0-9_-]+", run):
        raise ValueError("Invalid run ID")
    date.fromisoformat(run[6:14])
    root = Path.cwd()
    folder = root / "artifacts/runs" / run
    archive = root / "experiments/trial-evidence.json"
    if (
        folder.resolve() != folder
        or folder.exists()
        or (archive.exists() and any(x["run_id"] == run for x in json.loads(archive.read_bytes())))
    ):
        raise ValueError("Unsafe or reused run")
    payload = json.dumps(
        dict(
            run_id=run,
            sha256=PINS,
            no_trading_permission=True,
            results={"H-056": evaluate(load(root))},
        ),
        allow_nan=False,
    )
    folder.mkdir(parents=True, exist_ok=False)
    (folder / "report.json").write_text(payload, encoding="utf8")


if __name__ == "__main__":
    main()
