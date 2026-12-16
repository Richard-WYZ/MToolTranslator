from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator

from translation.config import default_model, disabled_models, model_provider, ollama_host, ollama_manual_models, third_party_api_config
from translation.models import api_client, ollama_client
from translation.models.providers import allow_keyless_api


API_PREFIX = "api:"
OLLAMA_PREFIX = "ollama:"
_legacy_output_catalog: dict[tuple[str, str], dict[str, list[str]]] = {}


def configured_non_text_outputs(*, inspect_local: bool = False, refresh: bool = False) -> dict[str, list[str]]:
    """Read explicit output metadata, backfilling older local Magpie profiles in memory."""
    cfg = third_party_api_config()
    if "non_text_outputs" in cfg:
        return dict(cfg["non_text_outputs"])
    url = str(cfg.get("base_url") or "")
    if cfg.get("preset") != "magpie" or not allow_keyless_api("magpie", url):
        return {}
    key = (str(cfg.get("profile_id") or ""), url)
    if inspect_local and (refresh or key not in _legacy_output_catalog):
        try:
            # The local catalog accepts the app identifier. No stored credential,
            # external service or inference request is needed for this upgrade.
            rows = api_client.discover_models(timeout=2, config={"preset": "magpie", "base_url": url, "style": "openai"})
            _legacy_output_catalog[key] = {
                str(row["name"]).removeprefix(API_PREFIX): row["non_text_outputs"]
                for row in rows if row.get("non_text_outputs")
            }
        except (OSError, RuntimeError, ValueError):
            pass
    return dict(_legacy_output_catalog.get(key, {}))


def _provider_for_model(model: str | None) -> str:
    model = model or ""
    if model.startswith(API_PREFIX):
        return "api"
    if model.startswith(OLLAMA_PREFIX):
        return "ollama"
    return model_provider()


def _clean_model(model: str | None) -> str:
    model = model or default_model()
    if model.startswith(API_PREFIX):
        return model[len(API_PREFIX):]
    if model.startswith(OLLAMA_PREFIX):
        return model[len(OLLAMA_PREFIX):]
    return model


def model_configuration(model: str | None = None) -> dict[str, Any]:
    provider = _provider_for_model(model)
    clean_model = _clean_model(model)
    cfg = {"provider": provider, "model": clean_model}
    if provider == "api":
        api_cfg = third_party_api_config()
        cfg["base_url"] = api_cfg.get("base_url", "")
        cfg["api_key_env"] = api_cfg.get("api_key_env", "THIRD_PARTY_API_KEY")
        cfg["api_style"] = api_cfg.get("style", "openai")
        cfg["api_preset"] = api_cfg.get("preset", "")
        cfg["api_profile_id"] = api_cfg.get("profile_id", "")
        cfg["disable_thinking"] = bool(api_cfg.get("disable_thinking", True))
        cfg["model_protocols"] = dict(api_cfg.get("model_protocols") or {})
        cfg["api_protocol_mode"] = str(api_cfg.get("protocol_mode") or "legacy")
        cfg["model_endpoints"] = dict(api_cfg.get("model_endpoints") or {})
    elif provider == "ollama":
        cfg["base_url"] = ollama_host().rstrip("/")
    return cfg


def connection_identity(model: str) -> dict[str, str]:
    """Identify the destination of a resumable request, excluding secrets and model catalogs."""
    if not model.startswith((API_PREFIX, OLLAMA_PREFIX)):
        return {}
    config = model_configuration(model)
    return {key: str(config.get(key) or "").rstrip("/") for key in ("provider", "base_url", "api_profile_id")}


def connection_changed(model: str, saved: dict[str, Any]) -> bool:
    current = connection_identity(model)
    return any(key in saved and str(saved[key] or "").rstrip("/") != value for key, value in current.items())


