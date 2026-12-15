"""Provider presets and saved connection profiles, without translation policy."""
from __future__ import annotations

import json
from ipaddress import ip_address
from typing import Any
from urllib.parse import urlsplit

from translation.models.protocols import KNOWN_ENDPOINT_SUFFIXES, normalize_endpoint_types
from translation.endpoint_types import normalize_output_map


PROVIDER_PRESETS = (
    {"id": "magpie", "name": "Magpie", "style": "openai",
     "base_url": "http://127.0.0.1:3425/v1", "disable_thinking": True},
    {"id": "lmstudio", "name": "LM Studio", "style": "openai",
     "base_url": "http://127.0.0.1:1234/v1", "disable_thinking": True},
    {"id": "local_openai", "name": "本机 OpenAI 兼容", "style": "openai",
     "base_url": "http://127.0.0.1:8080/v1", "disable_thinking": True},
    {"id": "openrouter", "name": "OpenRouter", "style": "openai",
     "base_url": "https://openrouter.ai/api/v1", "disable_thinking": True},
    {"id": "openai_official", "name": "OpenAI", "style": "responses",
     "base_url": "https://api.openai.com/v1", "disable_thinking": True},
    {"id": "anthropic_official", "name": "Anthropic Claude", "style": "anthropic",
     "base_url": "https://api.anthropic.com/v1", "disable_thinking": True},
    {"id": "gemini", "name": "Google Gemini", "style": "openai",
     "base_url": "https://generativelanguage.googleapis.com/v1beta/openai", "disable_thinking": True},
    {"id": "deepseek", "name": "DeepSeek", "style": "openai",
     "base_url": "https://api.deepseek.com", "disable_thinking": True},
    {"id": "dashscope", "name": "阿里云百炼 · 北京", "style": "openai",
     "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1", "disable_thinking": True},
    {"id": "siliconflow", "name": "硅基流动", "style": "openai",
     "base_url": "https://api.siliconflow.cn/v1", "disable_thinking": True},
    {"id": "moonshot", "name": "月之暗面 Kimi", "style": "openai",
     "base_url": "https://api.moonshot.cn/v1", "disable_thinking": True},
    {"id": "zhipu", "name": "智谱 GLM", "style": "openai",
     "base_url": "https://open.bigmodel.cn/api/paas/v4", "disable_thinking": True},
    {"id": "ollama_cloud", "name": "Ollama Cloud", "style": "openai",
     "base_url": "https://ollama.com/v1", "disable_thinking": True},
    {"id": "opendesign_go", "name": "OpenDesign Go", "style": "openai",
     "base_url": "https://amr-link.open-design.ai/v1", "disable_thinking": True},
    {"id": "opencode_go", "name": "OpenCode Go", "style": "opencode_go",
     "base_url": "https://opencode.ai/zen/go/v1", "disable_thinking": True},
    {"id": "openai", "name": "OpenAI 兼容 / 自定义", "style": "openai",
     "base_url": "", "disable_thinking": True},
    {"id": "anthropic", "name": "Anthropic 兼容 / 自定义", "style": "anthropic",
     "base_url": "", "disable_thinking": True},
    {"id": "responses", "name": "Responses 兼容 / 自定义", "style": "responses",
     "base_url": "", "disable_thinking": True},
)


def provider_preset(preset_id: str) -> dict[str, Any]:
    return next((dict(item) for item in PROVIDER_PRESETS if item["id"] == preset_id), {})


def normalize_api_base_url(raw: str) -> str:
    """Remove only a terminal operation path, retaining version and proxy prefixes."""
    base = str(raw or "").strip().rstrip("/")
    try:
        path = urlsplit(base).path
    except ValueError:
        return base  # Validation belongs to the settings/connection boundary.
    for suffix in KNOWN_ENDPOINT_SUFFIXES:
        if path.lower().endswith(suffix) and base.endswith(path):
            return base[:-len(suffix)].rstrip("/")
    return base


def is_loopback_http_url(url: str) -> bool:
    """Accept literal loopback addresses or localhost, without DNS or URL credentials."""
    if not url or any(c in url for c in ("\\", "?", "#", "@", "%")) or any(ord(c) < 33 for c in url):
        return False
    try:
        parts = urlsplit(url)
        host = parts.hostname
        if parts.scheme not in {"http", "https"} or not host or parts.port == 0:
            return False
        authority = f"[{host}]" if ":" in host else host
        if parts.port is not None:
            authority += f":{parts.port}"
        if parts.netloc.lower() != authority:
            return False
        if host == "localhost":
            return True
        address = ip_address(host)
        return address.is_loopback and (address.version == 4 or int(address) == 1)
    except ValueError:
        return False


def allow_keyless_api(preset: str, base_url: str) -> bool:
    """Only explicit local presets can omit a private API key."""
    return preset in {"magpie", "lmstudio", "local_openai"} and is_loopback_http_url(base_url)


