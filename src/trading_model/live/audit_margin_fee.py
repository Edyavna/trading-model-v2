"""Read existing margin fee operations without placing trades."""
import argparse
import json
import os
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

from .common import LIVE, atomic_json, finish, quote
from .tinvest_client import BrokerError, TInvest

TARIFFS = Path("configs/broker_margin_tariffs.json")
FEE = "OPERATION_TYPE_MARGIN_FEE"


def tariff_estimate(plan, amount):
    tiers = json.loads(TARIFFS.read_text(encoding="utf-8"))["plans"][plan]
    tier = next(tier for tier in tiers
                if tier["maximum_rub"] is None or amount <= tier["maximum_rub"])
    return round(tier.get("fee_rub", amount * tier.get("rate_per_day", 0)), 2)


def charges(client, account, day):
    start = datetime.combine(day, time(), UTC) - timedelta(hours=3)
    args = {"accountId": account, "from": start.isoformat(),
            "to": (start + timedelta(days=1)).isoformat(), "operationTypes": [FEE], "limit": 100}
    fees = []
    visited = set()
    while True:
        response = client.call("OperationsService/GetOperationsByCursor", args)
        for item in response["items"]:
            payment = item["payment"]
            if item["type"] == FEE and payment["currency"] == "rub":
                fees.append(dict(date=item["date"], charge_rub=-quote(payment)))
        if not response.get("hasNext"):
            return fees
        cursor = response["nextCursor"]
        if not cursor or cursor in visited:
            raise BrokerError("Invalid statement pagination")
        visited.add(cursor)
        args["cursor"] = cursor


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", required=True, type=date.fromisoformat)
    parser.add_argument("--plan", required=True, choices=("investor", "trader", "premium"))
    parser.add_argument("--uncovered-rub", required=True, type=float)
    args = parser.parse_args()
    account = os.getenv("TINVEST_PAPER_ACCOUNT_ID")
    if not account or not 0 <= args.uncovered_rub < float("inf"):
        parser.error("Configure a fixed account and nonnegative uncovered balance")
    with TInvest.from_env() as client:
        fees = charges(client, account, args.date)
    expected = tariff_estimate(args.plan, args.uncovered_rub)
    observed = round(sum(item["charge_rub"] for item in fees), 2) if fees else None
    atomic_json(LIVE / "margin_fee_audit" / f"{args.date}.json",
                dict(plan=args.plan, expected_rub=expected, observed_rub=observed, fees=fees,
                     observed_matches_estimate=observed == expected if observed is not None else None))
    return finish(len(fees), status="no_fee_observed" if not fees else "ok")


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (BrokerError, OSError, ValueError, KeyError) as error:
        raise SystemExit(str(error) if isinstance(error, BrokerError) else type(error).__name__) from None
