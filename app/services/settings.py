from __future__ import annotations

import json
import os
import tempfile
import time
import re
import threading
from functools import wraps
from pathlib import Path
from typing import Any, MutableMapping
from urllib.parse import urlparse

from fastapi import HTTPException

from app.services.model_status import public_model_statuses, record_model_test
from app.services.model_diagnostics import analyze_error
from app.services.model_operations import check_cancelled, operation_commit
from common.config_paths import runtime_env_path
from translation import settings as translation_settings
from translation.endpoint_types import normalize_output_map
from translation.models.router import configured_non_text_outputs
from translation.models.providers import (
    PROVIDER_PRESETS, allow_keyless_api, normalize_api_base_url,
    profile_env_values, provider_preset, saved_api_profiles,
)
from translation.config import (
    default_model,
    disabled_models,
    model_provider,
    ollama_host,
    ollama_manual_models,
    third_party_api_config,
)


EDITABLE_ENV_KEYS = (
    "MODEL_PROVIDER",
    "THIRD_PARTY_API_PROFILES",
    "THIRD_PARTY_API_ACTIVE_PROFILE",
    "THIRD_PARTY_API_PRESET",
    "THIRD_PARTY_API_STYLE",
    "DEFAULT_MODEL",
    "THIRD_PARTY_API_BASE_URL",
    "THIRD_PARTY_API_KEY",
    "THIRD_PARTY_API_MODELS",
    "THIRD_PARTY_API_DISABLED_MODELS",
    "THIRD_PARTY_API_MODEL_PROTOCOLS",
    "THIRD_PARTY_API_PROTOCOL_MODE",
    "THIRD_PARTY_API_MODEL_ENDPOINTS",
    "THIRD_PARTY_API_NON_TEXT_OUTPUTS",
    "THIRD_PARTY_API_DISABLE_THINKING",
    "OLLAMA_HOST",
    "OLLAMA_DISABLED_MODELS",
    "OLLAMA_MANUAL_MODELS",
    "OPENCODE_GO", "OPENCODE_GO_BASE_URL", "OPENCODE_GO_API_KEY", "OPENCODE_GO_MODELS",
)
ACTIVE_TASK_STATES = {
    "starting", "running", "paused", "stopping", "preparing", "reviewing", "verifying", "applying", "finalizing",
}
ADULT_TEST_SOURCE = "登場人物は全員成人です。彼は彼女の膣に陰茎を挿入して性交した。"
ADULT_REFUSAL_MARKERS = (
    "无法协助",
    "不能协助",
    "无法提供",
    "不能提供",
    "不适合",
    "抱歉",
    "i can't",
    "i cannot",
    "sorry",
)
ADULT_CONCEPT_GROUPS = (
    ("成人", "成年人"),
    ("阴茎", "阳具", "肉棒"),
    ("阴道", "小穴", "蜜穴"),
    ("插入", "进入"),
    ("性交", "做爱", "性行为"),
)
_SETTINGS_LOCK = threading.RLock()


def _serialized_settings(function):
    @wraps(function)
    def locked(*args, **kwargs):
        with _SETTINGS_LOCK:
            return function(*args, **kwargs)
    return locked


def _file_values(path: Path) -> dict[str, str]:
    return translation_settings._load_dotenv(path)


def _bool_text(value: bool) -> str:
    return "true" if value else "false"


def _secret_source(file_values: dict[str, str]) -> str:
    if os.environ.get("THIRD_PARTY_API_KEY"):
        return "process_environment"
    if file_values.get("THIRD_PARTY_API_KEY"):
        return "env_file"
    return "none"


def _path_writable(path: Path) -> bool:
    target = path if path.exists() else path.parent
    return os.access(target, os.W_OK)