def saved_api_profiles(values: dict[str, str]) -> tuple[list[dict[str, Any]], str]:
    """Read local profiles; legacy flat settings become a reversible first profile."""
    raw = values.get("THIRD_PARTY_API_PROFILES", "").strip()
    if raw:
        try:
            profiles = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid saved API provider profiles JSON") from exc
        if not isinstance(profiles, list) or any(
            not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]
            for item in profiles
        ):
            raise ValueError("Saved API provider profiles must be a list with unique IDs")
        ids = [item["id"] for item in profiles]
        if len(set(ids)) != len(ids):
            raise ValueError("Saved API provider profile IDs must be unique")
        if profiles:
            active = values.get("THIRD_PARTY_API_ACTIVE_PROFILE", "") or ids[0]
            if active not in ids:
                raise ValueError("The active API provider profile does not exist")
            return profiles, active
    style = values.get("THIRD_PARTY_API_STYLE", "openai")
    if values.get("OPENCODE_GO", "").lower() in {"1", "true", "on", "yes"}:
        style = "opencode_go"
    preset = values.get("THIRD_PARTY_API_PRESET") or (style if provider_preset(style) else "openai")
    def split(name: str, fallback: str = "") -> list[str]:
        return [item.strip() for item in (values.get(name) or fallback).split(",") if item.strip()]
    try:
        protocols = json.loads(values.get("THIRD_PARTY_API_MODEL_PROTOCOLS") or "{}")
    except ValueError:
        protocols = {}
    try:
        endpoints = json.loads(values.get("THIRD_PARTY_API_MODEL_ENDPOINTS") or "{}")
    except ValueError:
        endpoints = {}
    endpoints = {
        str(model).strip().removeprefix("api:"): normalized
        for model, declared in endpoints.items()
        if (normalized := normalize_endpoint_types(declared))
    } if isinstance(endpoints, dict) else {}
    try:
        non_text = normalize_output_map(json.loads(values.get("THIRD_PARTY_API_NON_TEXT_OUTPUTS") or "{}"))
    except ValueError:
        non_text = {}
    profile = {
        "id": "legacy", "name": provider_preset(preset).get("name", "原有 API 配置"),
        "preset": preset, "style": style,
        "base_url": values.get("THIRD_PARTY_API_BASE_URL") or values.get("OPENCODE_GO_BASE_URL", ""),
        "api_key": values.get("THIRD_PARTY_API_KEY") or values.get("OPENCODE_GO_API_KEY", ""),
        "models": split("THIRD_PARTY_API_MODELS", values.get("OPENCODE_GO_MODELS", "")),
        "disabled_models": split("THIRD_PARTY_API_DISABLED_MODELS"),
        "model_protocols": protocols if isinstance(protocols, dict) else {},
        "protocol_mode": values.get("THIRD_PARTY_API_PROTOCOL_MODE") or "auto",
        "model_endpoints": endpoints,
        "non_text_outputs": non_text,
        "default_model": values.get("DEFAULT_MODEL", ""),
        "disable_thinking": values.get("THIRD_PARTY_API_DISABLE_THINKING", "true").lower() not in {"false", "0", "no", "off"},
    }
    return [profile], "legacy"


def profile_env_values(profile: dict[str, Any]) -> dict[str, str]:
    """Flatten an active profile for existing API clients and CLI workflows."""
    return {
        "THIRD_PARTY_API_PRESET": str(profile.get("preset") or "openai"),
        "THIRD_PARTY_API_STYLE": str(profile.get("style") or "openai"),
        "THIRD_PARTY_API_BASE_URL": str(profile.get("base_url") or ""),
        "THIRD_PARTY_API_KEY": str(profile.get("api_key") or ""),
        "THIRD_PARTY_API_MODELS": ",".join(profile.get("models") or []),
        "THIRD_PARTY_API_DISABLED_MODELS": ",".join(profile.get("disabled_models") or []),
        "THIRD_PARTY_API_MODEL_PROTOCOLS": json.dumps(profile.get("model_protocols") or {}, ensure_ascii=True, separators=(",", ":")),
        "THIRD_PARTY_API_PROTOCOL_MODE": str(profile.get("protocol_mode") or "auto"),
        "THIRD_PARTY_API_MODEL_ENDPOINTS": json.dumps(profile.get("model_endpoints") or {}, ensure_ascii=True, separators=(",", ":")),
        "THIRD_PARTY_API_NON_TEXT_OUTPUTS": json.dumps(profile.get("non_text_outputs") or {}, ensure_ascii=True, separators=(",", ":")),
        "THIRD_PARTY_API_DISABLE_THINKING": "true" if profile.get("disable_thinking", True) else "false",
        # Explicitly retire legacy aliases, which otherwise override the new profile.
        "OPENCODE_GO": "false", "OPENCODE_GO_BASE_URL": "", "OPENCODE_GO_API_KEY": "", "OPENCODE_GO_MODELS": "",
    }
