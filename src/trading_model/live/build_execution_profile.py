"""Build a prospective execution profile by ticker, hour, side and order size."""
import json
from collections import defaultdict
from pathlib import Path

import polars as pl

from .common import LIVE, MOSCOW, SIZES, finish, timestamp
from .compact_live_data import atomic_parquet
from .warmup_instruments import CONFIG

OUTPUT = Path("configs/calibrated_execution_profile.parquet")


class EmptyProfile(ValueError):
    """No eligible observations to publish."""


def build(root=LIVE, output=OUTPUT):
    settings = json.loads(CONFIG.read_text(encoding="utf-8"))
    fraction = settings["depth_fraction"]
    excluded = set(settings["excluded_sessions"])
    if not 0 < fraction <= .20:
        raise ValueError("Invalid L2 depth fraction")
    groups = defaultdict(list)
    for path in sorted((root / "parquet/orderbook_l2").glob("*.parquet")):
        for row in pl.read_parquet(path).iter_rows(named=True):
            if row["valid"] and row["phase"] != "smoke":
                stamp = timestamp(row["orderbook_ts_utc"]).astimezone(MOSCOW)
                if stamp.date().isoformat() in excluded:
                    continue
                groups[row["secid"], stamp.hour].append((stamp.date(), row))
    report = []
    for (secid, hour), observations in sorted(groups.items()):
        dates = {day for day, _ in observations}
        rows = [row for _, row in observations]
        for side, depth in (("buy", "depth_ask_5_rub"), ("sell", "depth_bid_5_rub")):
            depths = pl.Series([row[depth] for row in rows])
            spreads = pl.Series([row["spread_bps"] for row in rows])
            limit = fraction * depths.quantile(.10, interpolation="lower")
            for label, amount in SIZES.items():
                slips = pl.Series([row.get(f"{side}_slip_bps_{label}") for row in rows],
                                  dtype=pl.Float64).drop_nulls()
                report.append(dict(
                    secid=secid, hour_msk=hour, side=side, amount_rub=amount,
                    first_session=str(min(dates)), last_session=str(max(dates)),
                    sessions=len(dates), snapshots=len(rows), fills=len(slips),
                    exhausted_fraction=1 - len(slips) / len(rows),
                    spread_bps_p50=spreads.median(), spread_bps_p90=spreads.quantile(.90),
                    slippage_bps_p50=slips.median(), slippage_bps_p90=slips.quantile(.90),
                    max_order_rub_l2=limit,
                ))
    if not report:
        raise EmptyProfile("No usable L2 input; execution profile was not refreshed")
    atomic_parquet(output, pl.from_dicts(report, infer_schema_length=None))
    return len(report)


if __name__ == "__main__":
    try:
        raise SystemExit(finish(build()))
    except EmptyProfile:
        raise SystemExit(finish(0, 1, "profile_not_refreshed")) from None