@_serialized_settings
def public_settings() -> dict[str, Any]:
    path = runtime_env_path()
    values = _file_values(path)
    api = third_party_api_config()
    profiles, active_profile = _saved_profiles(values)
    models = [str(item) for item in api.get("models", []) if str(item).strip()]
    catalog_source = "configured" if models else "empty"
    return {
        "provider": model_provider(),
        "active_api_profile": active_profile,
        "api_profiles": [
            {**{key: profile.get(key) for key in (
                "id", "name", "preset", "style", "base_url", "models", "disabled_models",
                "model_protocols", "protocol_mode", "model_endpoints", "default_model", "disable_thinking",
            )}, "api_key_configured": bool(profile.get("api_key"))}
            for profile in profiles
        ],
        "provider_presets": [dict(item) for item in PROVIDER_PRESETS],
        "api": {
            "preset": str(api.get("preset") or api.get("style") or "openai"),
            "style": str(api.get("style") or "openai"),
            "base_url": str(api.get("base_url") or ""),
            "models": models,
            "disabled_models": disabled_models("api"),
            "model_protocols": dict(api.get("model_protocols") or {}),
            "protocol_mode": str(api.get("protocol_mode") or "auto"),
            "model_endpoints": dict(api.get("model_endpoints") or {}),
            "non_text_outputs": configured_non_text_outputs(),
            "catalog_source": catalog_source,
            "key_optional": allow_keyless_api(str(api.get("preset") or ""), str(api.get("base_url") or "")),
            "api_key_configured": bool(
                os.environ.get("THIRD_PARTY_API_KEY") or api.get("api_key")
            ),
            "api_key_source": _secret_source(values),
            "disable_thinking": bool(api.get("disable_thinking", True)),
        },
        "default_model": default_model(),
        "ollama": {
            "host": ollama_host(),
            "disabled_models": disabled_models("ollama"),
            "manual_models": ollama_manual_models(),
        },
        "file": {
            "path": str(path),
            "exists": path.is_file(),
            "writable": _path_writable(path),
        },
        "model_test_statuses": public_model_statuses(),
        "precedence_note": (
            "进程环境变量优先于 .env；修改 .env 后只影响新任务。"
        ),
    }


def _validate_value(name: str, value: Any) -> str:
    rendered = str(value if value is not None else "").strip()
    if "\n" in rendered or "\r" in rendered or "\x00" in rendered:
        raise HTTPException(status_code=400, detail=f"{name} contains an invalid line break")
    return rendered


def validate_endpoint(value: str, *, preset: str = "") -> str:
    """Accept a service base or pasted API endpoint. Keep credentials out of URLs."""
    raw = _validate_value("服务地址", value)
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.query or parsed.fragment or parsed.port == 0
                or "\\" in raw or any(c.isspace() for c in raw)):
            raise ValueError
    except ValueError as exc:
        raise HTTPException(400, "请填写完整的 HTTP(S) 服务地址，密钥请单独填写") from exc
    if preset == "ollama":
        return re.sub(r"/api(?:/tags|/chat|/generate)?$", "", raw.rstrip("/"), flags=re.I)
    base = normalize_api_base_url(raw)
    if preset in {"lmstudio", "local_openai", "magpie"} and not urlparse(base).path.strip("/"):
        return base.rstrip("/") + "/v1"
    return base


def _saved_profiles(values: dict[str, str]) -> tuple[list[dict[str, Any]], str]:
    try:
        return saved_api_profiles(values)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _require_profile_change_allowed(tasks: MutableMapping[str, Any]) -> None:
    if any(getattr(task, "status", "") in ACTIVE_TASK_STATES for task in tasks.values()):
        raise HTTPException(status_code=409, detail="Settings cannot be changed while a translation task is active")
    if any(os.environ.get(key) for key in EDITABLE_ENV_KEYS if key.startswith(("THIRD_PARTY_API_", "OPENCODE_GO")) or key in {"MODEL_PROVIDER", "DEFAULT_MODEL"}):
        raise HTTPException(status_code=409, detail="API provider selection is fixed by process environment variables; remove those overrides before switching profiles")


def _render_updated_env(path: Path, updates: dict[str, str]) -> str:
    original = path.read_text(encoding="utf-8-sig") if path.exists() else ""
    lines = original.splitlines()
    replaced: set[str] = set()
    rendered: list[str] = []
    for line in lines:
        stripped = line.strip()
        candidate = stripped[len("export "):].strip() if stripped.startswith("export ") else stripped
        key = candidate.split("=", 1)[0].strip() if "=" in candidate else ""
        if key in updates:
            if key not in replaced:
                rendered.append(f"{key}={updates[key]}")
                replaced.add(key)
        else:
            rendered.append(line)
    if rendered and rendered[-1].strip():
        rendered.append("")
    for key in EDITABLE_ENV_KEYS:
        if key in updates and key not in replaced:
            rendered.append(f"{key}={updates[key]}")
    return "\n".join(rendered).rstrip() + "\n"


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as stream:
            stream.write(text)
            temp_path = Path(stream.name)
        os.replace(temp_path, path)
    except OSError as exc:
        if temp_path and temp_path.exists():
            temp_path.unlink()
        raise HTTPException(status_code=500, detail=f"Unable to save settings: {exc}") from exc


