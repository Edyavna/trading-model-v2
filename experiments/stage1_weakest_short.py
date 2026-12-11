"""One preregistered Stage 1 attempt for the R057 weakness signal."""
import json
from datetime import UTC, date, datetime

import numpy as np
import polars as pl
from stage1_ic_screener import ROOT, TABLES, matrix, price_inputs, write_json

from trading_model.data_view import _safe_parquet
from trading_model.experiment import manifest_hash
from trading_model.stage1 import coefficients, returns, summarize, trailing

HYPOTHESIS = "H-010"


def minute_marks(dates, tickers):
    paths = [TABLES / "bars_1m" / str(year) / f"{ticker}.parquet"
             for year in range(2022, 2026) for ticker in tickers]
    minute = pl.col("ts_utc").dt.hour().cast(pl.Int16) * 60 + pl.col("ts_utc").dt.minute()
    fields = {421: ("entry", "open"), 938: ("signal", "close"), 939: ("exit", "open")}
    rows = (pl.concat([_safe_parquet(path) for path in paths if path.is_file()])
            .filter(pl.col("session_date").is_between(date.fromisoformat(dates[0]),
                                                     date.fromisoformat(dates[-1])),
                    ~pl.col("is_synthesized"), pl.col("volume_shares") > 0,
                    minute.is_in(list(fields)))
            .select(pl.col("session_date").cast(pl.String).alias("tradedate"),
                    "secid", "open", "close", minute.alias("minute")).collect())
    return {key: matrix(rows.filter(pl.col("minute") == minute), dates, tickers, column)
            for minute, (key, column) in fields.items()}


def evaluate():
    days, close, _, _, market, market_open, _, members, names, _, basis = price_inputs(True)
    raw = pl.read_parquet(TABLES / "stocks_daily.parquet")
    factor = close / matrix(raw, days, names, "close")
    marks = {key: values * factor for key, values in minute_marks(days, names).items()}
    quotes = marks["signal"]
    signal, control = -returns(quotes, 5), -returns(quotes, 1)
    uninterrupted = np.lib.stride_tricks.sliding_window_view(np.isfinite(quotes), 6, axis=0).all(-1)
    signal[5:] = np.where(uninterrupted, signal[5:], np.nan)
    daily_ret, market_ret = returns(close), returns(market)
    beta, sigma = coefficients(daily_ret, market_ret), trailing(daily_ret, 60, np.std)
    target = np.full_like(signal, np.nan)
    calendar = [date.fromisoformat(day) for day in days]
    for i in range(len(days) - 1):
        entry = i + 1
        after_entry = entry + 1
        if after_entry == len(days):
            continue
        exit_day = after_entry if (calendar[after_entry] - calendar[entry]).days == 1 else entry
        stock_r = marks["exit"][exit_day] / marks["entry"][entry] - 1
        market_r = market[exit_day] / market_open[entry] - 1
        target[i] = np.clip((beta[i] * market_r - stock_r) / np.where(sigma[i] > 0, sigma[i], np.nan), -3, 3)
    metrics = summarize(signal, target, days, members, control)
    count = sum(row["monotone"] for row in metrics["annual"].values())
    gates = dict(rank_ic=metrics["rank_ic"] is not None and metrics["rank_ic"] >= .025,
                 icir=metrics["icir"] is not None and metrics["icir"] >= .30,
                 monotone_years=count, numeric_pass=False)
    gates["numeric_pass"] = gates["rank_ic"] and gates["icir"] and count >= 3
    return dict(status="diagnostic_partial_adjustment" if basis != "adjusted" else
                "diagnostic_market_timestamp_proxy", price_basis=basis, evaluated=True,
                metrics=metrics, gates=gates)


def main():
    with np.errstate(divide="ignore", invalid="ignore"):
        result = evaluate()
    run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    path = ROOT / "artifacts" / "runs" / run_id / "report.json"
    path.parent.mkdir(parents=True)
    write_json(path, dict(run_id=run_id, data_manifest_sha256=manifest_hash(),
                          results={HYPOTHESIS: result}))
    print(json.dumps(dict(path=path.as_posix(), **result), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
