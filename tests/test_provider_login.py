"""Exercise the real ephemeral loopback listener and stub only the upstream provider."""

from __future__ import annotations

import base64
import hashlib
import http.client
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

from app.services import provider_login
from app.services.provider_login import ProviderLogin


@pytest.fixture
def login():
    service = ProviderLogin()
    yield service
    service.close()


def _begin(service):
    flow = service.start()
    url = urlsplit(flow["url"])
    assert (url.scheme, url.netloc, url.path) == ("https", "openrouter.ai", "/auth")
    params = {name: values[0] for name, values in parse_qs(url.query).items()}
    callback = urlsplit(params["callback_url"])
    assert callback.scheme == "http" and callback.hostname == "127.0.0.1" and callback.port
    assert params["code_challenge_method"] == "S256"
    assert flow["login_id"] not in flow["url"] and "code_verifier" not in params
    return flow["login_id"], params, callback


def _callback(target, query, *, host=None, path=None):
    connection = http.client.HTTPConnection(target.hostname, target.port, timeout=3)
    try:
        connection.request("GET", (path or target.path) + "?" + urlencode(query, doseq=True),
                           headers={"Host": host or target.netloc})
        response = connection.getresponse()
        return response.status, response.headers, response.read().decode("utf-8")
    finally:
        connection.close()


def _assert_closed(callback):
    with pytest.raises(OSError):
        with socket.create_connection((callback.hostname, callback.port), timeout=0.15):
            pytest.fail("The callback listener remained open")


def test_openrouter_pkce_and_single_use_consumption(login, monkeypatch, capsys):
    login_id, params, target = _begin(login)
    assert login.poll(login_id)["status"] == "pending"
    assert login.poll("unknown")["status"] == "expired"
    with pytest.raises(ValueError):
        login.consume(login_id)
    calls = []

    def exchange(url, *, json, **kwargs):
        calls.append((url, json, kwargs))
        return SimpleNamespace(status_code=200, json=lambda: {"key": "test-private-key"})

    monkeypatch.setattr(provider_login.requests, "post", exchange)
    status, headers, page = _callback(target, {"state": params["state"], "code": "private-code"})
    assert status == 200 and "授权成功" in page
    assert headers["Cache-Control"] == "no-store"
    assert headers["Referrer-Policy"] == "no-referrer"
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    assert len(calls) == 1
    url, payload, options = calls[0]
    assert url == "https://openrouter.ai/api/v1/auth/keys"
    assert options["allow_redirects"] is False
    assert payload["code_challenge_method"] == "S256" and payload["code"] == "private-code"
    verifier = payload["code_verifier"]
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    assert base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii") == params["code_challenge"]
    assert 43 <= len(verifier) <= 128
    _assert_closed(target)
    public = login.poll(login_id)
    assert public["status"] == "ready"
    assert login.consume(login_id) == "test-private-key"
    assert login.poll(login_id)["status"] == "consumed"
    with pytest.raises(ValueError):
        login.consume(login_id)
    output = capsys.readouterr()
    for sensitive in ("test-private-key", "private-code", verifier, params["state"], login_id):
        assert sensitive not in str(public) + page + output.out + output.err


def test_invalid_callbacks_never_exchange_or_end_the_login(login, monkeypatch):
    login_id, params, target = _begin(login)
    calls = []
    monkeypatch.setattr(provider_login.requests, "post", lambda *a, **kw: calls.append(kw))
    valid = {"code": "private-code", "state": params["state"]}
    for query, extra in [
        (valid, {"host": "localhost.invalid"}),
        (valid, {"path": "/callback/not-the-random-path"}),
        ({"code": "private-code"}, {}),
        (dict(valid, state="other"), {}),
        (dict(valid, code=["private-code", "second"]), {}),
        (dict(valid, state=[params["state"]] * 2), {}),
        (dict(valid, code=""), {}),
        (dict(valid, code="line\nbreak"), {}),
        (dict(valid, error="denied"), {}),
    ]:
        status, _, page = _callback(target, query, **extra)
        assert status in {400, 404} and "private-code" not in page
        assert login.poll(login_id)["status"] == "pending"
    assert not calls
    assert _callback(target, {"error": "access_denied"})[0] == 200
    assert login.poll(login_id)["status"] == "cancelled"
    _assert_closed(target)


@pytest.mark.parametrize("failure", ["redirect", "invalid", "timeout", "provider"])
def test_exchange_failure_is_sanitized(login, monkeypatch, failure):
    login_id, params, target = _begin(login)

    def exchange(*_, **kwargs):
        if failure == "timeout":
            raise provider_login.requests.Timeout("private-code")
        return SimpleNamespace(
            status_code={"redirect": 302, "provider": 403}.get(failure, 200),
            json=lambda: {"key": "private-code\ninjected" if failure == "invalid" else "private-code"},
        )

    monkeypatch.setattr(provider_login.requests, "post", exchange)
    _, _, page = _callback(target, {"state": params["state"], "code": "private-code"})
    public = login.poll(login_id)
    assert public["status"] == "error" and "private-code" not in str(public) + page
    with pytest.raises(ValueError):
        login.consume(login_id)
    _assert_closed(target)


def test_cancellation_during_exchange_ignores_late_provider_result(login, monkeypatch):
    login_id, params, target = _begin(login)
    entered, release = threading.Event(), threading.Event()

    def exchange(*_, **kwargs):
        entered.set()
        release.wait(2)
        return SimpleNamespace(status_code=200, json=lambda: {"key": "late-key"})

    monkeypatch.setattr(provider_login.requests, "post", exchange)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(_callback, target, {"state": params["state"], "code": "code"})
        try:
            assert entered.wait(2)
            assert login.poll(login_id)["status"] == "exchanging"
            _assert_closed(target)
            login.cancel(login_id)
            login.cancel(login_id)
            assert login.poll(login_id)["status"] == "cancelled"
            second_id, second_params, second_target = _begin(login)
        finally:
            release.set()
        assert "授权成功" not in future.result(timeout=2)[2]
    assert second_params["code_challenge"] != params["code_challenge"]
    assert second_params["state"] != params["state"]
    assert second_target.path != target.path
    assert login.poll(second_id)["status"] == "pending"
    with pytest.raises(ValueError):
        login.consume(login_id)


def test_replacement_close_and_timer_reclaim_the_listener(login):
    first, _, first_target = _begin(login)
    second, _, second_target = _begin(login)
    _assert_closed(first_target)
    login.cancel(first)
    assert login.poll(second)["status"] == "pending"
    login.close()
    login.close()
    _assert_closed(second_target)
    timed = ProviderLogin(ttl_seconds=1)
    try:
        attempt_id, _, callback = _begin(timed)
        timer = timed._current.timer
        timer.join(timeout=2)
        assert not timer.is_alive()
        _assert_closed(callback)
        assert timed.poll(attempt_id)["status"] == "expired"
    finally:
        timed.close()


def test_unclaimed_key_expires(login, monkeypatch):
    login_id, params, target = _begin(login)
    monkeypatch.setattr(provider_login, "_exchange", lambda *_: "ready-key")
    _callback(target, {"state": params["state"], "code": "code"})
    assert login.poll(login_id)["status"] == "ready"
    monkeypatch.setattr(provider_login, "monotonic", lambda: float("inf"))
    with pytest.raises(ValueError):
        login.consume(login_id)
    assert login.poll(login_id)["status"] == "expired"
    assert not login._current.key
