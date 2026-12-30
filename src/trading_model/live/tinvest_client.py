"""Fixed-host read-only T-Invest transport."""
import asyncio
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
    "InstrumentsService/Futures", "InstrumentsService/Etfs", "InstrumentsService/Currencies",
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


class _Transport:
    asynchronous = False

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
        client_type = httpx.AsyncClient if self.asynchronous else httpx.Client
        self.client = client_type(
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


class TInvest(_Transport):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.client.close()

    def read_response(self, endpoint, payload=None):
        if endpoint not in ALLOWED:
            raise BrokerError("Method outside read-only allowlist")
        return self._request("POST", PREFIX + endpoint, json=payload or {})

    def call(self, endpoint, payload=None):
        return self.read_response(endpoint, payload).json()

    def call_raw(self, endpoint, payload=None):
        return self.read_response(endpoint, payload).content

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


class L2Client(_Transport):
    """One HTTP pool per window. No account or history operations."""
    asynchronous = True

    async def __aenter__(self):
        await self.client.__aenter__()
        return self

    async def __aexit__(self, *exc):
        await self.client.__aexit__(*exc)

    async def book(self, uid, deadline):
        try:
            async with asyncio.timeout_at(deadline):
                return await self._poll(uid, deadline)
        except TimeoutError:
            raise BrokerError("PollDeadline") from None

    async def _poll(self, uid, deadline):
        endpoint = "MarketDataService/GetOrderBook"
        if endpoint not in ALLOWED:
            raise BrokerError("Method outside read-only allowlist")
        now = asyncio.get_running_loop().time
        for attempt in range(2):
            left = deadline - now()
            if left <= 0:
                raise BrokerError("PollDeadline")
            pause = 0.3 + random.uniform(0, 0.15)
            try:
                response = await self.client.post(
                    PREFIX + endpoint, json={"instrumentId": uid, "depth": 20},
                    timeout=httpx.Timeout(min(15, left), connect=min(3, left)),
                )
                if now() >= deadline:
                    raise BrokerError("PollDeadline")
                if response.is_success:
                    return response.json()
                failure = f"HTTP {response.status_code}"
                if response.status_code not in RETRYABLE:
                    raise BrokerError(failure)
                headers = response.headers
                try:
                    reset = float(headers.get("retry-after", headers.get("x-ratelimit-reset", "0")))
                    pause = max(pause, reset - time.time() if reset > 1e9 else reset)
                except ValueError:
                    raise BrokerError(failure) from None
            except httpx.TransportError as error:
                failure = type(error).__name__
            if attempt == 0:
                if now() + pause >= deadline:
                    raise BrokerError("PollDeadline")
                await asyncio.sleep(pause)
        raise BrokerError(failure)
