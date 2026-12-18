"""Offline readiness checks and an explicitly requested read-only transport probe."""
import argparse
import json
import os
import re
import subprocess
from datetime import timedelta
from math import isfinite

import polars as pl

from ..execution import DEFAULT_PROFILE_PATH, ExecutionModel
from .common import session_day
from .tinvest_client import BrokerError, TInvest

MODES = ("public_l2", "account_ops", "paper_readiness")


def local_errors(mode, env, profile_path):
    if mode not in MODES:
        raise ValueError("Invalid live preflight mode")
    errors = []
    if mode != "public_l2" and not env.get("TINVEST_PAPER_ACCOUNT_ID", "").strip():
        errors.append("paper_account_missing")
    if mode == "paper_readiness":
        if not all(env.get(key, "").strip() for key in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")):
            errors.append("telegram_missing")
        if not profile_path.is_file():
            errors.append("profile_missing")
        else:
            try:
                rows = ExecutionModel.load_profile(profile_path)
                usable = any(
                    row["fills"] > 0 and row["sessions"] > 0
                    and all(isfinite(row[key]) and row[key] >= 0
                            for key in ("slippage_bps_p50", "slippage_bps_p90"))
                    and isfinite(row["max_order_rub_l2"]) and row["max_order_rub_l2"] > 0
                    for row in rows.values() if row.get("fills")
                )
            except (OSError, ValueError, KeyError, TypeError, pl.exceptions.PolarsError):
                usable = False
            if not usable:
                errors.append("profile_unusable")
    return errors


def open_client(mode):
    errors = local_errors(mode, os.environ, DEFAULT_PROFILE_PATH)
    if errors:
        raise BrokerError(", ".join(errors))
    return TInvest.from_env()


def _output(*args):
    try:
        proc = subprocess.run(args, capture_output=True, timeout=12, check=False)
        if proc.returncode == 0:
            return proc.stdout.decode("ascii", errors="replace")
    except (OSError, subprocess.TimeoutExpired):
        pass
    return ""


def service_state():
    output = _output("sc.exe", "query", "W32Time")
    # Numeric state precedes the invariant SCM state name even on localized Windows.
    match = re.search(r":\s*[1-7]\s+(RUNNING|STOPPED|PAUSED|\w+_PENDING)\b", output)
    return match[1].lower() if match else "unknown"


def clock_sample():
    output = _output("w32tm.exe", "/stripchart", "/computer:time.windows.com",
                     "/samples:3", "/dataonly")
    values = [float(s.replace(",", ".")) * 1000 for s in
              re.findall(r"([+-]\d+[.,]\d+)s\s*$", output, re.MULTILINE)]
    if len(values) != 3:
        return "clock_unknown", None
    worst = max(values, key=abs)
    status = "clock_ok" if abs(worst) < 100 else "clock_warning" if abs(worst) <= 250 else "clock_skew"
    return status, worst


def check(mode, *, env=None, profile_path=DEFAULT_PROFILE_PATH, probe=False, **client_options):
    env = os.environ if env is None else env
    errors = local_errors(mode, env, profile_path)
    result = dict(mode=mode, network="not_checked", errors=errors,
                  route="explicit_proxy" if env.get("TINVEST_HTTPS_PROXY") else "direct")
    result["w32time"] = service_state()
    result["clock"], result["offset_ms"] = clock_sample() if probe else ("not_checked", None)
    try:
        client = TInvest.from_env(env, **client_options)
    except BrokerError as error:
        reason = str(error)
        errors.append(reason if reason in {"invalid_ca", "invalid_proxy", "invalid_token"} else "token_missing")
        return result
    with client:
        if not probe or errors:
            return result
        day = session_day()
        try:
            client.call("InstrumentsService/TradingSchedules", {
                "exchange": "MOEX", "from": f"{day}T00:00:00Z",
                "to": f"{day + timedelta(days=1)}T00:00:00Z",
            })
        except BrokerError as error:
            reason = str(error)
            if reason == "ProxyError" or reason == "HTTP 407":
                result["network"] = "proxy_error"
            elif reason.endswith("Timeout"):
                result["network"] = "timeout"
            elif reason.startswith("HTTP "):
                result["network"] = "http_refused"
                result["http_status"] = int(reason.split()[1])
            else:
                result["network"] = "connection_error"
        except ValueError:
            result["network"] = "invalid_response"
        else:
            result["network"] = "ok"
    return result


def print_check(mode, *, probe=False):
    result = check(mode, probe=probe)
    print(json.dumps(result))
    return int(bool(result["errors"]) or (probe and result["network"] != "ok"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=MODES)
    parser.add_argument("--probe", action="store_true")
    args = parser.parse_args()
    return print_check(args.mode, probe=args.probe)


if __name__ == "__main__":
    raise SystemExit(main())
