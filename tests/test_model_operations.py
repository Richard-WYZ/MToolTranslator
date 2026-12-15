"""Stop probes on either side of admission, while waiting for HTTP and before saving."""

from __future__ import annotations

import json
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.routes import settings as routes
from app.services import model_operations as operations
from app.services import model_status, quick_connect, settings
from translation.models import api_client, ollama_client, transport


@pytest.fixture
def client(tmp_path, monkeypatch):
    for name in settings.EDITABLE_ENV_KEYS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(settings, "runtime_env_path", lambda: tmp_path / ".env")
    monkeypatch.setattr(model_status, "runtime_model_status_path", lambda: tmp_path / "status.json")
    monkeypatch.setattr(routes, "benchmark_active", lambda: False)
    app = FastAPI()
    app.include_router(routes.create_router(tasks={}))
    with TestClient(app, base_url="http://127.0.0.1:8411") as http:
        yield http


def stop(http, operation_id):
    return http.post(f"/api/settings/operations/{operation_id}/cancel")


@pytest.mark.parametrize("path,payload", [
    ("connection-test", {"provider": "api", "model": "api:example"}),
    ("models/discover", {"provider": "api"}),
    ("quick-connect", {"preset": "magpie"}),
])
def test_early_and_duplicate_cancellations_prevent_start(client, monkeypatch, path, payload):
    def unexpected(*_args, **_kwargs):
        pytest.fail("A cancelled operation must never reach its provider")

    monkeypatch.setattr(routes, "test_connection", unexpected)
    monkeypatch.setattr(routes, "discover_provider_models", unexpected)
    monkeypatch.setattr(quick_connect, "connect", unexpected)
    assert stop(client, "invalid").status_code == 422
    operation_id = uuid.uuid4().hex
    for _ in range(2):
        assert stop(client, operation_id).json() == {"ok": True, "cancelled": True}
    result = client.post("/api/settings/" + path, json={**payload, "operation_id": operation_id})
    assert result.status_code == 409 and result.json()["detail"] == "操作已停止"
    assert operation_id not in operations._active


def test_completed_operations_are_immutable_and_duplicate_ids_do_not_run(client, monkeypatch):
    calls = []

    def discover(*_):
        calls.append(True)
        return {"ok": True}

    monkeypatch.setattr(routes, "discover_provider_models", discover)
    data = {"provider": "api", "operation_id": uuid.uuid4().hex}
    path = "/api/settings/models/discover"
    assert client.post(path, json=data).status_code == 200
    assert not stop(client, data["operation_id"]).json()["cancelled"]
    assert client.post(path, json=data).status_code == 409
    assert client.post(path, json={"provider": "api"}).status_code == 200
    assert calls == [True, True]


def test_failure_payload_keeps_public_diagnostics(client, monkeypatch):
    def failed(*args, **kwargs):
        error = HTTPException(502, "模型不可用")
        error.test_status = {"http_status": 429, "status": "unavailable"}
        raise error

    monkeypatch.setattr(routes, "test_connection", failed)
    res = client.post("/api/settings/connection-test", json={"provider": "api", "operation_id": uuid.uuid4().hex})
    assert res.status_code == 502
    assert res.json() == {"detail": "模型不可用", "test_status": {"http_status": 429, "status": "unavailable"}}


@pytest.mark.parametrize("kind", ["api", "ollama"])
def test_late_catalog_response_cannot_switch_connection(client, tmp_path, monkeypatch, kind):
    started, release = threading.Event(), threading.Event()
    path = tmp_path / ".env"
    path.write_bytes(b"# retained\n")

    def slow(**kwargs):
        started.set()
        assert release.wait(4)
        return [{"name": "model:4b"}]

    monkeypatch.setattr(api_client if kind == "api" else ollama_client, "discover_models", slow)
    token = uuid.uuid4().hex
    payload = {"preset": "magpie" if kind == "api" else "ollama", "operation_id": token}
    with ThreadPoolExecutor(1) as pool:
        response = pool.submit(client.post, "/api/settings/quick-connect", json=payload)
        try:
            assert started.wait(2)
            assert stop(client, token).json()["cancelled"]
        finally:
            release.set()
    assert response.result().status_code == 409
    assert path.read_bytes() == b"# retained\n"


