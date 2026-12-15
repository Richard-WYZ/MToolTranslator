"""Offline tests for quick setup, manual models and the browser-login handoff."""

import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.routes import connections
from app.services import model_status, quick_connect, runtime_profiles, settings
from translation import settings as config
from translation.config import third_party_api_config
from translation.models import api_client, ollama_client

BASE = "http://127.0.0.1:8111"
ROUTE = "/api/settings/quick-connect"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    for name in settings.EDITABLE_ENV_KEYS:
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / ".env"
    monkeypatch.setattr(settings, "runtime_env_path", lambda: path)
    monkeypatch.setattr(model_status, "runtime_model_status_path", lambda: tmp_path / "status.json")
    config.reload_settings_from_env(path)
    tasks = {}
    app = FastAPI()
    app.include_router(connections.create_router(lambda: tasks, lambda: None))
    with TestClient(app, base_url=BASE) as client:
        yield client, path, tasks
    config.reload_settings_from_env()


def test_quick_magpie_is_keyless_and_keeps_separate_provider_credentials(client, monkeypatch):
    http, path, _ = client
    first = http.post(ROUTE, json={"preset": "openai", "base_url": "https://provider.invalid/v1/chat/completions",
                                    "model": "example:free", "api_key": "private-test"})
    assert first.status_code == 200, first.text
    prior = first.json()["settings"]
    assert "private-test" not in first.text and prior["api"]["base_url"] == "https://provider.invalid/v1"
    assert prior["default_model"] == "api:example:free"

    def magpie(*, config, timeout):
        assert config["api_key"] == "" and config["base_url"] == "http://127.0.0.1:3425/v1"
        return [{"name": "provider-a/large"}, {"name": "group/light"}, {"name": "group/light"}]

    monkeypatch.setattr(api_client, "discover_models", magpie)
    connected = http.post(ROUTE, json={"preset": "magpie"})
    assert connected.status_code == 200, connected.text
    assert "private-test" not in connected.text and connected.json()["model_count"] == 2
    assert connected.json()["default_model"] == "api:group/light"
    assert runtime_profiles.api_configuration_status()["configured"]
    assert not third_party_api_config()["api_key"]
    restored = settings.activate_api_profile(prior["active_api_profile"], {})
    assert restored["settings"]["default_model"] == "api:example:free"
    assert third_party_api_config()["api_key"] == "private-test"


@pytest.mark.parametrize("preset, address", [
    ("magpie", "https://remote.invalid/v1"), ("lmstudio", "http://127.0.0.1.example/v1"),
    ("local_openai", "http://user:password@127.0.0.1/v1"), ("openai", "https://example.invalid/v1"),
])
def test_untrusted_setup_never_sends_a_saved_key(client, monkeypatch, preset, address):
    http, path, _ = client
    monkeypatch.setattr(api_client, "discover_models", lambda **kwargs: pytest.fail("unexpected discovery"))
    assert http.post(ROUTE, json={"preset": preset, "base_url": address}).status_code == 400
    assert not path.exists()


def test_failure_active_task_empty_list_and_foreign_origin_keep_configuration(client, monkeypatch):
    http, path, tasks = client
    path.write_text("# user configuration\n", encoding="utf-8")
    expected = path.read_bytes()
    assert http.post(ROUTE, json={"preset": "lmstudio"}, headers={"origin": "https://remote.invalid"}).status_code == 403
    monkeypatch.setattr(api_client, "discover_models", lambda **kw: [])
    assert http.post(ROUTE, json={"preset": "lmstudio"}).status_code == 502
    monkeypatch.setattr(api_client, "discover_models", lambda **kw: ["text-embedding", "whisper-1"])
    assert http.post(ROUTE, json={"preset": "lmstudio"}).status_code == 400

    def failed(**kw):
        raise RuntimeError("private-test-key")

    monkeypatch.setattr(api_client, "discover_models", failed)
    response = http.post(ROUTE, json={"preset": "deepseek", "api_key": "private-test-key"})
    assert response.status_code == 502 and "private-test-key" not in response.text

    def concurrent(**kw):
        tasks["translating"] = SimpleNamespace(status="running")
        return ["chat"]

    monkeypatch.setattr(api_client, "discover_models", concurrent)
    assert http.post(ROUTE, json={"preset": "lmstudio"}).status_code == 409
    assert path.read_bytes() == expected


