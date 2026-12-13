"""Publish daily coverage, exchange-tape audit and execution profile."""
from .audit_daily_execution import audit
from .build_execution_profile import EmptyProfile, build
from .common import finish, session_day
from .compact_live_data import compact
from .preflight import open_client
from .tinvest_client import BrokerError
from .warmup_instruments import session


def main():
    day = session_day()
    with open_client("public_l2") as client:
        snapshot = session(client, day)
        if not snapshot["is_trading_day"]:
            return finish(0, status="non_trading_day")
        compact(day)
        try:
            build()
        except EmptyProfile:
            return finish(0, 1, "profile_not_refreshed")
        rows, errors = audit(client, day, snapshot["instruments"])
        return finish(rows, errors)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (BrokerError, OSError, ValueError, KeyError) as error:
        raise SystemExit(str(error) if isinstance(error, BrokerError) else type(error).__name__) from None