@pytest.mark.parametrize("late_error", [False, True])
def test_stopped_probe_never_retries_or_saves_late_result(client, monkeypatch, late_error):
    sent, writes = [], []
    started, release = threading.Event(), threading.Event()
    config = {"preset": "magpie", "style": "openai", "base_url": "http://127.0.0.1:3425/v1"}

    def slow(protocol, *args, **kwargs):
        sent.append(protocol)
        started.set()
        assert release.wait(4)
        if late_error:
            raise ValueError("unsupported endpoint")
        return "你好"

    monkeypatch.setattr(api_client, "_api_config", lambda: config)
    monkeypatch.setattr(settings, "third_party_api_config", lambda: config)
    monkeypatch.setattr(api_client, "_translate_with_protocol", slow)
    monkeypatch.setattr(api_client, "_persist_model_protocol", lambda *a: writes.append("protocol"))
    monkeypatch.setattr(settings, "record_model_test", lambda *a, **kw: writes.append("status"))
    token = uuid.uuid4().hex
    body = {"provider": "api", "model": "api:example", "operation_id": token}
    with ThreadPoolExecutor(1) as pool:
        response = pool.submit(client.post, "/api/settings/connection-test", json=body)
        try:
            assert started.wait(2)
            assert stop(client, token).json()["cancelled"]
        finally:
            release.set()
    assert response.result().status_code == 409
    assert len(sent) == 1
    assert writes == []


@pytest.mark.parametrize("respond_with_headers", [True, False])
def test_inflight_request_closes_loopback_socket_on_stop(client, monkeypatch, respond_with_headers):
    """A loopback fixture waits for a disconnect instead of a provider response."""
    started, closed = threading.Event(), threading.Event()
    paths = []

    class Fixture(BaseHTTPRequestHandler):
        def log_message(self, *_):
            return

        def do_GET(self):
            paths.append(self.path)
            if respond_with_headers:
                self.send_response(200)
                self.send_header("Content-Length", "200")
                self.end_headers()
                self.wfile.write(b"{")
                self.wfile.flush()
            self.connection.settimeout(4)
            started.set()
            try:
                if self.connection.recv(1) == b"":
                    closed.set()
            except ConnectionResetError:
                closed.set()

    with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
        worker = threading.Thread(target=server.serve_forever, args=(.01,), daemon=True)
        worker.start()
        try:
            config = {"preset": "lmstudio", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}
            monkeypatch.setattr(api_client, "_api_config", lambda: config)
            token = uuid.uuid4().hex
            with ThreadPoolExecutor(1) as pool:
                response = pool.submit(client.post, "/api/settings/models/discover",
                                       json={"provider": "api", "operation_id": token})
                assert started.wait(3)
                assert stop(client, token).json()["cancelled"]
                assert closed.wait(2), "the active HTTP connection should be released promptly"
                assert response.result(timeout=2).status_code == 409
        finally:
            server.shutdown()
            worker.join(timeout=1)
    assert paths == ["/v1/models"]


def test_completed_commit_wins_a_late_cancel():
    operation_id = uuid.uuid4().hex
    with operations.operation_scope(operation_id):
        with operations.operation_commit(terminal=True):
            pass
        assert not operations.cancel_operation(operation_id)
        operations.check_cancelled()


