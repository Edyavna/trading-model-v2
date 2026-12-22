"""Publish daily coverage, exchange-tape audit and execution profile."""
import json
from datetime import date

from .audit_daily_execution import audit
from .build_execution_profile import EmptyProfile, build
from .common import LIVE, MOSCOW, finish, read_rows, session_day, timestamp
from .compact_live_data import compact
from .preflight import open_client
from .warmup_instruments import CONFIG, session


def prior_audit_day(day, root=LIVE, excluded=None):
    """Select the latest eligible local session before the unfinished trading day."""
    if excluded is None:
        excluded = json.loads(CONFIG.read_text(encoding="utf-8"))["excluded_sessions"]
    raw, signals = root / "raw", root / "signals"
    names = {path.name for path in raw.glob("*") if path.is_dir()}
    names.update(path.stem for path in signals.glob("*.jsonl") if path.is_file())
    for name in sorted(names, reverse=True):
        try:
            candidate = date.fromisoformat(name)
        except ValueError:
            continue
        if name != str(candidate) or candidate >= day or name in excluded:
            continue
        books = raw / name / "orderbook_l2.jsonl"
        if any(row.get("valid") and row.get("phase") != "smoke" for row in read_rows(books)):
            return candidate
        for row in read_rows(signals / f"{name}.jsonl"):
            try:
                local_day = timestamp(row.get("signal_ts_utc")).astimezone(MOSCOW).date()
            except (TypeError, ValueError, OverflowError):
                continue
            if local_day == candidate:
                return candidate
    return None


def main():
    refreshed = False
    audit_day = None
    try:
        day = session_day()
        with open_client("public_l2") as client:
            snapshot = session(client, day)
            if not snapshot["is_trading_day"]:
                return finish(0, status="non_trading_day", profile_refreshed=False,
                              audit_day=None, audit_errors=None)
            compact(day)
            try:
                profile_rows = build()
            except EmptyProfile:
                return finish(0, 1, "profile_not_refreshed", profile_refreshed=False,
                              audit_day=None, audit_errors=None)
            refreshed = True
            audit_day = prior_audit_day(day)
            if audit_day is None:
                return finish(profile_rows, 0, status="audit_deferred", profile_refreshed=True,
                              audit_day=None, audit_errors=None)
            rows, audit_errors = audit(client, audit_day, snapshot["instruments"])
    except Exception as error:
        # CLI boundary: retain stage information without leaking transport details.
        return finish(0, 1, profile_refreshed=refreshed, audit_errors=1 if refreshed else None,
                      audit_day=None if audit_day is None else str(audit_day), failure_type=type(error).__name__)
    return finish(rows, audit_errors, profile_refreshed=True, audit_day=str(audit_day), audit_errors=audit_errors)


if __name__ == "__main__":
    raise SystemExit(main())
