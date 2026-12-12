"""Build a partial, auditable equity total-return panel with public evidence."""
import hashlib
import json
from bisect import bisect_right
from collections import Counter, defaultdict
from datetime import date as calendar_date
from math import isclose

import polars as pl
from download_public_dividends import DATA, ROOT

START, END = "2021-01-01", "2025-12-31"


def evidence(name):
    return json.loads((ROOT / "configs" / name).read_text(encoding="utf-8-sig"))


def settlement_sessions(sessions, exceptions):
    """Derive RUB settlement sessions from exchange sessions and NCC exceptions."""
    return sorted({day for day in sessions if day < "2025-03-01"
                   or calendar_date.fromisoformat(day).weekday() < 5}
                  - {day for day, enabled in exceptions.items() if not enabled}
                  | {day for day, enabled in exceptions.items() if enabled})


def reconcile(candidates, official, splits, sessions, settlements=None):
    by_key = defaultdict(list)
    for row in candidates:
        by_key[row["secid"], row["record_date"]].append(row)
    for row in official:
        by_key[row["secid"], row["record_date"]].append(dict(
            source="issuer", amount=row["dividend_gross_rub"], url=row["source"],
            last_buy_source=None, cum_div_date=row.get("cum_div_date"),
            ex_div_date=row.get("ex_div_date"), settlement_source=row.get("settlement_source")))
    accepted, unresolved = [], []
    session_set = set(sessions)
    if settlements is None:
        settlements = settlement_sessions(sessions, {})
    for (ticker, date), rows in sorted(by_key.items()):
        if not START <= date <= END:
            raise ValueError(f"Outside the approved period: {ticker} {date}")
        primary = [r for r in rows if r["source"] == "issuer"]
        verified_dates = {(r["cum_div_date"], r["ex_div_date"]) for r in primary
                          if r["settlement_source"]}
        if verified_dates:
            if len(verified_dates) != 1:
                raise ValueError(f"Conflicting verified settlement dates: {ticker} {date}")
            last_buy, ex_date = next(iter(verified_dates))
            if (last_buy not in session_set or ex_date not in session_set
                    or not last_buy < ex_date or last_buy >= date):
                raise ValueError(f"Invalid verified settlement dates: {ticker} {date}")
        else:
            lag = 2 if date < "2023-07-31" else 1
            cutoff = bisect_right(settlements, date) - 1 - lag
            if cutoff < 0:
                unresolved.append((ticker, date, "calendar_bound"))
                continue
            pos = bisect_right(sessions, settlements[cutoff])
            if not 0 < pos < len(sessions):
                unresolved.append((ticker, date, "calendar_bound"))
                continue
            last_buy, ex_date = sessions[pos - 1], sessions[pos]
        a = {r["amount"] for r in rows if r["source"] == "smartlab"}
        b = {r["amount"] for r in rows if r["source"] == "dohod"}
        source_last_buy = {r["last_buy_source"] for r in rows if r["last_buy_source"]}
        if primary:
            # Preserve other payments with the same record date unless source totals are ambiguous.
            gross = {r["amount"] for r in primary}
            if (a | b) - gross:
                unresolved.append((ticker, date, "additional_amount_candidates"))
        elif any(tick == ticker and ex_date < effective for tick, effective in splits):
            unresolved.append((ticker, date, "possible_split_adjusted_amount"))
            continue
        elif a and b and all(sum(isclose(x, y, rel_tol=0, abs_tol=.005) for y in b) == 1 for x in a) and len(a) == len(b):
            gross = a
        elif len(a | b) == 1:
            gross = a | b
        else:
            unresolved.append((ticker, date, "source_disagreement" if a and b else "single_source"))
            continue
        if source_last_buy and source_last_buy != {last_buy}:
            unresolved.append((ticker, date, "calendar_conflict"))
            if not verified_dates:
                continue
        evidence_kind = "two_public_sources" if a and b else "single_public_source"
        accepted.append(dict(secid=ticker, record_date=date, ex_div_date=ex_date,
                             amount=sum(gross), evidence="issuer" if primary else evidence_kind,
                             sources=sorted({r["url"] for r in rows}
                                            | {r["settlement_source"] for r in primary
                                               if r["settlement_source"]})))
    return accepted, unresolved


