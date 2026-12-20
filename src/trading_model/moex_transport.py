"""Explicit MOEX route. Never inherit OS proxies or expose credentials."""

import os
from base64 import b64encode
from urllib.parse import unquote, urlsplit

import httpx


def proxy_url():
    return os.environ.get("MOEX_HTTPS_PROXY", "").strip() or None


def mode():
    return "explicit_proxy" if proxy_url() else "direct"


def check_echo(token, *values):
    proxy = proxy_url()
    secrets = [token, proxy]
    if proxy:
        parts = urlsplit(proxy)
        if parts.password:
            password = unquote(parts.password)
            auth = unquote(parts.username or "") + ":" + password
            secrets.extend([parts.password, password, b64encode(auth.encode()).decode()])
    for value in values:
        if isinstance(value, httpx.Headers):
            value = b"\n".join(k + b": " + v for k, v in value.raw)
        data = value if isinstance(value, bytes) else str(value).encode()
        if any(secret and secret.encode() in data for secret in secrets):
            raise ValueError("Credential reflected")


def new_client(ctx, read):
    try:
        return httpx.Client(
            verify=ctx,
            trust_env=False,
            follow_redirects=False,
            proxy=proxy_url(),
            timeout=httpx.Timeout(read, connect=20),
        )
    except Exception:
        pass
    raise ValueError("Invalid MOEX transport configuration")


class StreamCounter:
    """Count distinct response transports, retaining references to prevent id reuse."""

    def __init__(self):
        self._streams = {}
        self.connections = 0

    def observe(self, response):
        stream = response.extensions.get("network_stream")
        if stream is None:
            self.connections = None
        elif self.connections is not None:
            self._streams[id(stream)] = stream
            self.connections = len(self._streams)
