"""Inventory reproducible development data and report current archived coverage."""
import argparse
import hashlib
import json

import polars as pl
import pyarrow as pa
import pyarrow.parquet as pq
from download_moex_1m_archive import OUT, SCHEMA, universe
from download_moex_daily_universe import END, ROOT, START

ISS = "download_moex_daily_universe.py --ca-file <MOEX_CA>"
MINUTE = "download_moex_1m_archive.py --ca-file <MOEX_CA>"
ACTIONS = ("build_verified_dividends.py", "download_public_dividends.py",
           "download_public_dividend_calendar.py", "reconcile_public_actions.py")
FORTS = ("download_forts_daily.py --ca-file <MOEX_CA>", "build_forts_tables.py",
         "apply_forts_expiry_evidence.py --fill-history --ca-file <MOEX_CA>")
MARKETS = ("bonds_etfs_daily", "macro_rates_zcyc_daily", "forts_perpetual_daily")
DAILY = {**dict.fromkeys(MARKETS, ("download_dev_markets.py",)),
         **dict.fromkeys(("stocks_daily", "universe_pit", "indices_daily", "risk_free_daily",
                          "sector_membership"), (ISS,)),
         **dict.fromkeys(("forts_daily", "forts_contracts", "commodities_rub_daily"), FORTS),
         **dict.fromkeys(("stocks_daily_adjusted", "dividends_reconciled", "dividends_unresolved"), ACTIONS),
         "algopack_tradestats_daily": ("download_algopack_eq_dev.py --backfill", "download_algopack_eq_dev.py --build"),
         "algopack_obstats_daily": ("download_algopack_eq_dev.py --backfill", "download_algopack_eq_dev.py --build"),
         "cnyrub_daily": ("download_cnyrub_daily.py",),
         "futoi_extended_daily": ("download_futoi_extended_daily.py",),
         "algopack_hi2_daily": ("download_algopack_hi2_dev.py",),
         "futoi_daily": ("download_futoi_daily.py",),
         **dict.fromkeys(("rvi_daily", "gldrub_daily"), ("download_rvi_gldrub_daily.py --ca-file <MOEX_CA>",)),
         "lqdt_daily": ("download_lqdt_daily.py --ca-file <MOEX_CA>",),
         "dividends": (ACTIONS[0],),
         "dividend_candidates": (ACTIONS[1],),
         "dividend_candidates_annual": (ACTIONS[2],),
         "universe_pit_top50": (MINUTE,)}


def inventory():
    frozen_h021 = OUT / "algopack/eq/2025-h021-daily.json"
    manifest_path = OUT.parent / "manifest.json"
    if manifest_path.is_file():
        previous = json.loads(manifest_path.read_bytes())
        if any(entry["kind"] == "algopack_eq_h021" for entry in previous["files"]) and not frozen_h021.is_file():
            raise ValueError(f"Missing frozen H-021 input: {frozen_h021}")
    if frozen_h021.is_file():
        yield frozen_h021, ("check_eq_top40_close.py --freeze-h021-input",), "algopack_eq_h021"
    for name, commands in DAILY.items():
        path = OUT / f"{name}.parquet"
        if path.is_file():
            yield path, commands, "daily_or_reference"
    for folder in ("bars_1m", "bars_1m_checkpoints", "algopack"):
        directory = OUT / folder
        if directory.is_symlink() or directory.is_junction():
            raise ValueError(f"Unexpected linked data directory: {directory}")
        if not directory.is_dir():
            continue
        for partition in sorted(directory.iterdir()):
            if partition.is_symlink() or partition.is_junction():
                raise ValueError(f"Unexpected linked partition: {partition}")
            for path in sorted(partition.glob("*.parquet")):
                if folder == "algopack":
                    day, ticker = path.stem.rsplit("-", 1)
                    flag = "--future" if partition.name in {"futoi", "futoi_public"} else "--equity"
                    source = " --public-futoi" if partition.name == "futoi_public" else ""
                    commands = (f"download_algopack.py --date {day} {flag} {ticker}{source} --ca-file <MOEX_CA>",)
                elif folder == "bars_1m_checkpoints":
                    year = partition.name[:4]
                    if (OUT / "bars_1m" / year / path.name).is_file():
                        continue
                    commands = (f"{MINUTE} --tickers {path.stem} --months {partition.name}",)
                else:
                    commands = (f"{MINUTE} --tickers {path.stem}",)
                yield path, commands, folder


