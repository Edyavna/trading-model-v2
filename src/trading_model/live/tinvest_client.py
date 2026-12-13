"""Fixed-host read-only T-Invest transport."""
import os
import random
import ssl
import time
from pathlib import Path
from urllib.parse import urlsplit

import certifi
import httpx

HOST = "https://invest-public-api.tbank.ru"
DEFAULT_CA = Path("configs/Russian_Trusted_Root_CA.cer")
PREFIX = "/rest/tinkoff.public.invest.api.contract.v1."
ALLOWED = frozenset({
    "InstrumentsService/Shares", "InstrumentsService/GetInstrumentBy",
    "InstrumentsService/GetDividends", "InstrumentsService/TradingSchedules",
    "MarketDataService/GetOrderBook", "MarketDataService/GetOrderBooks",
    "MarketDataService/GetTradingStatus", "MarketDataService/GetLastPrices",
    "UsersService/GetAccounts", "UsersService/GetMarginAttributes",
    "OrdersService/GetMaxLots", "OperationsService/GetOperationsByCursor",
})
RETRYABLE = {429, 502, 503, 504}


class BrokerError(RuntimeError):
    """Sanitized failure safe to write to the job log."""


class TInvest:
    def __init__(self, token, *, ca_file=None, proxy=None, transport=None, sleep=time.sleep):
        if not token or not token.strip():
            raise BrokerError("TINVEST_TOKEN missing")
        if any(not 33 <= ord(char) <= 126 for char in token):
            raise BrokerError("invalid_token")
        context = ssl.create_default_context(cafile=certifi.where())
        if ca_file:
            try:
                path = Path(ca_file)
                content = path.read_bytes()
                if content.startswith(b"-----BEGIN"):
                    context.load_verify_locations(cafile=str(path))
                else:
                    context.load_verify_locations(cadata=content)
            except (OSError, ValueError):
                raise BrokerError("invalid_ca") from None
        if proxy:
            try:
                url = urlsplit(proxy)
                if (url.scheme not in {"http", "https"} or not url.hostname
                        or url.port == 0 or url.path not in {"", "/"} or url.query or url.fragment):
                    raise ValueError
                proxy = httpx.Proxy(proxy, ssl_context=context if url.scheme == "https" else None)
            except (httpx.InvalidURL, ValueError):
                raise BrokerError("invalid_proxy") from None
        self.client = httpx.Client(
            base_url=HOST, http2=True, verify=context, trust_env=False,
            follow_redirects=False, timeout=httpx.Timeout(15, connect=5),
            headers={"Authorization": f"Bearer {token}"}, transport=transport,
            proxy=proxy if transport is None else None,
        )
        self.sleep = sleep
        self.http_version = None

    @classmethod
    def from_env(cls, env=None, **kwargs):
        env = os.environ if env is None else env
        return cls(env.get("TINVEST_TOKEN"), ca_file=env.get("TINVEST_CA_FILE") or DEFAULT_CA,
                   proxy=env.get("TINVEST_HTTPS_PROXY"), **kwargs)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.client.close()

    def call(self, endpoint, payload=None):
        if endpoint not in ALLOWED:
            raise BrokerError("Method outside read-only allowlist")
        return self._request("POST", PREFIX + endpoint, json=payload or {}).json()

    def history(self, day, uid):
        return self._request("GET", f"/history-trades/{day.isoformat()}",
                             params={"instrumentId": uid}).content

    def _request(self, method, path, **kwargs):
        for attempt, delay in enumerate((0.3, 0.8, 2.0, 4.0), start=1):
            reset = 0.0
            try:
                response = self.client.request(method, path, **kwargs)
                self.http_version = response.http_version
                if response.is_success:
                    return response
                failure = f"HTTP {response.status_code}"
                if response.status_code not in RETRYABLE:
                    raise BrokerError(failure)
                try:
                    reset = float(response.headers.get("retry-after",
                                  response.headers.get("x-ratelimit-reset", "0")))
                    if reset > 1e9:
                        reset -= time.time()
                except ValueError:
                    reset = 0.0
            except (httpx.NetworkError, httpx.TimeoutException, httpx.ProtocolError, httpx.ProxyError) as error:
                failure = type(error).__name__
            if attempt < 4:
                self.sleep(max(delay + random.uniform(0, 0.15), min(reset, 60)))
        raise BrokerError(failure)
