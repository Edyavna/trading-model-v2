"""Account-level daily broker margin tariffs shared by simulation and statement audit."""
import json
from dataclasses import dataclass
from datetime import date
from math import isfinite
from pathlib import Path

SNAPSHOT_PATH = Path(__file__).resolve().parents[2] / "configs" / "broker_margin_tariffs.json"


@dataclass(frozen=True)
class MarginTariffs:
    source: str
    as_of: str | None
    effective_from: date | None
    effective_through: date | None
    plans: dict

    def daily_fee(self, plan, amount):
        if not isfinite(amount) or amount < 0:
            raise ValueError("Invalid uncovered account amount")
        tiers = self.plans.get(plan)
        if tiers is None:
            raise ValueError(f"No margin tariff for plan {plan}")
        for maximum, fee, rate in tiers:
            if maximum is None or amount <= maximum:
                return round(fee if fee is not None else amount * rate, 2)
        raise ValueError(f"No terminal margin tariff tier for {plan}")


def _tariff(payload):
    start, end = (date.fromisoformat(payload[key]) if payload.get(key) else None
                  for key in ("effective_from", "effective_through"))
    if (start is None) != (end is None) or start is not None and start > end:
        raise ValueError("Invalid dated margin tariff interval")
    plans = {}
    for plan, rows in payload["plans"].items():
        tiers = []
        previous = 0
        for i, row in enumerate(rows):
            maximum = row["maximum_rub"]
            fee, rate = row.get("fee_rub"), row.get("rate_per_day")
            if ((fee is None) == (rate is None)
                    or any(not isfinite(x) or x < 0 for x in (fee, rate) if x is not None)
                    or (maximum is None) != (i == len(rows) - 1)
                    or maximum is not None and (not isfinite(maximum) or maximum <= previous)):
                raise ValueError(f"Invalid tier in margin tariff {plan}")
            tiers.append((maximum, fee, rate))
            previous = maximum
        if not tiers:
            raise ValueError(f"Missing tiers in margin tariff {plan}")
        plans[plan] = tuple(tiers)
    return MarginTariffs(payload["source"], payload.get("as_of"), start, end, plans)


def load_margin_tariffs(path=SNAPSHOT_PATH):
    return _tariff(json.loads(Path(path).read_text(encoding="utf-8-sig")))


def load_historical_tariffs(path):
    if path is None:
        return ()
    raw = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    tables = [_tariff(row) for row in raw.get("schedules", ())]
    if not tables or any(row.effective_from is None for row in tables):
        raise ValueError("Historical margin requires a dated tariff schedule")
    tables.sort(key=lambda row: row.effective_from)
    if any(left.effective_through >= right.effective_from for left, right in zip(tables, tables[1:], strict=False)):
        raise ValueError("Overlapping historical margin tariffs")
    return tuple(tables)