def test_ollama_and_lmstudio_preserve_tag_and_endpoint(client, monkeypatch):
    http, _, _ = client
    monkeypatch.setattr(ollama_client, "discover_models", lambda **kw: [{"name": "text-embed"}, {"name": "qwen3:4b"}])
    result = http.post(ROUTE, json={"preset": "ollama", "base_url": "http://localhost:11434/api/tags"})
    assert result.status_code == 200
    assert result.json()["settings"]["ollama"]["host"] == "http://localhost:11434"
    assert result.json()["default_model"] == "ollama:qwen3:4b"
    monkeypatch.setattr(api_client, "discover_models", lambda **kw: pytest.fail("explicit model skips catalog"))
    result = http.post(ROUTE, json={"preset": "lmstudio", "base_url": "http://localhost:1234", "model": "test-q4"})
    assert result.status_code == 200
    assert result.json()["settings"]["api"]["base_url"] == "http://localhost:1234/v1"
    assert runtime_profiles.api_configuration_status()["configured"]


def test_new_key_for_same_endpoint_preserves_previous_account(client):
    http, _, _ = client
    shared = {"preset": "deepseek", "model": "example"}
    first = http.post(ROUTE, json={**shared, "api_key": "private-one"}).json()["settings"]
    second = http.post(ROUTE, json={**shared, "api_key": "private-two"}).json()["settings"]
    assert first["active_api_profile"] != second["active_api_profile"]
    assert "private-" not in json.dumps(second)
    settings.activate_api_profile(first["active_api_profile"], {})
    assert third_party_api_config()["api_key"] == "private-one"


def test_manual_ollama_id_survives_a_restart_and_absent_tags(client, monkeypatch):
    from translation.models.router import list_models

    http, path, _ = client
    result = http.post(ROUTE, json={"preset": "ollama", "model": "model:cloud"})
    assert result.status_code == 200
    config.reload_settings_from_env(path)
    monkeypatch.setattr(ollama_client, "list_models", lambda **kw: [])
    offered = list_models(discover_local=True)
    assert [item["name"] for item in offered if item.get("manual")] == ["ollama:model:cloud"]
    assert settings.public_settings()["default_model"] == "ollama:model:cloud"
    result = http.post(ROUTE, json={"preset": "ollama", "base_url": "http://127.0.0.1:9999", "model": "test:v2"})
    assert result.json()["settings"]["ollama"]["manual_models"] == ["test:v2"]


def test_pasted_protocol_and_address_change_require_explicit_secret(client):
    http, path, _ = client
    response = http.post(ROUTE, json={"preset": "openai", "base_url": "https://example.invalid/v1/messages",
                                      "model": "custom", "api_key": "secret-a"})
    assert response.status_code == 200
    profile = response.json()["settings"]
    assert profile["api"]["style"] == "anthropic"
    assert profile["api"]["base_url"] == "https://example.invalid/v1"
    before = path.read_bytes()
    with pytest.raises(HTTPException) as error:
        settings.save_settings(quick_connect.SettingsUpdateRequest(
            provider="api", default_model="api:custom", api_models=["custom"], api_style="anthropic",
            api_profile_id=profile["active_api_profile"], api_base_url="https://unrelated.invalid",
        ), {})
    assert error.value.status_code == 409
    assert path.read_bytes() == before


def test_login_handoff_is_single_use_and_issuer_bound(client, monkeypatch):
    _, path, _ = client
    ticket = "one-time-handoff-" + "x" * 16
    consumed = []
    calls = []

    class Login:
        def start(self):
            return {"login_id": ticket, "url": "https://openrouter.ai/auth", "expires_in": 300}

        def poll(self, login_id):
            return {"status": "ready"}

        def consume(self, login_id):
            if login_id != ticket or consumed:
                raise ValueError()
            consumed.append(login_id)
            return "synthetic-private-key"

        def close(self):
            calls.append("close")

    def discover(*, config, timeout):
        assert config["base_url"] == "https://openrouter.ai/api/v1"
        assert config["api_key"] == "synthetic-private-key"
        return [{"name": "vendor/fast:free"}]

    monkeypatch.setattr(api_client, "discover_models", discover)
    app = FastAPI()
    app.include_router(connections.create_router(lambda: {}, lambda: None, login=Login()))
    route = "/api/settings/login/"
    with TestClient(app, base_url=BASE) as http:
        assert http.post(route + "start", json={}).json()["login_id"] == ticket
        data = {"login_id": ticket, "base_url": "https://never-used.invalid"}
        assert http.post(route + "status", json=data).json()["status"] == "ready"
        response = http.post(route + "finish", json=data)
        assert response.status_code == 200 and response.json()["default_model"] == "api:vendor/fast:free"
        assert "synthetic-private-key" not in json.dumps(response.json())
        assert http.post(route + "finish", json=data).status_code == 409
        assert path.exists()
    assert "close" in calls