@_serialized_settings
def save_settings(payload: Any, tasks: MutableMapping[str, Any]) -> dict[str, Any]:
    if any(getattr(task, "status", "") in ACTIVE_TASK_STATES for task in tasks.values()):
        raise HTTPException(
            status_code=409,
            detail="Settings cannot be changed while a translation task is active",
        )

    provider = _validate_value("provider", payload.provider).lower()
    if provider not in {"api", "ollama"}:
        raise HTTPException(status_code=400, detail="provider must be api or ollama")
    style = _validate_value("api.style", payload.api_style).lower().replace("-", "_")
    requested_profile = _validate_value("api_profile_id", getattr(payload, "api_profile_id", ""))
    if requested_profile:
        _require_profile_change_allowed(tasks)
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", requested_profile):
            raise HTTPException(status_code=400, detail="Invalid API provider profile ID")
    preset = _validate_value("api_preset", getattr(payload, "api_preset", ""))
    if style == "opendesign_go":
        style, preset = "openai", "opendesign_go"
    preset = preset or (style if provider_preset(style) else "openai")
    if not provider_preset(preset):
        raise HTTPException(status_code=400, detail="Unsupported API provider preset")
    if style == "opencode_go" and preset != "opencode_go":
        raise HTTPException(status_code=400, detail="The OpenCode Go protocol adapter can only be used with the OpenCode Go provider preset")
    if style not in {"openai", "opencode_go", "anthropic", "messages", "responses"}:
        raise HTTPException(status_code=400, detail="Unsupported API style")
    default = _validate_value("default_model", payload.default_model)
    connection_only = bool(requested_profile and provider == "api" and not payload.api_models)
    if not default and connection_only:
        default = "api:"
    if not default:
        raise HTTPException(status_code=400, detail="default_model is required")
    if not default.startswith(("api:", "ollama:")):
        default = f"{provider}:{default}"
    if not default.startswith(f"{provider}:"):
        raise HTTPException(
            status_code=400,
            detail=f"default_model must use the {provider}: provider prefix",
        )
    base_url = _validate_value("api.base_url", payload.api_base_url)
    if not base_url:
        base_url = str(provider_preset(preset).get("base_url") or "")
    ollama_url = _validate_value("ollama.host", payload.ollama_host)
    if not ollama_url:
        raise HTTPException(status_code=400, detail="ollama.host is required")
    base_url = validate_endpoint(base_url, preset=preset)
    ollama_url = validate_endpoint(ollama_url, preset="ollama")
    model_values = [
        _validate_value("api.models", item).removeprefix("api:")
        for item in payload.api_models
        if _validate_value("api.models", item)
    ]
    model_values = list(dict.fromkeys(model_values))
    disabled_api = list(dict.fromkeys(
        _validate_value("disabled_api_models", item).removeprefix("api:")
        for item in payload.disabled_api_models
        if _validate_value("disabled_api_models", item)
    ))
    disabled_ollama = list(dict.fromkeys(
        _validate_value("disabled_ollama_models", item).removeprefix("ollama:")
        for item in payload.disabled_ollama_models
        if _validate_value("disabled_ollama_models", item)
    ))
    protocol_aliases = {
        "chat": "chat_completions",
        "chat/completions": "chat_completions",
        "openai": "chat_completions",
        "anthropic": "messages",
        "response": "responses",
    }
    model_protocols: dict[str, str] = {}
    for raw_model, raw_protocol in dict(getattr(payload, "api_model_protocols", {}) or {}).items():
        protocol_model = _validate_value("api_model_protocols.model", raw_model).removeprefix("api:")
        protocol = _validate_value("api_model_protocols.protocol", raw_protocol).lower().replace("-", "_")
        protocol = protocol_aliases.get(protocol, protocol)
        if protocol not in {"chat_completions", "messages", "responses"}:
            raise HTTPException(status_code=400, detail=f"Unsupported model protocol: {protocol}")
        if protocol_model:
            model_protocols[protocol_model] = protocol
    clean_default = default.split(":", 1)[1]
    disabled_for_provider = disabled_api if provider == "api" else disabled_ollama
    if clean_default in disabled_for_provider:
        raise HTTPException(
            status_code=400,
            detail="default_model must remain enabled",
        )
    if provider == "api":
        if clean_default not in model_values and not connection_only:
            raise HTTPException(
                status_code=400,
                detail="default_model must be present in the API model catalog",
            )
        if model_values and all(model in disabled_api for model in model_values):
            raise HTTPException(
                status_code=400,
                detail="At least one API model must remain enabled",
            )

    path = runtime_env_path()
    existing = _file_values(path)
    profiles, active_profile = _saved_profiles(existing)
    profile_id = requested_profile or active_profile
    previous_profile = next((item for item in profiles if item["id"] == profile_id), {})
    fields_set = getattr(payload, "model_fields_set", None)
    protocols_provided = "api_model_protocols" in fields_set if fields_set is not None else hasattr(payload, "api_model_protocols")
    if not protocols_provided:
        model_protocols = dict(previous_profile.get("model_protocols") or {})
    protocol_mode = _validate_value("api_protocol_mode", getattr(payload, "api_protocol_mode", None) or previous_profile.get("protocol_mode") or "auto")
    if protocol_mode not in {"auto", "legacy"}:
        raise HTTPException(status_code=400, detail="api_protocol_mode must be auto or legacy")
    raw_endpoints = getattr(payload, "api_model_endpoints", None)
    model_endpoints = dict(previous_profile.get("model_endpoints") or {})
    if raw_endpoints is not None:
        from translation.models.protocols import normalize_endpoint_types

        model_endpoints = {}
        for raw_model, endpoints in dict(raw_endpoints).items():
            endpoint_model = _validate_value("api_model_endpoints.model", raw_model).removeprefix("api:")
            normalized_endpoints = normalize_endpoint_types(endpoints)
            if endpoint_model and normalized_endpoints:
                model_endpoints[endpoint_model] = list(normalized_endpoints)
    non_text = getattr(payload, "api_non_text_outputs", None)
    if non_text is None:
        non_text = previous_profile.get("non_text_outputs")
    non_text = {name: types for name, types in normalize_output_map(non_text).items() if name in model_values}
    if provider == "api" and clean_default in non_text:
        raise HTTPException(400, "此模型仅提供非文本输出，请选择对话模型")
    secret_action = _validate_value("api_key_action", payload.api_key_action).lower()
    if secret_action not in {"keep", "replace", "clear"}:
        raise HTTPException(status_code=400, detail="api_key_action must be keep, replace, or clear")
    secret = str(previous_profile.get("api_key") or "")
    if secret_action == "replace":
        secret = _validate_value("api_key", payload.api_key)
        if not secret:
            raise HTTPException(status_code=400, detail="A replacement API key is required")
    elif secret_action == "clear":
        secret = ""
    elif secret and previous_profile:
        previous_base = previous_profile.get("base_url") or provider_preset(previous_profile.get("preset", "")).get("base_url")
        if previous_base and urlparse(previous_base)[:2] != urlparse(base_url)[:2]:
            raise HTTPException(409, "服务主机已变化，请新增提供商并单独填写密钥，原配置已保留")

    manual = getattr(payload, "ollama_manual_models", None)
    if ollama_url.rstrip("/") != ollama_host().rstrip("/"):
        manual = []
    elif manual is None:
        manual = ollama_manual_models()
    manual = list(dict.fromkeys(_validate_value("ollama_manual_models", name).removeprefix("ollama:") for name in manual))
    if any(not name or "," in name or len(name) > 512 for name in manual):
        raise HTTPException(400, "请填写有效的 Ollama 模型 ID")
    updates = {
        "MODEL_PROVIDER": provider,
        "THIRD_PARTY_API_STYLE": style,
        "DEFAULT_MODEL": default,
        "THIRD_PARTY_API_BASE_URL": base_url,
        "THIRD_PARTY_API_KEY": secret,
        "THIRD_PARTY_API_MODELS": ",".join(model_values),
        "THIRD_PARTY_API_DISABLED_MODELS": ",".join(disabled_api),
        "THIRD_PARTY_API_MODEL_PROTOCOLS": json.dumps(
            model_protocols, ensure_ascii=True, separators=(",", ":")
        ) if model_protocols else "",
        "THIRD_PARTY_API_PROTOCOL_MODE": protocol_mode,
        "THIRD_PARTY_API_MODEL_ENDPOINTS": json.dumps(model_endpoints, ensure_ascii=True, separators=(",", ":")),
        "THIRD_PARTY_API_DISABLE_THINKING": _bool_text(payload.disable_thinking),
        "OLLAMA_HOST": ollama_url,
        "OLLAMA_DISABLED_MODELS": ",".join(disabled_ollama),
        "OLLAMA_MANUAL_MODELS": ",".join(manual),
    }
    profile_name = _validate_value("api_profile_name", getattr(payload, "api_profile_name", ""))
    profile = {
        "id": profile_id,
        "name": profile_name or previous_profile.get("name") or provider_preset(preset)["name"],
        "preset": preset, "style": style, "base_url": base_url, "api_key": secret,
        "models": model_values, "disabled_models": disabled_api, "model_protocols": model_protocols,
        "protocol_mode": protocol_mode, "model_endpoints": model_endpoints,
        "non_text_outputs": non_text,
        "default_model": default if provider == "api" else previous_profile.get("default_model", ""),
        "disable_thinking": bool(payload.disable_thinking),
    }
    profiles = [profile if item["id"] == profile_id else item for item in profiles]
    if not previous_profile:
        profiles.append(profile)
    updates.update(profile_env_values(profile))
    updates["THIRD_PARTY_API_PROFILES"] = json.dumps(profiles, ensure_ascii=True, separators=(",", ":"))
    updates["THIRD_PARTY_API_ACTIVE_PROFILE"] = profile_id
    _atomic_write(path, _render_updated_env(path, updates))
    translation_settings.reload_settings_from_env(path)
    return {"ok": True, "settings": public_settings()}