@pytest.mark.parametrize("status", [200, 429])
def test_interruptible_probe_matches_the_normal_post_and_persists_diagnostics(client, monkeypatch, tmp_path, status):
    received = []

    class Fixture(BaseHTTPRequestHandler):
        def log_message(self, *_):
            return

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received.append((self.path, self.headers.get("Authorization"), payload["model"]))
            message = ({"choices": [{"message": {"content": "你好"}}]} if status == 200
                       else {"error": {"type": "rate_limit_error", "message": "no credits remaining"}})
            body = json.dumps(message, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
        worker = threading.Thread(target=server.serve_forever, args=(.01,), daemon=True)
        worker.start()
        try:
            config = {"preset": "magpie", "base_url": f"http://127.0.0.1:{server.server_port}/v1",
                      "models": ["test-model"], "style": "openai", "protocol_mode": "auto"}
            monkeypatch.setattr(api_client, "_api_config", lambda: config)
            monkeypatch.setattr(settings, "third_party_api_config", lambda: config)
            monkeypatch.setattr(model_status, "third_party_api_config", lambda: config)
            token = uuid.uuid4().hex
            res = client.post("/api/settings/connection-test", json={
                "provider": "api", "model": "api:test-model", "operation_id": token,
            })
        finally:
            server.shutdown()
            worker.join(timeout=1)
    assert received == [("/v1/chat/completions", "Bearer magpie-mtooltranslator", "test-model")]
    assert res.status_code == (200 if status == 200 else 502)
    data = res.json()["test_status"]
    assert data["status"] == ("available" if status == 200 else "unavailable")
    if status == 429:
        assert data["http_status"] == 429 and data["reason_code"] == "quota_exhausted"
    assert not stop(client, token).json()["cancelled"]
    assert (tmp_path / "status.json").exists()


def test_cancelled_ollama_refresh_does_not_invalidate_the_shared_cache(monkeypatch):
    from translation.models.catalog_cache import CatalogCache

    cache = CatalogCache()
    monkeypatch.setattr(ollama_client, "_MODEL_CATALOG", cache)
    host = "http://127.0.0.1:11434"
    monkeypatch.setattr(ollama_client, "_host", lambda: host)
    before = [{"name": "retained:4b"}]
    cache.get(host, lambda: before)
    token = uuid.uuid4().hex

    def interrupted(*_):
        operations.cancel_operation(token)
        operations.check_cancelled()

    monkeypatch.setattr(ollama_client, "_discover_models", interrupted)
    with pytest.raises(operations.OperationCancelled), operations.operation_scope(token):
        ollama_client.list_models(refresh=True)
    assert ollama_client.model_catalog_snapshot()["models"] == before
    assert ollama_client.model_catalog_snapshot()["available"]


def test_earlier_cancel_is_isolated_from_another_request():
    first, second = uuid.uuid4().hex, uuid.uuid4().hex
    with pytest.raises(operations.OperationCancelled):
        with operations.operation_scope(first):
            operations.cancel_operation(first)
            with operations.operation_scope(second):
                operations.check_cancelled()
                assert transport.is_cancellable()
            operations.check_cancelled()
    assert not transport.is_cancellable()
    operations.check_cancelled()


def test_multimodal_catalog_does_not_pick_a_video_only_light_model(monkeypatch, tmp_path):
    raw = [
        {"id": "group/light", "modalities": {"output": ["video"]}},
        {"id": "normal", "output_modalities": ["text", "image"]},
        {"id": "chat-mini"},
    ]
    response = requests.Response()
    response.status_code = 200
    response._content = json.dumps({"data": raw}).encode()
    response.headers["Content-Type"] = "application/json"
    monkeypatch.setattr(api_client, "transport_request", lambda *a, **kw: response)
    for name in settings.EDITABLE_ENV_KEYS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(settings, "runtime_env_path", lambda: tmp_path / ".env")
    monkeypatch.setattr(quick_connect, "_existing_profile", lambda *_: {
        "models": ["prior-only", "normal"], "non_text_outputs": {"prior-only": ["audio"], "normal": ["video"]},
    })
    saved = []
    monkeypatch.setattr(settings, "save_settings", lambda payload, _: saved.append(payload) or {"ok": True})
    result = quick_connect.connect("magpie", {})
    assert result["default_model"] == "api:chat-mini"
    assert saved[0].api_non_text_outputs == {"group/light": ["video"], "prior-only": ["audio"]}
    response._content = json.dumps({"data": raw[:1]}).encode()
    with pytest.raises(HTTPException, match="非文本"):
        quick_connect.connect("magpie", {})
    assert len(saved) == 1


@pytest.mark.parametrize("message", ["You have no credits remaining", "credit_balance_exhausted"])
def test_spent_credit_429_does_not_trigger_automatic_retry(message):
    response = requests.Response()
    response.status_code = 429
    error = api_client.APIRequestError("quota", response=response, body=message)
    assert error.quota_exhausted and not error.retryable
