"""Connect to a new provider without switching away from a working setup on failure."""

from __future__ import annotations

import os
import re
import uuid
from typing import Any, Mapping

from fastapi import HTTPException

from app.schemas import SettingsUpdateRequest
from app.services import settings
from app.services.model_operations import check_cancelled, operation_commit
from translation.models import api_client, ollama_client
from translation.models.providers import allow_keyless_api, provider_preset

_OLLAMA = {"id": "ollama", "name": "Ollama", "base_url": "http://127.0.0.1:11434"}
_NON_CHAT = re.compile(r"embed|moderation|transcri|rerank|whisper|(?:^|[-/])tts\b|image[-/]|dall-e|speech-|video-|realtime", re.I)
_FAST = re.compile(r"(?:^|[./:_-])(?:flash|mini|light|lite|nano|small|[1-8]b)(?:[./:_-]|$)", re.I)


def _suggest(models: list[str], previous: str) -> str:
    if previous in models:
        return previous
    if "group/light" in models:
        return "group/light"
    text = [name for name in models if not _NON_CHAT.search(name)]
    return next((name for name in text if _FAST.search(name)), (text or [""])[0])


def _catalog(raw: list[Any], provider: str) -> dict[str, list[str]]:
    catalog: dict[str, list[str]] = {}
    for entry in raw:
        data = entry if isinstance(entry, dict) else {"name": entry}
        name = str(data.get("name") or data.get("id") or "").strip().removeprefix(provider + ":")
        if not name or len(name) > 512 or any(char in name for char in "\r\n\x00,"):
            continue
        catalog[name] = list(data.get("supported_endpoint_types") or [])
    return catalog


def _non_text_models(raw: list[Any], provider: str) -> dict[str, list[str]]:
    return {
        str(item.get("name") or item.get("id")).strip().removeprefix(provider + ":"): item["non_text_outputs"]
        for item in raw if isinstance(item, dict) and item.get("non_text_outputs")
    }


def _discovery_hint(preset: str, error: Exception | None) -> str:
    code = getattr(error, "status_code", None) or getattr(getattr(error, "response", None), "status_code", None)
    if code in {401, 403}:
        return "服务拒绝了访问，请检查密钥与模型权限"
    if code == 429:
        return "服务正在限流，请稍后再试"
    return {
        "lmstudio": "请在 LM Studio 的 Developer 页启动本地服务。启用认证后，可在手动配置中填写令牌。",
        "magpie": "请先启动 Magpie 并添加模型。自定义端口可在手动配置中修改。",
        "ollama": "请先启动 Ollama 并下载模型，或在手动配置中填写服务地址。",
    }.get(preset, "未能获取模型，请检查服务地址与密钥。服务没有模型列表时可直接填写模型 ID。")


def _existing_profile(values: dict[str, str], preset: str, url: str) -> dict:
    profiles, active = settings._saved_profiles(values)
    for item in sorted(profiles, key=lambda profile: profile["id"] != active):
        if item.get("preset") == preset and str(item.get("base_url", "")).rstrip("/") == url.rstrip("/"):
            return item
    return {}


