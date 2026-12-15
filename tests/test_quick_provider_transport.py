"""Only loopback profiles may omit a private API key. All HTTP calls are simulated."""

from __future__ import annotations

import pytest
import requests

from translation.models import api_client, ollama_client, providers, transport


class Response:
    def __init__(self, payload, status=200, body=""):
        self.payload = payload
        self.status_code = status
        self.text = body
        self.headers = {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)

    def json(self):
        return self.payload


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    for key in ("THIRD_PARTY_API_BASE_URL", "THIRD_PARTY_API_KEY", "THIRD_PARTY_API_STYLE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(api_client, "_persist_model_protocol", lambda *_: None)
    from app.services import model_status
    monkeypatch.setattr(model_status, "model_protocol", lambda _: "")


@pytest.mark.parametrize(("raw", "base"), [
    (" https://example.test/a/b/v1/chat/completions/ ", "https://example.test/a/b/v1"),
    ("https://example.test/v1beta/openai/models", "https://example.test/v1beta/openai"),
    ("https://proxy.example/messages/", "https://proxy.example"),
    ("http://[::1]:1234/v1/Responses", "http://[::1]:1234/v1"),
    ("https://example.test/api/paas/v4/", "https://example.test/api/paas/v4"),
    ("https://models", "https://models"),
    ("https://example.test/models/user-descriptions", "https://example.test/models/user-descriptions"),
])
def test_normalize_pasted_operation_preserves_prefix(raw, base):
    assert providers.normalize_api_base_url(raw) == base


@pytest.mark.parametrize("url", [
    "http://localhost:1234/v1", "https://LOCALHOST", "http://127.0.0.1",
    "http://127.0.0.42:8080/llm/v1", "https://[::1]:1234/v1",
])
def test_only_local_presets_allow_keyless_access_to_loopback(url):
    for preset in ("magpie", "lmstudio", "local_openai"):
        assert providers.allow_keyless_api(preset, url)
    for preset in ("openai", "openai_official", "ollama_cloud", "openrouter", "", "invalid"):
        assert not providers.allow_keyless_api(preset, url)


@pytest.mark.parametrize("url", [
    "", "localhost:1234", "file://localhost/models", "https://localhost.example.test/v1",
    "http://127.0.0.1.example.test", "http://192.168.0.10:1234/v1", "http://127.0.0.1:0/v1",
    "http://user@localhost/v1", "http://localhost@invalid.test/v1", "http://[::1]suffix:80",
    "http://127.0.0.1:80000", "http://127.1", "http://[::ffff:127.0.0.1]/v1",
    "http://localhost:80/?model=1", "http://[::1", "http://localhost/#secret",
    "http://loc\talhost:80", "http://user:pass@localhost/v1", "http://localhost\\other/v1",
])
def test_untrusted_addresses_still_require_credentials(url):
    assert not providers.allow_keyless_api("lmstudio", url)


@pytest.mark.parametrize(("preset", "address", "expected_auth"), [
    ("lmstudio", "http://127.0.0.1:1234/v1", None),
    ("magpie", "http://127.0.0.1:3425/v1", "Bearer magpie-mtooltranslator"),
    ("local_openai", "http://127.0.0.1:8080/v1", None),
])
def test_local_discovery_and_inference_only_use_selected_connection(monkeypatch, preset, address, expected_auth):
    calls = []

    def fake_request(provider, method, url, **kwargs):
        calls.append((method, url, kwargs["headers"]))
        if method == "get":
            return Response({"data": [{"id": "demo"}, {"id": "demo"}]})
        return Response({"choices": [{"message": {"content": "早上好。"}}]})

    cfg = {**providers.provider_preset(preset), "preset": preset, "protocol_mode": "auto", "api_key": ""}
    monkeypatch.setattr(api_client, "_api_config", lambda: cfg)
    monkeypatch.setattr(api_client, "transport_request", fake_request)
    monkeypatch.setenv("THIRD_PARTY_API_KEY", "old-private-token")
    assert api_client.discover_models() == [{"name": "demo", "provider": "api"}]
    assert api_client.translate_once("demo", "おはよう。") == "早上好。"
    assert [(kind, endpoint) for kind, endpoint, _ in calls] == [
        ("get", address + "/models"), ("post", address + "/chat/completions"),
    ]
    for _, _, headers in calls:
        assert headers.get("Authorization") == expected_auth
        assert "x-api-key" not in headers


def test_explicit_discovery_cannot_use_environment_or_active_credentials(monkeypatch):
    calls = []
    monkeypatch.setenv("THIRD_PARTY_API_KEY", "old-token")
    monkeypatch.setenv("THIRD_PARTY_API_BASE_URL", "https://unused.invalid/v1")
    monkeypatch.setenv("THIRD_PARTY_API_STYLE", "anthropic")
    monkeypatch.setattr(api_client, "_api_config", lambda: pytest.fail("read the active profile"))
    monkeypatch.setattr(api_client, "transport_request", lambda *args, **kw: (
        calls.append((args, kw)) or Response({"data": [{"id": "models/demo"}]})
    ))
    with pytest.raises(transport.ModelConfigurationError):
        api_client.discover_models(config={"preset": "magpie", "base_url": "https://elsewhere.invalid/v1"})
    assert not calls
    assert api_client.discover_models(5, config={"preset": "gemini", "api_key": "new"}) == [
        {"name": "demo", "provider": "api"},
    ]
    args, kwargs = calls[0]
    assert args[2] == "https://generativelanguage.googleapis.com/v1beta/openai/models"
    assert kwargs["headers"] == {"Authorization": "Bearer new"}
    assert kwargs["allow_redirects"] is False and kwargs["timeout"] == (5, 5)


def test_explicit_discovery_respects_lm_studio_optional_token_and_claude_headers(monkeypatch):
    calls = []
    monkeypatch.setattr(api_client, "transport_request", lambda *args, **kw: (
        calls.append((args[2], kw["headers"])) or Response(["demo"])
    ))
    api_client.discover_models(config={"preset": "lmstudio", "api_key": "configured"})
    api_client.discover_models(config={"preset": "anthropic_official", "api_key": "selected"})
    assert calls == [
        ("http://127.0.0.1:1234/v1/models", {"Authorization": "Bearer configured"}),
        ("https://api.anthropic.com/v1/models", {"x-api-key": "selected", "anthropic-version": "2023-06-01"}),
    ]


def test_ollama_discovery_uses_only_given_host_and_preserves_active_cache(monkeypatch):
    calls = []
    before = ollama_client.model_catalog_snapshot()

    def request(provider, method, url, **kwargs):
        calls.append((provider, method, url, kwargs["allow_redirects"]))
        return Response({"models": [
            {"model": "qwen:4b"}, {"name": "qwen:4b"}, {"name": "embedding:tiny"}, None,
            {"name": "demo:cloud", "details": {"size": "small"}},
        ]})

    monkeypatch.setattr(ollama_client, "transport_request", request)
    assert ollama_client.discover_models("http://localhost:11434/") == [
        {"model": "qwen:4b", "name": "qwen:4b"}, {"name": "demo:cloud", "details": {"size": "small"}},
    ]
    assert calls == [("ollama", "get", "http://localhost:11434/api/tags", False)]
    assert before == ollama_client.model_catalog_snapshot()


def test_ollama_uses_native_options_and_reports_generation_tokens(monkeypatch):
    from translation.usage import UsageTracker, use_tracker

    calls = []
    monkeypatch.setattr(ollama_client, "ollama_host", lambda: "http://localhost:11434/")
    monkeypatch.setattr(ollama_client, "transport_request", lambda *args, **kw: (
        calls.append((args, kw)) or Response({"response": "你好", "prompt_eval_count": 5, "eval_count": 2})
    ))
    tracker = UsageTracker()
    options = {"num_predict": 100, "temperature": 0, "compact_json_protocol": True}
    with use_tracker(tracker):
        assert ollama_client.translate_once("demo", "こんにちは", options=options) == "你好"
    assert calls[0][0] == ("ollama", "post", "http://localhost:11434/api/generate")
    assert calls[0][1]["json"]["options"] == {"num_predict": 100, "temperature": 0}
    assert options["compact_json_protocol"]
    assert tracker.snapshot()["total_tokens"] == 7


def test_loopback_transport_stays_local_without_inheriting_system_credentials(monkeypatch):
    captured = []
    monkeypatch.setattr(transport.requests, "get", lambda *a, **kw: captured.append(kw))
    transport.request("api", "get", "http://localhost:3425/v1/models")
    assert captured[0]["proxies"] == {"http": "", "https": "", "all": ""}
    assert captured[0]["allow_redirects"] is False
    assert callable(captured[0]["auth"])


@pytest.mark.parametrize("status", [307, 401])
def test_provider_diagnostics_keep_keys_private_and_fail_closed(monkeypatch, status):
    monkeypatch.setattr(api_client, "transport_request", lambda *a, **kw: Response({}, status, "bad private-token"))
    with pytest.raises((transport.ModelConfigurationError, api_client.APIRequestError)) as caught:
        api_client.discover_models(config={"preset": "openrouter", "api_key": "private-token"})
    assert "private-token" not in str(caught.value)


@pytest.mark.parametrize(("preset", "model", "extra"), [
    ("deepseek", "deepseek-v4-flash", {"thinking": {"type": "disabled"}}),
    ("gemini", "gemini-2.5-flash", {"reasoning_effort": "none"}),
    ("gemini", "gemini-3-flash", {"reasoning_effort": "low"}),
    ("dashscope", "qwen3.5-flash", {"enable_thinking": False}),
    ("siliconflow", "Qwen/Qwen3-8B", {"enable_thinking": False}),
    ("zhipu", "glm-4.6", {"thinking": {"type": "disabled"}}),
    ("lmstudio", "Qwen/Qwen3-8B", {}),
    ("openrouter", "google/gemini-3-flash", {}),
    ("ollama_cloud", "gemma3:4b", {}),
    ("moonshot", "kimi-k2.5", {}),
])
def test_chat_preset_parameters_stay_scoped_to_the_selected_provider(monkeypatch, preset, model, extra):
    cfg = {**providers.provider_preset(preset), "preset": preset, "protocol_mode": "auto", "api_key": "demo"}
    calls = []
    response = Response({"choices": [{"message": {"content": [
        {"type": "reasoning", "text": "skip"}, {"type": "text", "text": "你好"},
    ]}}]})
    monkeypatch.setattr(api_client, "_api_config", lambda: cfg)
    monkeypatch.setattr(api_client, "transport_request", lambda *a, **kw: calls.append((a, kw)) or response)
    assert api_client.translate_once(model, "こんにちは", options={"temperature": 0}) == "你好"
    args, kwargs = calls[0]
    assert args[2] == cfg["base_url"] + "/chat/completions"
    assert kwargs["allow_redirects"] is False
    payload = kwargs["json"]
    assert {k: payload[k] for k in ("thinking", "enable_thinking", "reasoning_effort") if k in payload} == extra
    assert ("temperature" in payload) == (preset != "moonshot")


@pytest.mark.parametrize("preset", ["openai_official", "anthropic_official"])
def test_native_provider_wire_format(monkeypatch, preset):
    cfg = {**providers.provider_preset(preset), "preset": preset, "protocol_mode": "auto", "api_key": "demo"}
    monkeypatch.setattr(api_client, "_api_config", lambda: cfg)
    calls = []
    response = Response({"output_text": "你好", "content": [{"type": "text", "text": "你好"}]})
    monkeypatch.setattr(api_client, "transport_request", lambda *a, **kw: calls.append((a, kw)) or response)
    assert api_client.translate_once("demo", "こんにちは", options={"temperature": 0, "top_p": 1}) == "你好"
    assert len(calls) == 1
    args, kwargs = calls[0]
    if preset == "openai_official":
        assert args[2] == "https://api.openai.com/v1/responses"
        assert kwargs["json"]["store"] is False
        assert kwargs["json"]["input"] == "こんにちは"
    else:
        assert args[2] == "https://api.anthropic.com/v1/messages"
        assert "temperature" not in kwargs["json"] and "top_p" not in kwargs["json"]
        assert kwargs["headers"]["x-api-key"] == "demo"
        assert "Authorization" not in kwargs["headers"]


def test_immutable_private_connection_preserves_only_its_own_headers(monkeypatch):
    # Inspect the fully prepared requests, including session defaults. No I/O.
    captured = []

    def capture(session, url, **kwargs):
        request = session.prepare_request(
            requests.Request("GET", url, headers=kwargs["headers"], auth=kwargs["auth"]),
        )
        settings = session.merge_environment_settings(url, kwargs["proxies"], None, None, None)
        captured.append((dict(request.headers), {**kwargs, **settings}))
        return Response({"data": [{"id": "demo"}]})

    monkeypatch.setattr(requests.Session, "get", capture)
    monkeypatch.setattr(requests.sessions, "get_netrc_auth", lambda *_: pytest.fail("unexpected auth lookup"))
    monkeypatch.setenv("HTTP_PROXY", "http://unused.invalid:8888")
    monkeypatch.setenv("ALL_PROXY", "http://unused.invalid:8888")
    with transport.connection_scope():
        api_client.discover_models(config={"preset": "magpie"})
        api_client.discover_models(config={"preset": "lmstudio"})
    assert captured[0][0]["Authorization"] == "Bearer magpie-mtooltranslator"
    assert "Authorization" not in captured[1][0]
    for _, options in captured:
        assert options["allow_redirects"] is False
        assert not requests.utils.select_proxy("http://127.0.0.1/v1/models", options["proxies"])
