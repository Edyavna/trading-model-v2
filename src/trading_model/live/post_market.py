"""Publish daily coverage, exchange-tape audit and execution profile."""
from .audit_daily_execution import audit
from .build_execution_profile import EmptyProfile, build
from .common import finish, session_day
from .compact_live_data import compact
from .preflight import open_client
from .warmup_instruments import session


def main():
    refreshed = False
    audit_errors = None
    try:
        day = session_day()
        with open_client("public_l2") as client:
            snapshot = session(client, day)
            if not snapshot["is_trading_day"]:
                return finish(0, status="non_trading_day", profile_refreshed=False, audit_errors=None)
            compact(day)
            try:
                build()
            except EmptyProfile:
                return finish(0, 1, "profile_not_refreshed", profile_refreshed=False, audit_errors=None)
            refreshed = True
            rows, audit_errors = audit(client, day, snapshot["instruments"])
    except Exception as error:
        # CLI boundary: retain stage information without leaking transport details.
        return finish(0, 1, profile_refreshed=refreshed, audit_errors=1 if refreshed else None,
                      failure_type=type(error).__name__)
    return finish(rows, audit_errors, profile_refreshed=True, audit_errors=audit_errors)


if __name__ == "__main__":
    raise SystemExit(main())