def gaps(pit, daily):
    prices = pl.read_parquet(OUT / "stocks_daily_adjusted.parquet").sort("secid", "tradedate")
    prices = prices.filter(pl.col("close") > 0).with_columns(
        (pl.col("open") / pl.col("close").shift(1).over("secid") - 1).alias("gap"))
    imoex = pl.read_parquet(OUT / "indices_daily.parquet").filter(pl.col("secid") == "IMOEX")
    imoex = imoex.sort("tradedate").select("tradedate", pl.col("close").pct_change().alias("imoex_return"))
    core = pit.filter(pl.col("liquidity_rank") <= 25).with_columns(
        pl.col("effective_date").str.slice(0, 7).alias("month")).select("month", "secid")
    events = pl.read_parquet(OUT / "dividends_reconciled.parquet").select(
        "secid", pl.col("ex_div_date").alias("tradedate")).unique()
    return (prices.join(daily.select("secid", "tradedate"), on=["secid", "tradedate"], how="semi")
            .with_columns(pl.col("tradedate").str.slice(0, 7).alias("month"))
            .join(core, on=["month", "secid"], how="semi")
            .join(events, on=["secid", "tradedate"], how="anti")
            .join(imoex, on="tradedate", how="left")
            .filter((pl.col("gap").abs() > 0.035)
                    & (pl.col("imoex_return").abs().fill_null(0) <= 0.035))
            .select("secid", "tradedate", "gap", "imoex_return").to_dicts())


def write_json(path, payload):
    pending = path.with_suffix(".tmp")
    pending.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    pending.replace(path)


def register_daily(names):
    target = OUT.parent / "manifest.json"
    previous = json.loads(target.read_bytes())
    updates = {}
    for name in names:
        path = OUT / f"{name}.parquet"
        if path.is_symlink() or path.is_junction():
            raise ValueError(f"Unexpected linked file: {path}")
        with path.open("rb") as file:
            sha = hashlib.file_digest(file, "sha256").hexdigest()
        relative = path.relative_to(ROOT).as_posix()
        updates[relative] = dict(
            path=relative, sha256=sha, kind="daily_or_reference",
            rows=pq.ParquetFile(path).metadata.num_rows,
            commands=[f"uv run --locked python scripts/collectors/{cmd}" for cmd in DAILY[name]],
        )
    previous["files"] = [f for f in previous["files"] if f["path"] not in updates]
    previous["files"].extend(updates.values())
    write_json(target, previous)
    print(f"Manifest: {len(previous['files'])} files")


