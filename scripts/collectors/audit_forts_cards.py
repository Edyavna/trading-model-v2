"""Audit archival FORTS cards against locally observed instruments, without opening holdout data."""
import argparse
import csv
import json
import ssl
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote
from urllib.request import urlopen

import polars as pl


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ca-file", required=True)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    ctx = ssl.create_default_context(cafile=args.ca_file)
    root = Path(__file__).resolve().parents[2]
    rows = pl.read_parquet(root / "data/processed/forts_contracts.parquet").to_dicts()

    def audit(row):
        code = row["secid"]
        result = {"secid": code, "first_observed": row["first_observed"],
                  "last_observed": row["last_observed"], "last_trade": "", "last_delivery": "",
                  "card_status": "", "url": "https://iss.moex.com/iss/securities/" + quote(code, safe="") + ".json"}
        try:
            with urlopen(result["url"] + "?iss.meta=off", context=ctx, timeout=20) as response:
                table = json.load(response)["description"]
            fields = {}
            for values in table["data"]:
                field = dict(zip(table["columns"], values, strict=True))
                fields[field["name"]] = field["value"]
            first, last = fields.get("FRSTTRADE"), fields.get("LSTTRADE")
            if (fields.get("SECID") == code and fields.get("ASSETCODE") == row["assetcode"]
                    and first and last and first <= row["first_observed"] <= row["last_observed"] <= last):
                result.update(card_status="matched", last_trade=last, last_delivery=fields.get("LSTDELDATE"))
            else:
                result["card_status"] = "identity_or_lifetime_unconfirmed"
        except (OSError, ValueError, KeyError) as exc:
            result["card_status"] = type(exc).__name__
        return result

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(audit, rows))
    with args.output.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=results[0])
        writer.writeheader()
        writer.writerows(results)
    print("Inventory:", len(results), "matched cards:", sum(r["card_status"] == "matched" for r in results))
    print("Matched with delivery date:", sum(bool(r["last_delivery"]) for r in results))
    print("Historical tick and margin by effective date: unverified. FORTS acceptance blocked.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