def adjust(stock, cash, splits):
    """Apply split and cash factors from the ex-session forward."""
    rows = (stock.join(cash, on=["secid", "tradedate"], how="left")
            .join(splits, on=["secid", "tradedate"], how="left")
            .sort(["secid", "tradedate"]))
    rows = rows.with_columns(pl.col("cash").fill_null(0), pl.col("new_per_old").fill_null(1))
    if rows.filter((pl.col("cash") > 0) & (pl.col("close").is_null() | (pl.col("close") <= 0))).height:
        raise ValueError("Missing or nonpositive ex-session close")
    rows = rows.with_columns((pl.col("new_per_old") * pl.when(pl.col("cash") > 0)
                              .then(1 + pl.col("cash") / pl.col("close")).otherwise(1))
                             .cum_prod().over("secid").alias("factor"))
    return rows.with_columns((pl.col("open") * pl.col("factor")).alias("open"),
                             (pl.col("close") * pl.col("factor")).alias("close")).select(stock.columns)


def main():
    stock = pl.read_parquet(DATA / "stocks_daily.parquet")
    sessions = sorted(stock["tradedate"].unique().to_list())
    if not sessions or not START <= sessions[0] <= sessions[-1] <= END:
        raise ValueError("Equity data outside approved range")
    universe = pl.read_parquet(DATA / "universe_pit.parquet")["secid"].unique().to_list()
    files = ("dividend_candidates", "dividend_candidates_annual")
    candidates = pl.concat([pl.read_parquet(DATA / f"{name}.parquet") for name in files
                            if (DATA / f"{name}.parquet").is_file()]).unique()
    official = pl.read_parquet(DATA / "dividends.parquet").to_dicts()
    manifest = evidence("equity_action_evidence.json")
    official.extend(
        dict(row, secid=ticker)
        for row in manifest.get("verified_cash_payments", [])
        for ticker in row["secids"]
    )
    rejected = {(row["secid"], row["record_date"])
                for row in manifest.get("rejected_dividend_proposals", [])}
    if rejected.intersection((row["secid"], row["record_date"]) for row in official):
        raise ValueError("Rejected dividend proposal conflicts with a verified payout")
    candidate_rows = [row for row in candidates.to_dicts()
                      if (row["secid"], row["record_date"]) not in rejected]
    splits = {(row["secid"], row["date"]): row["new_per_old"] for row in manifest["splits"]}
    if any(not START <= dt <= END or ratio <= 0 for (_, dt), ratio in splits.items()):
        raise ValueError("Invalid split evidence")
    settlements = settlement_sessions(sessions, manifest.get("rub_settlement_exceptions", {}))
    accepted, unresolved = reconcile(candidate_rows, official, splits, sessions, settlements)
    payments = pl.DataFrame(accepted)
    applicable = stock.select("secid", "tradedate").filter(pl.col("secid").is_in(universe))
    cash = (payments.group_by("secid", "ex_div_date").agg(pl.col("amount").sum().alias("cash"))
            .rename({"ex_div_date": "tradedate"}))
    cash_applied = cash.join(applicable, on=["secid", "tradedate"], how="semi")
    split_table = pl.DataFrame([dict(secid=ticker, tradedate=day, new_per_old=ratio)
                                for (ticker, day), ratio in splits.items()])
    if split_table.join(applicable, on=["secid", "tradedate"], how="anti").height:
        raise ValueError("A confirmed split has no matching session in the stock panel")
    prices = adjust(stock, cash_applied, split_table)
    path = DATA / "stocks_daily_adjusted.parquet"
    prices.write_parquet(path, compression="zstd")
    payments.write_parquet(DATA / "dividends_reconciled.parquet", compression="zstd")
    pl.DataFrame(unresolved, schema=["secid", "record_date", "reason"], orient="row").write_parquet(
        DATA / "dividends_unresolved.parquet", compression="zstd")
    report = dict(complete=False, source="Primary disclosures and checked public calendars",
                  sha256=hashlib.sha256(path.read_bytes()).hexdigest(), historical_tickers=len(universe),
                  candidates=candidates.height, agreed_events=payments.height,
                  rejected_proposals=candidates.height - len(candidate_rows),
                  applied_cash_days=cash_applied.height, applied_cash_tickers=cash_applied["secid"].n_unique(),
                  applied_splits=len(splits), unresolved=Counter(row[2] for row in unresolved),
                  issuer_events=payments.filter(pl.col("evidence") == "issuer").height,
                  documented_transitions=len(manifest["lineage"]), lineage_splicing=False)
    (DATA / "corporate_actions_quality.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
