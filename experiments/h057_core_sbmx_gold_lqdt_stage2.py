"""H-057. Frozen MX timing and a structural gold sleeve."""

import argparse
import json
import re
from collections import namedtuple
from datetime import date, datetime, time
from math import floor, isfinite
from pathlib import Path

import polars as pl

from experiments import h031_futoi_mx_stage2 as mx
from experiments.h048_h051_intraday_hi2_futoi import digest
from experiments.h056_sbmx_imoexf_carry_stage2 import summarize
from scripts.verify_data_manifest import verify
from trading_model.accounting import AccountingConfig
from trading_model.data_view import Dataset
from trading_model.engine import BacktestEngine, EngineConfig
from trading_model.execution import ExecutionConfig
from trading_model.metrics import daily_rows
from trading_model.types import MOSCOW, Bar, CashFundQuote, Instrument

INPUTS = ("data/manifest.json", "configs/equity_action_evidence.json")
PINS = (
    "8b4f16b70cce5a8e2a9119a11533a3b4654b67ed8d81fa229fd0bdc5a2f5b36d",
    "9df7ff0df08c167bc6d0c626445143dfd9fe70ebc26d73c6592890b22334206e",
)
FILE_COUNT = 461
START, END, CERT = date(2022, 8, 26), date(2025, 12, 30), date(2025, 7, 24)
COUNT = 854
S, G = "SBMX", "GLDRUB_TOM"
TABLES = {
    "indices_daily": ["IMOEX", "MCFTR"],
    "bonds_etfs_daily": [S],
    "gldrub_daily": [G],
    "lqdt_daily": ["LQDT"],
    "risk_free_daily": ["RUSFAR"],
    "futoi_daily": ["MX"],
}
Session = namedtuple("Session", "day spot gold fund rate index sv gv lv value volrur")
PATHS = (
    "candidate_75_25",
    "ablation_sbmx_only_h031",
    "ablation_static_75_25",
    "control_lqdt",
    "control_sbmx",
    "control_gldrub",
)
YEARS = ("2022", "2023", "2024", "2025")
COSTS = {"base": (4, 8), "stress": (6, 16)}


def signals(calendar, mx_rows):
    schedule = mx.opening_schedule(calendar, START, step=10)
    flags, details = mx.regimes(calendar, schedule, mx_rows)
    if next((d for d in schedule if d.year == 2025 and details[str(d)]["certified"]), None) != CERT:
        raise ValueError("Unexpected certification date")
    return flags, details


def load(root):
    if tuple(digest(root / p) for p in INPUTS) != PINS:
        raise ValueError("Unexpected input pin")
    verify(root)
    files = {x["path"] for x in json.loads((root / INPUTS[0]).read_bytes())["files"]}
    tables = {}
    for name, codes in TABLES.items():
        path = f"data/processed/{name}.parquet"
        if len(files) != FILE_COUNT or path not in files:
            raise ValueError("Incomplete manifest")
        lazy = pl.scan_parquet(root / path)
        if name == "futoi_daily":
            mx_rows = lazy.filter(
                pl.col("ticker") == "MX", pl.col("trade_session_date") <= str(END)
            ).collect()
            continue
        for code in codes:
            frame = lazy.filter(
                pl.col("secid") == code, pl.col("tradedate").cast(pl.String) <= str(END)
            ).collect()
            table = {
                date.fromisoformat(str(r["tradedate"])): r for r in frame.iter_rows(named=True)
            }
            if len(table) != frame.height or not table:
                raise ValueError("Missing or duplicate sessions")
            tables[code] = table
    days = sorted(d for d in tables["IMOEX"] if d >= START)
    calendar = sorted(tables["MCFTR"])
    if (
        len(days) != COUNT
        or days[0] != START
        or days[-1] != END
        or days != [d for d in calendar if d >= START]
    ):
        raise ValueError("Unexpected calendar")
    flags, details = signals(calendar, mx_rows.iter_rows(named=True))
    rows = []
    for d in days:
        s, g, f = (tables[t][d] for t in (S, G, "LQDT"))
        rate = tables["RUSFAR"].get(d, {}).get("close")
        row = Session(
            d,
            s["close"],
            g["close"],
            f["close"],
            rate,
            tables["MCFTR"][d]["close"],
            int(s["volume"]),
            int(g["volume"]),
            int(f["volume"]),
            s["value"],
            g["volrur"],
        )
        if any(
            not isfinite(x) or x <= 0
            for x in (
                row.spot,
                row.gold,
                row.fund,
                row.index,
                row.volrur,
                row.value,
                row.gv,
                row.sv,
            )
        ) or (rate is not None and not isfinite(rate)):
            raise ValueError("Invalid input")
        rows.append(row)
    return rows, flags, details, tables["MCFTR"][START]["open"]


def drift(weight):
    return weight < 0.20 or weight > 0.30


