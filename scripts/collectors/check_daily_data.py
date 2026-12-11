import json
from pathlib import Path

import polars as pl

ROOT = Path(__file__).resolve().parents[2] / "data" / "processed"
TABLES = {
    "stocks_daily": "tradedate", "universe_pit": "effective_date", "indices_daily": "tradedate",
    "risk_free_daily": "tradedate", "sector_membership": "tradedate",
    "dividends": "published_date", "forts_daily": "tradedate", "forts_contracts": "first_observed",
    "commodities_rub_daily": "tradedate",
}


def main():
    report = {}
    for table, field in TABLES.items():
        path = ROOT / f"{table}.parquet"
        if not path.is_file():
            report[table] = {"status": "missing"}
            continue
        df = pl.read_parquet(path)
        fields = [field] + (["last_observed"] if table == "forts_contracts" else [])
        for name in fields:
            dates = df[name].cast(pl.String)
            if dates.null_count() or (dates < "2021-01-01").any() or (dates > "2025-12-31").any():
                raise ValueError(f"{table} has dates outside the approved historical range")
        result = {"rows": df.height, "first": df[field].min(), "last": df[field].max()}
        if table == "universe_pit":
            counts = df.group_by(field).len()["len"]
            bad = df.filter((pl.col("asof") >= pl.col(field)) | (pl.col("active_days_ratio") < 0.95))
            duplicate = df.select(pl.struct(field, "secid").is_duplicated().any()).item()
            if counts.max() > 40 or bad.height or duplicate:
                raise ValueError("Invalid PIT membership")
            result.update(months=len(counts), min_size=counts.min(), max_size=counts.max())
        if table == "indices_daily":
            result["series"] = dict(df.group_by("secid").len().sort("secid").iter_rows())
        if table == "dividends":
            result["coverage"] = "verified_sample_only"
        if table == "forts_contracts":
            result["missing_expiry"] = df["expiry_date"].null_count()
            result["missing_stepprice"] = df["stepprice"].null_count()
        if table == "commodities_rub_daily":
            result["non_null_brent_proxy"] = df["brent_rub_gross_proxy"].count()
            result["non_null_gold_proxy"] = df["gold_rub_gross_proxy"].count()
        report[table] = result
    (ROOT / "data_quality_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