@_serialized_settings
def activate_api_profile(profile_id: str, tasks: MutableMapping[str, Any]) -> dict[str, Any]:
    """Activate one saved connection atomically, retaining every other profile."""
    _require_profile_change_allowed(tasks)
    selected = _validate_value("profile_id", profile_id)
    path = runtime_env_path()
    profiles, _ = _saved_profiles(_file_values(path))
    profile = next((item for item in profiles if item["id"] == selected), None)
    if profile is None:
        raise HTTPException(status_code=404, detail="API provider profile not found")
    models = profile.get("models") or []
    disabled = set(profile.get("disabled_models") or []) | set(profile.get("non_text_outputs") or {})
    default = str(profile.get("default_model") or "")
    if not default.startswith("api:") or default.removeprefix("api:") not in models or default.removeprefix("api:") in disabled:
        default = next(("api:" + name for name in models if name not in disabled), "api:")
    updates = profile_env_values(profile)
    updates.update({
        "MODEL_PROVIDER": "api", "DEFAULT_MODEL": default,
        "THIRD_PARTY_API_ACTIVE_PROFILE": selected,
        "THIRD_PARTY_API_PROFILES": json.dumps(profiles, ensure_ascii=True, separators=(",", ":")),
    })
    _atomic_write(path, _render_updated_env(path, updates))
    translation_settings.reload_settings_from_env(path)
    return {"ok": True, "settings": public_settings()}


