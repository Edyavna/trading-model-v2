import runpy
import sys
from datetime import date
from pathlib import Path
from urllib.error import HTTPError, URLError

import pytest

collector_path = str(Path(__file__).parents[1] / "scripts" / "collectors")
sys.path.insert(0, collector_path)
try:
    COLLECTOR = runpy.run_path(
        str(Path(__file__).parents[1] / "scripts" / "collectors" / "check_minute_tinvest.py")
    )
finally:
    sys.path.remove(collector_path)


def test_proxy_selection_prefers_cli_and_disables_environment_fallback():
    assert COLLECTOR["proxy_handler"]("cli", "environment").proxies["https"] == "cli"
    assert COLLECTOR["proxy_handler"](None, "environment").proxies["https"] == "environment"
    assert COLLECTOR["proxy_handler"](None, None).proxies == {}


def test_strict_tls_context_uses_required_hostname_check():
    tls = COLLECTOR["context"](
        Path(__file__).parents[1] / "configs" / "Russian_Trusted_Root_CA.cer"
    )
    assert tls.verify_mode.name == "CERT_REQUIRED"
    assert tls.check_hostname is True


def test_current_lot_volume_conversion_and_exact_match():
    assert COLLECTOR["compare"](
        {"t": (1.0, 1.0, 1.0, 1.0, 33380)},
        {"t": (1.0, 1.0, 1.0, 1.0, 3338)},
        10,
    ) == {"overlap": 1, "iss_only": 0, "tinvest_only": 0, "median_close_error": 0.0,
          "ohlc_mismatches": 0, "volume_mismatches": 0}


def test_mismatch_counts_open_and_volume():
    result = COLLECTOR["compare"](
        {"t": (2.0, 2.0, 2.0, 2.0, 37622)},
        {"t": (1.0, 2.0, 2.0, 2.0, 33658)},
        1,
    )
    assert result["ohlc_mismatches"] == 1
    assert result["volume_mismatches"] == 1


def candle(stamp, complete=True, volume=1):
    price = {"units": 1, "nano": 0}
    return {"time": stamp, "isComplete": complete, "volume": volume,
            "open": price, "high": price, "low": price, "close": price}


def test_incomplete_candles_are_skipped():
    result = COLLECTOR["parse_candles"]([candle("2023-06-01T10:00:00+00:00", False)], date(2023, 6, 1))
    assert result == {}


def test_duplicate_and_foreign_date_candles_are_rejected():
    with pytest.raises(ValueError, match="duplicate"):
        COLLECTOR["parse_candles"]([candle("2023-06-01T10:00:00+00:00"),
                                     candle("2023-06-01T10:00:00+00:00")], date(2023, 6, 1))
    with pytest.raises(ValueError, match="Invalid date"):
        COLLECTOR["parse_candles"]([candle("2023-06-02T10:00:00+00:00")], date(2023, 6, 1))


def test_missing_token_is_cli_error(monkeypatch):
    monkeypatch.delenv("TINVEST_TOKEN", raising=False)
    monkeypatch.setattr(sys, "argv", ["check", "--date", "2023-06-01", "--lot-size", "1"])
    with pytest.raises(SystemExit):
        COLLECTOR["main"]()


class FailingOpener:
    def __init__(self, error):
        self.error = error

    def open(self, request, timeout):
        raise self.error


def test_http_401_and_url_errors_keep_separate_messages():
    http_error = HTTPError("https://example.test", 401, "unauthorized", {}, None)
    with pytest.raises(SystemExit, match="T-Invest HTTP 401"):
        COLLECTOR["fetch_payload"](FailingOpener(http_error), object())
    with pytest.raises(SystemExit, match="T-Invest unavailable: URLError"):
        COLLECTOR["fetch_payload"](FailingOpener(URLError("offline")), object())