def run(rows, flags, name, capital, commission, spread):
    cfg = AccountingConfig(
        target_aum_rub=capital,
        cash_mode="lqdt",
        segregated_im=True,
        lqdt_commission_bps=commission,
        lqdt_half_spread_bps=spread,
    )
    execution = ExecutionConfig(
        commission_bps=commission, fixed_half_spread_bps=spread, impact_coeff=0
    )
    engine = BacktestEngine(EngineConfig(cfg, execution), {S: Instrument(1), G: Instrument(1)})
    bars = []
    for r in rows:
        start = datetime.combine(r.day, time(10), MOSCOW)
        end = datetime.combine(r.day, time(19), MOSCOW)
        for t, p, v, turnover in [(S, r.spot, r.sv, r.value), (G, r.gold, r.gv, r.volrur)]:
            bars.append(Bar(t, start, end, p, p, p, p, v, turnover))
    dataset = Dataset(
        tuple(bars),
        rates=tuple((r.day, r.rate / 100) for r in rows if r.rate is not None),
        cash_fund_quotes=tuple(CashFundQuote(r.day, r.fund, r.lv) for r in rows),
        business_days=tuple(r.day for r in rows),
    )
    state = None

    def policy(day, batch, ledger, pending):
        nonlocal state
        timed = name in PATHS[:2]
        mixed = name in (PATHS[0], PATHS[2])
        on = flags.get(day, state) if timed else name in (PATHS[2], "control_sbmx")
        if on is None:
            raise ValueError("Missing initial regime")
        equity = ledger.equity()
        gold = batch[G].close
        if state == on and (pending or not mixed or not drift(ledger.quantity(G) * gold / equity)):
            return None
        state = on
        wg = 0.25 if mixed else float(name == "control_gldrub")
        return {G: floor(equity * wg / gold), S: floor(equity * (1 - wg) * on / batch[S].close)}

    return engine.run_daily_targets(dataset, policy, dataset.business_days, 1.0, with_pending=True)


def summary(result):
    out = summarize(result)
    rows = daily_rows(result)
    prior = next(
        (x["after_tax"] for x in reversed(rows) if x["session_date"] < CERT), result.initial_capital
    )
    c = result.counters
    out.update(
        liquidated_after_tax=out["after_tax"]
        - c["liquidation_tax_increment"] / result.initial_capital,
        lqdt_fees_rub=c["lqdt_fees_rub"],
        certified_2025=rows[-1]["after_tax"] / prior - 1,
    )
    return out


def verdict(suite):
    r = suite[PATHS[0]]
    checks = dict(
        outperform=all(
            r["after_tax"] > suite[k]["after_tax"]
            for k in ("control_lqdt", "control_sbmx", "ablation_static_75_25")
        ),
        drawdown=r["max_drawdown"] <= 0.12,
        sharpe=(r["sharpe_excess_rusfar"] or 0) > 0.75,
        years=all(r["annual"].get(y, 0) > 0 for y in YEARS) and r["certified_2025"] > 0,
        margin=all(
            r[k] == 0 for k in ("margin_calls", "margin_deficit_days", "forced_liquidations")
        ),
    )
    return ("inconclusive" if all(checks.values()) else "stage2_fail"), checks


def evaluate(rows, flags, details, index_open):
    benchmarks = dict(MCFTR=rows[-1].index / index_open - 1)

    def suite(capital):
        out = {}
        for label, cost in COSTS.items():
            out[label] = {}
            for name in PATHS:
                result = run(rows, flags, name, capital, *cost)
                if capital == 1000000 and label == "stress" and name == PATHS[0]:
                    last = result.equity[-1]
                    benchmarks.update(
                        RUSFAR=last.benchmark / capital - 1,
                        RUSFAR_taxed=last.taxed_benchmark / capital - 1,
                    )
                out[label][name] = summary(result)
        return out

    main = suite(1000000)
    status, checks = verdict(main["stress"])
    return dict(
        status=status,
        checks=checks,
        evaluated=True,
        horizon=1,
        no_trading_permission=True,
        limitations=[
            "uncertified_publication_timing",
            "cets_3ndfl_manual_tax",
        ],
        start=str(rows[0].day),
        end=str(rows[-1].day),
        sessions=len(rows),
        certified_start=str(CERT),
        mx=details,
        decisions={str(k): v for k, v in flags.items()},
        scenarios=main,
        diagnostic_100000=suite(100000),
        benchmarks=benchmarks,
    )


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("run_id")
    run = parser.parse_args(argv).run_id
    if not re.fullmatch(r"h057-[0-9]{8}-[A-Za-z0-9_-]+", run):
        raise ValueError("Invalid run ID")
    date.fromisoformat(run[5:13])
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
            results={"H-057": evaluate(*load(root))},
        ),
        allow_nan=False,
    )
    folder.mkdir(parents=True, exist_ok=False)
    (folder / "report.json").write_text(payload, encoding="utf8")


if __name__ == "__main__":
    main()