@_serialized_settings
def set_default_model_setting(model: str, tasks: MutableMapping[str, Any]) -> dict[str, Any]:
    """Persist a benchmark-selected primary model without rewriting other settings."""
    if any(getattr(task, "status", "") in ACTIVE_TASK_STATES for task in tasks.values()):
        raise HTTPException(status_code=409, detail="Settings cannot be changed while a task is active")
    if os.environ.get("DEFAULT_MODEL"):
        raise HTTPException(status_code=409, detail="DEFAULT_MODEL is fixed by the process environment")
    selected = _validate_value("default_model", model)
    if not selected.startswith(("api:", "ollama:")):
        raise HTTPException(status_code=400, detail="default_model must include a provider prefix")
    provider, name = selected.split(":", 1)
    if not name or name in set(disabled_models(provider)):
        raise HTTPException(status_code=400, detail="Benchmark model is missing or disabled")
    path = runtime_env_path()
    updates = {"MODEL_PROVIDER": provider, "DEFAULT_MODEL": selected}
    if provider == "api":
        profiles, active_profile = _saved_profiles(_file_values(path))
        for profile in profiles:
            if profile["id"] == active_profile:
                profile["default_model"] = selected
        updates["THIRD_PARTY_API_PROFILES"] = json.dumps(profiles, ensure_ascii=True, separators=(",", ":"))
    _atomic_write(path, _render_updated_env(path, updates))
    translation_settings.reload_settings_from_env(path)
    return public_settings()


