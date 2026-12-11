import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import polars as pl
from download_moex_daily_universe import (
    END,
    FUT_ROOTS,
    ROOT,
    START,
    context,
    fetch,
    save,
    unique_daily,
)

PATH = "history/engines/futures/markets/forts/securities"
FOCUS = FUT_ROOTS | {"GL", "GOLD", "CNY", "CNYRUBF", "EURRUBF", "MIXF"}
COLUMNS = "SECID,ASSETCODE,TRADEDATE,CLOSE,SETTLEPRICE,SWAPRATE,VOLUME"


def main():
    parser = argparse.ArgumentParser(description="Discover observed contracts in weekly snapshots.")
    parser.add_argument("--ca-file", required=True, type=Path)
    args = parser.parse_args()
    ctx = context(args.ca_file)
    cache = ROOT / "data" / "cache" / "forts"
    cache.mkdir(parents=True, exist_ok=True)
    dates = (
        pl.read_parquet(ROOT / "data" / "processed" / "indices_daily.parquet")
        .filter(pl.col("secid") == "IMOEX")["tradedate"].sort().to_list()
    )

    def cached(key, path, **params):
        file = cache / f"{key}.json"
        if file.is_file():
            return json.loads(file.read_text(encoding="utf-8"))
        rows = fetch(ctx, path, **params, **{"history.columns": COLUMNS})
        tmp = file.with_suffix(".tmp")
        tmp.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        tmp.replace(file)
        return rows

    def snapshot(day):
        return cached(f"discovery-{day}", PATH, date=day)

    first_per_month = {}
    for day in dates:
        first_per_month.setdefault(day[:7], day)
    anchors = sorted(set(first_per_month.values()) | set(dates[::5]) | {dates[-1]})
    with ThreadPoolExecutor(max_workers=8) as pool:
        contracts = {r["secid"] for rows in pool.map(snapshot, anchors) for r in rows
                     if r["assetcode"] in FOCUS or r["secid"] in FOCUS}
        print(f"FORTS candidates: {len(contracts)} from {len(anchors)} snapshots", flush=True)

        def history(secid):
            return cached(f"contract-{secid}", f"{PATH}/{secid}", **{"from": START, "till": END})

        rows = []
        for i, batch in enumerate(pool.map(history, sorted(contracts)), 1):
            rows.extend(batch)
            if i % 100 == 0:
                print(f"FORTS histories: {i}/{len(contracts)}", flush=True)
    save(unique_daily(rows, ["tradedate", "secid"]), "forts_daily")


if __name__ == "__main__":
    main()
