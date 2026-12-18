import json
from dataclasses import replace
from datetime import date

import httpx
import polars as pl
import pytest

from trading_model.data_view import load_forts_specs
from trading_model.experiment import ExperimentConfig, run_experiment
from trading_model.live.build_execution_profile import build
from trading_model.types import Instrument


@pytest.mark.parametrize(("failure", "reason"), [
    (httpx.ProxyError, "proxy_error"),
    (httpx.ConnectTimeout, "timeout"),
    (None, "http_refused"),
])
def test_local_and_probe_redact(failure, reason, monkeypatch):
    monkeypatch.setattr("trading_model.live.preflight._output", lambda *args: "")
    from trading_model.live.preflight import check

    secrets = ("fake_token", "fake_account", "fake_user", "fake_password")
    env = dict(TINVEST_TOKEN=secrets[0], TINVEST_PAPER_ACCOUNT_ID=secrets[1],
               TINVEST_HTTPS_PROXY=f"http://{secrets[2]}:{secrets[3]}@localhost:8080")
    calls = []

    def handler(request):
        calls.append(request)
        assert request.url.host == "invest-public-api.tbank.ru"
        if failure:
            raise failure(" ".join(secrets))
        return httpx.Response(403, text=" ".join(secrets))

    transport = httpx.MockTransport(handler)
    result = check("account_ops", env=env, transport=transport)
    assert result["network"] == "not_checked"
    assert not calls
    result = check("account_ops", env=env, probe=True, transport=transport, sleep=lambda _: None)
    assert result["network"] == reason
    assert calls
    assert all(secret not in json.dumps(result) for secret in secrets)


def test_paper_and_empty_profile(tmp_path, monkeypatch):
    monkeypatch.setattr("trading_model.live.preflight._output", lambda *args: "")
    from trading_model.live.preflight import check

    output = tmp_path / "profile.parquet"
    env = {"TINVEST_TOKEN": "fixture"}
    assert not check("public_l2", env=env, profile_path=output)["errors"]
    errors = check("paper_readiness", env=env, profile_path=output)["errors"]
    assert {"paper_account_missing", "telegram_missing", "profile_missing"} <= set(errors)
    output.write_bytes(b"old")
    with pytest.raises(ValueError, match="No usable L2"):
        build(tmp_path, output)


@pytest.mark.parametrize(("change", "reason"), [
    ({"minstep": None}, "minstep"),
    ({"source": "", "spec_status": "expiry_verified"}, "verification/source"),
    ({"effective_to": "2025-01-10"}, "coverage"),
])
def test_forts_requires_verified_dated_coverage(tmp_path, change, reason):
    path = tmp_path / "spec.parquet"
    row = dict(secid="F", minstep=1., stepprice=2., initial_margin=100.,
               last_trade_date="2025-02-01", effective_from="2025-01-01",
               effective_to="2025-01-11", source="dated fixture", spec_status="historical_verified")
    pl.DataFrame([row | change]).write_parquet(path)
    with pytest.raises(ValueError, match=reason):
        load_forts_specs(["F"], path, start=date(2025, 1, 10), end=date(2025, 1, 11))


@pytest.mark.parametrize("declared", [False, True])
def test_experiment_refuses_manual_forts_specs(sample, tmp_path, declared):
    data, _ = sample
    if declared:
        data = replace(data, forts_tickers=("A",))
    spec = Instrument(1) if declared else Instrument(1, 1., True, 100.)
    with pytest.raises(ValueError, match="FORTS.*frozen"):
        run_experiment(ExperimentConfig("manual"), lambda: pytest.fail("strategy created"),
                       data, {"A": spec}, output_root=tmp_path)
    assert not list(tmp_path.iterdir())


def test_verified_forts_intervals_cover_period(tmp_path):
    path = tmp_path / "verified.parquet"
    terms = dict(secid="F", minstep=1., stepprice=2., initial_margin=100.,
                 last_trade_date="2025-02-01", source="fixture", spec_status="historical_verified")
    pl.DataFrame([
        terms | dict(effective_from="2025-01-01", effective_to="2025-01-10"),
        terms | dict(effective_from="2025-01-11", effective_to="2025-01-20"),
    ]).write_parquet(path)
    assert load_forts_specs(["F"], path, start=date(2025, 1, 10), end=date(2025, 1, 11)) == {
        "F": Instrument(1, 2., True, 100.),
    }


def test_proxy_is_passed_without_enabling_ambient_environment(monkeypatch):
    from trading_model.live.tinvest_client import TInvest

    options = {}

    def client(**kwargs):
        options.update(kwargs)

    monkeypatch.setattr(httpx, "Client", client)
    user, password = "user", "password"
    TInvest("fixture", proxy=f"http://{user}:{password}@localhost:8080")
    assert options["proxy"].url.host == "localhost"
    assert options["proxy"].auth == ("user", "password")
    assert not options["trust_env"]
    assert not options["follow_redirects"]
    assert options["base_url"] == "https://invest-public-api.tbank.ru"


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_real_proxy_tls_contexts(scheme):
    import ssl

    from trading_model.live.tinvest_client import HOST, TInvest

    with TInvest.from_env({"TINVEST_TOKEN": "fixture",
                           "TINVEST_HTTPS_PROXY": f"{scheme}://127.0.0.1:10808"}) as broker:
        assert isinstance(broker.client, httpx.Client)
        # Inspect the actual proxy pool in the locked HTTPX version without sending a request.
        pool = broker.client._transport_for_url(httpx.URL(HOST))._pool
        origin = pool._ssl_context
        assert origin is broker.client._transport._pool._ssl_context
        assert origin.verify_mode == ssl.CERT_REQUIRED and origin.check_hostname
        assert pool._proxy_url.scheme == scheme.encode()
        assert pool._proxy_ssl_context is (origin if scheme == "https" else None)