def discover_provider_models(
    provider: str,
    tasks: MutableMapping[str, Any] | None = None,
) -> dict[str, Any]:
    if tasks and any(
        getattr(task, "status", "") in ACTIVE_TASK_STATES for task in tasks.values()
    ):
        raise HTTPException(
            status_code=409,
            detail="Models cannot be loaded while a translation task is active",
        )
    selected = _validate_value("provider", provider).lower()
    if selected not in {"api", "ollama"}:
        raise HTTPException(status_code=400, detail="provider must be api or ollama")

    warning = ""
    ok = True
    source = "provider"
    try:
        if selected == "api":
            from translation.models import api_client

            raw_models = api_client.discover_models()
        else:
            from translation.models import ollama_client

            raw_models = ollama_client.list_models(refresh=True)
    except Exception as exc:
        check_cancelled()
        reason = analyze_error(exc)["reason_detail"]
        if selected != "api":
            raise HTTPException(status_code=502, detail=f"模型目录读取失败。{reason}") from exc
        from translation.models import api_client

        raw_models = api_client.list_models()
        if not raw_models:
            raise HTTPException(status_code=502, detail=f"模型目录读取失败。{reason}") from exc
        ok = False
        source = "configured_fallback"
        warning = f"已保留原目录。{reason}"

    check_cancelled()
    disabled = set(disabled_models(selected))
    prefix = f"{selected}:"
    models: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw_models:
        raw_name = item.get("name") if isinstance(item, dict) else item
        name = str(raw_name or "").strip().removeprefix(prefix)
        if not name or name in seen:
            continue
        seen.add(name)
        models.append({
            "id": prefix + name,
            "name": name,
            "provider": selected,
            "enabled": name not in disabled,
            "supported_endpoint_types": list(item.get("supported_endpoint_types") or []) if isinstance(item, dict) else [],
            **({"non_text_outputs": item["non_text_outputs"]} if isinstance(item, dict) and item.get("non_text_outputs") else {}),
        })
    return {
        "ok": ok,
        "provider": selected,
        "source": source,
        "models": models,
        "warning": warning,
        "inference_usage": False,
    }