def list_models(
    *, include_disabled: bool = False, discover_local: bool = True, refresh_local: bool = False,
) -> list[dict[str, Any]]:
    models: list[dict[str, Any]] = []
    local_host = ollama_host().rstrip("/")
    local_models = []
    try:
        if discover_local:
            local_models = ollama_client.list_models(refresh=True) if refresh_local else ollama_client.list_models()
        else:
            cached = ollama_client.model_catalog_snapshot()
            local_models = cached["models"] if cached["available"] else []
    except Exception:
        pass
    if ollama_host().rstrip("/") != local_host:
        # A settings autosave can switch hosts during a slow discovery.
        # The old server's result must not describe the newly selected one.
        current = ollama_client.model_catalog_snapshot()
        local_models = current["models"] if current["available"] else []
    disabled_ollama = set(disabled_models("ollama"))
    seen = {str(item.get("name", "")).removeprefix(OLLAMA_PREFIX) for item in local_models}
    local_models = list(local_models) + [
        {"name": name, "manual": True} for name in ollama_manual_models() if name and name not in seen
    ]
    for item in local_models:
        local_item = dict(item)
        raw_name = str(local_item.get("name", ""))
        name = raw_name[len(OLLAMA_PREFIX):] if raw_name.startswith(OLLAMA_PREFIX) else raw_name
        local_item["name"] = OLLAMA_PREFIX + name if name else ""
        local_item["provider"] = "ollama"
        local_item["enabled"] = name not in disabled_ollama
        if include_disabled or local_item["enabled"]:
            models.append(local_item)
    disabled_api = set(disabled_models("api")) | set(configured_non_text_outputs(
        inspect_local=discover_local, refresh=refresh_local,
    ))
    for item in api_client.list_models():
        raw_name = str(item.get("name", ""))
        name = raw_name[len(API_PREFIX):] if raw_name.startswith(API_PREFIX) else raw_name
        if name:
            item = dict(item)
            item["name"] = API_PREFIX + name
        item["provider"] = "api"
        item["enabled"] = name not in disabled_api
        if include_disabled or item["enabled"]:
            models.append(item)
    return models


_ALLOWED_MODELS: ContextVar[frozenset[str] | None] = ContextVar("translation_models", default=None)


def route_models(primary: str, config: dict[str, Any]) -> frozenset[str]:
    """Pin the permitted destinations of an explicitly selected profile."""
    selected = {primary}
    if config.get("api_model_routing_enabled"):
        selected.update([config.get("api_fast_model"), config.get("api_quality_model")])
    if config.get("api_sensitive_routing_enabled"):
        selected.update([config.get("api_sensitive_model"), config.get("api_sensitive_fallback_model")])
    return frozenset(str(name) for name in selected if name)


@contextmanager
def selected_profile(primary: str, config: dict[str, Any] | None) -> Iterator[None]:
    """Copied into worker threads alongside the budget and transport scope."""
    allowed = route_models(primary, config) if config is not None else None
    token = _ALLOWED_MODELS.set(allowed)
    try:
        yield
    finally:
        _ALLOWED_MODELS.reset(token)


def _dispatch(model: str, client: Any, text: str, **kwargs) -> str:
    selected = _ALLOWED_MODELS.get()
    if selected is None:
        return client.translate_once(_clean_model(model), text, **kwargs)
    from translation.batching.interruption import check_service, interrupt
    from translation.models.transport import ModelConfigurationError

    check_service()
    try:
        if model not in selected:
            raise ModelConfigurationError("本次任务未启用该附加模型")
        return client.translate_once(_clean_model(model), text, **kwargs)
    except Exception as exc:
        # Legacy single-line retries may swallow a provider error. Remember
        # the pause here before any fallback can make another physical call.
        interrupt(exc)
        raise


def translate_once(
    model: str,
    text: str,
    system_prompt: str = "",
    terminology: Any = None,
    timeout: int = 60,
    options: dict[str, Any] | None = None,
    think: Any = None,
    response_format: Any = None,
    protocol_override: str | None = None,
    probe_all_protocols: bool = False,
) -> str:
    provider = _provider_for_model(model)
    client = api_client if provider == "api" else ollama_client
    return _dispatch(
        model, client, text,
        system_prompt=system_prompt,
        terminology=terminology,
        timeout=timeout,
        options=options,
        think=think,
        response_format=response_format,
        **({
            "protocol_override": protocol_override,
            "probe_all_protocols": probe_all_protocols,
        } if provider == "api" else {}),
    )


def translate(
    model: str,
    text: str,
    system_prompt: str = "",
    terminology: Any = None,
    timeout: int = 60,
    options: dict[str, Any] | None = None,
    think: Any = None,
    response_format: Any = None,
) -> str:
    """Dispatch one physical model request.

    Retry and fallback policy belongs to ``translation.quality.retry``.  The
    old client-level ``translate`` methods may retain their legacy retry
    behavior for direct callers, but the canonical router path uses the
    single-request entry point so one quality budget maps to one request.
    """
    provider = _provider_for_model(model)
    client = api_client if provider == "api" else ollama_client
    return _dispatch(
        model, client, text,
        system_prompt=system_prompt,
        terminology=terminology,
        timeout=timeout,
        options=options,
        think=think,
        response_format=response_format,
    )


def get_system_prompts() -> dict[str, str]:
    return ollama_client.get_system_prompts()


__all__ = [
    "API_PREFIX",
    "OLLAMA_PREFIX",
    "get_system_prompts",
    "list_models",
    "model_configuration",
    "translate",
    "translate_once",
]