def connect(
    preset: str, tasks: Mapping[str, Any], *, base_url: str = "", model: str = "",
    api_key: str = "", from_login: bool = False,
) -> dict[str, Any]:
    """Only explicit manual IDs bypass discovery. Login always targets OpenRouter."""
    settings._require_profile_change_allowed(tasks)
    local = preset == "ollama"
    spec = _OLLAMA if local else provider_preset(preset)
    if not spec:
        raise HTTPException(400, "请选择可用的接入方式")
    if from_login and (preset != "openrouter" or base_url or model or not api_key):
        raise HTTPException(400, "请通过 OpenRouter 官方入口登录")
    if preset == "openai":
        suffix = base_url.rstrip("/").lower()
        preset = "responses" if suffix.endswith("/responses") else "anthropic" if suffix.endswith("/messages") else preset
        spec = provider_preset(preset)
    url = settings.validate_endpoint(base_url.strip() or spec["base_url"], preset=preset)
    if not url:
        raise HTTPException(400, "请填写服务地址")
    if local and os.environ.get("OLLAMA_HOST"):
        raise HTTPException(409, "当前运行环境已指定 Ollama 地址，请使用现有连接")
    if local and api_key:
        raise HTTPException(400, "本机 Ollama 使用客户端的登录状态")
    provider = "ollama" if local else "api"
    path = settings.runtime_env_path()
    values = settings._file_values(path)
    prior = {} if local else _existing_profile(values, preset, url)
    if api_key and prior.get("api_key") and prior["api_key"] != api_key:
        # A second account at the same endpoint is a separate connection.
        profiles, _ = settings._saved_profiles(values)
        prior = next((entry for entry in profiles if entry.get("preset") == preset
                      and entry.get("base_url") == url and entry.get("api_key") == api_key), {})
        if not prior:
            used = {item.get("name") for item in profiles}
            number = 2
            while f'{spec["name"]} ({number})' in used:
                number += 1
            prior = {"name": f'{spec["name"]} ({number})'}
    secret = settings._validate_value("密钥", api_key) or prior.get("api_key", "")
    if not local and not secret and not allow_keyless_api(preset, url):
        raise HTTPException(400, "该服务需要 API 密钥")
    explicit = settings._validate_value("模型 ID", model).removeprefix(provider + ":")
    if "," in explicit or len(explicit) > 512:
        raise HTTPException(400, "请填写一个完整的模型 ID")
    warning = ""
    non_text = dict(prior.get("non_text_outputs") or {})
    if explicit:
        catalog = _catalog(prior.get("models", []), provider)
        catalog.setdefault(explicit, [])
    else:
        try:
            raw = (
                ollama_client.discover_models(host=url, timeout=6) if local
                else api_client.discover_models(timeout=8, config={
                    "preset": preset, "base_url": url, "style": spec["style"], "api_key": secret,
                })
            )
            catalog = _catalog(raw, provider)
            if not catalog:
                raise ValueError("empty catalog")
            # Explicitly advertised metadata supersedes a previous result. Only
            # manually retained names absent from this response keep old hints.
            non_text = {name: outputs for name, outputs in non_text.items() if name not in catalog}
            non_text.update(_non_text_models(raw, provider))
        except Exception as exc:
            check_cancelled()
            if not from_login:
                raise HTTPException(502, _discovery_hint(preset, exc)) from exc
            # The authorization key is single use. Keep it at its fixed issuer
            # even when discovery is temporarily unavailable.
            catalog = _catalog(prior.get("models", []), provider)
            warning = "已保存 OpenRouter 授权，请刷新目录或手动填写模型 ID"

    if catalog and all(name in non_text for name in catalog):
        raise HTTPException(400, "服务仅提供非文本输出模型，请加载对话模型或手动填写模型 ID")
    for saved in prior.get("models", []):
        catalog.setdefault(saved, [])
    non_text = {name: outputs for name, outputs in non_text.items() if name in catalog}
    with settings._SETTINGS_LOCK, operation_commit(terminal=True):
        settings._require_profile_change_allowed(tasks)
        if settings._file_values(path) != values:
            raise HTTPException(409, "连接期间设置已变化，请重新连接")
        disabled = set(settings.disabled_models("ollama") if local else prior.get("disabled_models", []))
        if explicit:
            disabled.discard(explicit)
        enabled = [name for name in catalog if name not in disabled]
        if catalog and not enabled:
            raise HTTPException(400, "目录中的模型已全部停用，请在模型管理中启用一个模型")
        previous = settings.default_model() if local else prior.get("default_model", "")
        if explicit and explicit in non_text:
            raise HTTPException(400, "该模型仅支持非文本输出，请改用对话模型")
        choices = [name for name in enabled if name not in non_text]
        chosen = explicit or _suggest(choices, str(previous).removeprefix(provider + ":"))
        if not chosen and not from_login:
            raise HTTPException(400, "没有发现可用的对话模型，请加载语言模型或手动填写模型 ID")
        if not chosen:
            warning = "已保存授权，请在模型管理中选择对话模型"
        default = provider + ":" + chosen
        if local:
            manual = settings.ollama_manual_models() if url == settings.ollama_host().rstrip("/") else []
            if explicit and explicit not in manual:
                manual.append(explicit)
            updates = {
                "MODEL_PROVIDER": "ollama", "DEFAULT_MODEL": default,
                "OLLAMA_HOST": url, "OLLAMA_DISABLED_MODELS": ",".join(sorted(disabled)),
                "OLLAMA_MANUAL_MODELS": ",".join(manual),
            }
            settings._atomic_write(path, settings._render_updated_env(path, updates))
            settings.translation_settings.reload_settings_from_env(path)
            result = {"ok": True, "settings": settings.public_settings()}
        else:
            endpoints = prior.get("model_endpoints") or {}
            request = SettingsUpdateRequest(
                provider="api", api_profile_id=prior.get("id") or "provider-" + uuid.uuid4().hex,
                api_profile_name=prior.get("name") or spec["name"], api_preset=preset,
                api_style=spec["style"], api_base_url=url, default_model=default,
                api_models=list(catalog), disabled_api_models=sorted(disabled),
                api_non_text_outputs=non_text,
                api_key_action="replace" if api_key else "keep", api_key=api_key,
                api_model_endpoints={k: v or endpoints.get(k, []) for k, v in catalog.items()},
                disable_thinking=prior.get("disable_thinking", spec.get("disable_thinking", True)),
                ollama_host=settings.ollama_host(), disabled_ollama_models=settings.disabled_models("ollama"),
            )
            result = settings.save_settings(request, tasks)
    return {**result, "model_count": len(catalog), "default_model": default, "warning": warning}