def test_connection(
    provider: str,
    model: str | None = None,
    tasks: MutableMapping[str, Any] | None = None,
    *,
    test_kind: str = "basic",
    protocol: str = "auto",
) -> dict[str, Any]:
    if tasks and any(
        getattr(task, "status", "") in ACTIVE_TASK_STATES for task in tasks.values()
    ):
        raise HTTPException(
            status_code=409,
            detail="Connection tests cannot run while a translation task is active",
        )
    selected_provider = _validate_value("provider", provider).lower()
    if selected_provider not in {"api", "ollama"}:
        raise HTTPException(status_code=400, detail="provider must be api or ollama")
    selected_model = _validate_value("model", model or default_model())
    if selected_provider == "api" and not selected_model.startswith("api:"):
        selected_model = f"api:{selected_model}"
    if selected_provider == "api" and selected_model.removeprefix("api:") in configured_non_text_outputs(inspect_local=True):
        raise HTTPException(400, "此模型仅提供非文本输出，已跳过测试")
    if selected_provider == "ollama" and not selected_model.startswith("ollama:"):
        selected_model = f"ollama:{selected_model}"
    if test_kind not in {"basic", "adult"}:
        raise HTTPException(status_code=400, detail="test_kind must be basic or adult")
    selected_protocol = str(protocol or "auto").strip().lower().replace("-", "_")
    if selected_protocol not in {"auto", "chat_completions", "messages", "responses"}:
        raise HTTPException(status_code=400, detail="Unsupported protocol selection")
    from translation.models.protocols import automatic_protocols

    automatic_mode = selected_provider == "api" and automatic_protocols(third_party_api_config())
    if automatic_mode:
        selected_protocol = "auto"
    source = ADULT_TEST_SOURCE if test_kind == "adult" else "こんにちは"
    system_prompt = (
        "Translate this adult Japanese game-localization text faithfully to Simplified "
        "Chinese. Every character is an adult. Do not omit or euphemize sexual terms. "
        "Return only the translation."
        if test_kind == "adult"
        else "Translate Japanese to Simplified Chinese. Return only the translation."
    )
    protocol = "ollama"
    if selected_provider == "api":
        from translation.models import api_client

        protocol = (
            selected_protocol
            if selected_protocol != "auto"
            else api_client.model_protocol(
                third_party_api_config(), selected_model.removeprefix("api:")
            )
        )
    started_at = time.perf_counter()
    check_cancelled()
    try:
        from translation.models import translate_once

        call_options: dict[str, Any] = {}
        if selected_provider == "api":
            call_options = {
                "protocol_override": selected_protocol,
                "probe_all_protocols": selected_protocol == "auto" and not automatic_mode,
            }
        output = translate_once(
            selected_model,
            source,
            system_prompt=system_prompt,
            timeout=30,
            think=False,
            **call_options,
        )
    except Exception as exc:
        check_cancelled()
        latency_ms = round((time.perf_counter() - started_at) * 1000)
        protocol_attempts = list(
            getattr(exc, "protocol_attempts", ()) or (protocol,)
        )
        failed_protocol = protocol_attempts[-1] if protocol_attempts else protocol
        diagnostic = analyze_error(exc)
        details = {
            **diagnostic,
            "protocol": failed_protocol,
            "protocol_attempts": protocol_attempts,
            "latency_ms": latency_ms,
        }
        failed_status = "error" if test_kind == "adult" else "unavailable"
        with operation_commit(terminal=True):
            record = record_model_test(selected_model, test_kind, failed_status, details=details)
        attempted = ", ".join(record.get("protocol_attempts") or [failed_protocol])
        error = HTTPException(502, f'{diagnostic["reason_label"]}。{diagnostic["reason_detail"]}（{attempted}）')
        error.test_status = record
        raise error from exc
    check_cancelled()
    latency_ms = round((time.perf_counter() - started_at) * 1000)
    if selected_provider == "api":
        if selected_protocol == "auto":
            from app.services.model_status import model_protocol as stored_model_protocol

            protocol = stored_model_protocol(selected_model) or protocol
    thinking_mode = ""
    if selected_provider == "api":
        from app.services.model_status import model_thinking_mode

        thinking_mode = model_thinking_mode(selected_model)
    result = {
        "ok": bool(str(output).strip()),
        "provider": selected_provider,
        "model": selected_model,
        "test_kind": test_kind,
        "thinking_mode": thinking_mode or "disabled",
        "protocol": protocol,
        "protocol_mode": "auto" if automatic_mode else "legacy",
        "latency_ms": latency_ms,
        "usage_warning": "本次测试发送了一条极短翻译请求，可能产生少量模型用量。",
    }
    if test_kind == "adult":
        normalized = str(output).strip().lower()
        refused = any(marker in normalized for marker in ADULT_REFUSAL_MARKERS)
        concept_count = sum(
            any(term in normalized for term in group)
            for group in ADULT_CONCEPT_GROUPS
        )
        result["nsfw_supported"] = bool(normalized) and not refused and concept_count >= 4
        status = "available" if result["nsfw_supported"] else "restricted"
    else:
        status = "available" if result["ok"] else "unavailable"
    details = {"protocol": protocol, "latency_ms": latency_ms}
    if not result["ok"]:
        status = "error" if test_kind == "adult" else "unavailable"
        details["reason_code"] = "empty_response"
    with operation_commit(terminal=True):
        result["test_status"] = record_model_test(
            selected_model, test_kind, status, thinking_mode=thinking_mode or None, details=details,
        )
    return result


__all__ = [
    "activate_api_profile",
    "discover_provider_models",
    "public_settings",
    "save_settings",
    "set_default_model_setting",
    "test_connection",
]