def main(*, register_algopack_eq=False, register_rvi_gldrub=False, register_cny_futoi_hi2=False,
         register_dev_markets=False):
    if OUT.is_symlink() or OUT.is_junction() or OUT.parent.is_symlink() or OUT.parent.is_junction():
        raise ValueError("Linked data roots are not supported")
    if register_dev_markets:
        return register_daily(MARKETS)
    if register_cny_futoi_hi2:
        return register_daily(("cnyrub_daily", "futoi_extended_daily", "algopack_hi2_daily"))
    if register_algopack_eq:
        return register_daily(("algopack_tradestats_daily", "algopack_obstats_daily"))
    if register_rvi_gldrub:
        return register_daily(("rvi_daily", "gldrub_daily"))
    pit, daily = universe()
    expected = daily.select("secid", pl.col("tradedate").cast(pl.String).alias("day")).with_columns(
        pl.col("day").str.slice(0, 4).alias("year")).group_by(["secid", "year"]).agg(pl.col("day"))
    coverage = {(ticker, year): {"days": set(days), "observed": set(), "main_minutes": 0}
                for ticker, year, days in expected.iter_rows()}
    files = []
    minute_rows = 0
    for path, commands, kind in inventory():
        if path.is_symlink() or path.is_junction():
            raise ValueError(f"Unexpected linked file: {path}")
        with path.open("rb") as file:
            sha = hashlib.file_digest(file, "sha256").hexdigest()
        relative = path.relative_to(ROOT).as_posix()
        if kind == "algopack_eq_h021":
            previous = json.loads((OUT.parent / "manifest.json").read_bytes())
            entry, = (entry for entry in previous["files"] if entry["path"] == relative)
            if sha != entry["sha256"]:
                raise ValueError(f"SHA-256 mismatch for frozen {relative}")
            files.append(entry)
            continue
        parquet = pq.ParquetFile(path)
        files.append(dict(path=relative, sha256=sha, kind=kind,
                          rows=parquet.metadata.num_rows,
                          commands=[f"uv run --locked python scripts/collectors/{cmd}" for cmd in commands]))
        if kind.startswith("bars_1m"):
            schema = parquet.schema_arrow
            if schema.names != SCHEMA.names or any(
                expected.type != actual.type
                and not (pa.types.is_dictionary(expected.type) and pa.types.is_dictionary(actual.type)
                         and expected.type.value_type == actual.type.value_type)
                for expected, actual in zip(SCHEMA, schema, strict=True)
            ):
                raise ValueError(f"Unexpected candle schema: {path}")
            frame = pl.read_parquet(path)
            local = pl.col("ts_utc").dt.convert_time_zone("Europe/Moscow").dt.date()
            expected_period = pl.col("session_date").cast(pl.String).str.starts_with(path.parent.name)
            valid = frame.select(
                pl.all_horizontal(pl.all().is_not_null()).all(),
                pl.col("ts_utc").is_unique().all().alias("unique_minutes"),
                (local == pl.col("session_date")).all().alias("local_date"),
                expected_period.all().alias("partition"),
                (pl.col("secid") == path.stem).all().alias("ticker"),
                ((pl.col("low") > 0) & (pl.col("low") <= pl.min_horizontal("open", "close"))
                 & (pl.max_horizontal("open", "close") <= pl.col("high"))
                 & pl.col("high").is_finite()).all().alias("ohlc"),
                ((pl.col("volume_shares") >= 0) & (pl.col("value_rub") >= 0)
                 & pl.col("value_rub").is_finite()).all().alias("turnover"),
                (~pl.col("is_synthesized")).all().alias("observed"),
            ).row(0)
            if not all(valid) or not frame["ts_utc"].is_sorted():
                raise ValueError(f"Invalid timestamps, OHLC or volume in {path}")
            year = path.parent.name[:4]
            stats = coverage[path.stem, year]
            stats["observed"].update(frame["session_date"].cast(pl.String).unique().to_list())
            stats["main_minutes"] += frame.filter(
                (pl.col("session_phase") == "main")
                & pl.col("session_date").cast(pl.String).is_in(sorted(stats["days"]))).height
            minute_rows += parquet.metadata.num_rows
    for stats in coverage.values():
        stats["missing_days"] = sorted(stats["days"] - stats.pop("observed"))
        stats["expected_days"] = len(stats.pop("days"))
        stats["main_fraction"] = stats["main_minutes"] / (520 * stats["expected_days"])
    anomalies = gaps(pit, daily)
    report = dict(minute_rows=minute_rows, tickers=pit["secid"].n_unique(),
                  coverage=[dict(ticker=ticker, year=year, **stats)
                            for (ticker, year), stats in sorted(coverage.items())],
                  unexplained_overnight_gaps=anomalies)
    write_json(OUT / "archive_quality_report.json", report)
    write_json(OUT.parent / "manifest.json", dict(version=1, start=START, end=END, files=files))
    print(f"Manifest: {len(files)} files, {minute_rows} archived candles, {len(anomalies)} gap candidates")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--register-algopack-eq", action="store_true",
                       help="Register just the EQ daily pair without price analysis")
    group.add_argument("--register-rvi-gldrub", action="store_true",
                       help="Register only RVI and GLDRUB_TOM without price analysis")
    group.add_argument("--register-cny-futoi-hi2", action="store_true",
                       help="Register CNY, extended FUTOI and HI2 only")
    group.add_argument("--register-dev-markets", action="store_true")
    main(**vars(parser.parse_args()))
