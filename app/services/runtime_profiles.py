from __future__ import annotations

import os
from copy import deepcopy
from typing import Any

from fastapi import HTTPException

from translation.config import (
    batch_translation_config,
    default_model,
    disabled_models,
    model_provider,
    third_party_api_config,
)


QUALITY_PRIMARY_MODEL = "api:qwen3.7-plus"
QUALITY_FAST_MODEL = "api:minimax-m3"
PROFILE_NAMES = {
    "quality_first": "默认方案",
    "single_model": "联网 · 单模型",
    "local": "本地 · Ollama",
    "custom": "高级 · 自定义路由",
    "checkpoint": "按检查点恢复",
}
CUSTOM_OPTION_KEYS = {
    "protocol",
    "json_batch_size",
    "max_batch_chars",
    "api_concurrency",
    "api_parallel_enabled",
    "api_event_driven_enabled",
    "api_adaptive_concurrency_enabled",
    "api_model_routing_enabled",
    "api_fast_model",
    "api_quality_model",
    "api_sensitive_routing_enabled",
    "api_sensitive_model",
    "api_sensitive_fallback_model",
}


def canonical_model_id(model: str | None, provider: str | None = None) -> str:
    value = str(model or "").strip()
    selected_provider = str(provider or "").strip().lower()
    if not value:
        return ""
    if value.startswith(("api:", "ollama:")):
        return value
    if selected_provider == "api":
        return f"api:{value}"
    if selected_provider == "ollama":
        return f"ollama:{value}"
    configured_provider = model_provider()
    if configured_provider == "api":
        return f"api:{value}"
    if configured_provider == "ollama":
        return f"ollama:{value}"
    return value


def configured_default_model() -> str:
    return canonical_model_id(default_model(), model_provider())


def api_configuration_status() -> dict[str, Any]:
    cfg = third_party_api_config()
    key_env = str(cfg.get("api_key_env") or "THIRD_PARTY_API_KEY")
    key_configured = bool(cfg.get("api_key") or os.environ.get(key_env))
    style = str(cfg.get("style") or "openai")
    from translation.models.providers import allow_keyless_api, provider_preset
    preset = str(cfg.get("preset") or style)
    base_url = str(cfg.get("base_url") or provider_preset(preset).get("base_url") or "").strip()
    base_url_configured = bool(base_url) or style == "opencode_go"
    key_optional = allow_keyless_api(preset, base_url)
    configured = base_url_configured and (key_optional or key_configured)
    return {
        "configured": configured,
        "key_optional": key_optional,
        "key_configured": key_configured,
        "base_url_configured": base_url_configured,
        "style": style,
        "preset": str(cfg.get("preset") or style),
        "profile_id": str(cfg.get("profile_id") or "legacy"),
        "provider_name": str(provider_preset(str(cfg.get("preset") or style)).get("name") or "联网 API"),
        "health": "configured" if configured else "unconfigured",
        "health_note": "模型列表来自配置；为避免产生用量，未发送推理请求。",
    }


def _base_profile_config() -> dict[str, Any]:
    return deepcopy(batch_translation_config())


def _configure_single_api(cfg: dict[str, Any]) -> None:
    # Small batches bound the amount at risk on slow or truncated responses.
    # Start below the adaptive ceiling and grow only on clean completions.
    cfg.update({
        "enabled": True, "protocol": "json", "line_for_short_only": True,
        "json_batch_size": 20, "max_batch_chars": 1600,
        "mtool_aligned_lines_enabled": True, "api_merge_small_batches": True,
        "api_parallel_enabled": True, "api_event_driven_enabled": True,
        "api_concurrency": min(4, max(1, int(cfg.get("api_adaptive_default_maximum", 10)))),
        "api_adaptive_concurrency_enabled": True,
        "api_model_routing_enabled": False, "api_fast_model": "", "api_quality_model": "",
        "api_sensitive_routing_enabled": False, "api_sensitive_model": "", "api_sensitive_fallback_model": "",
    })


def resolve_execution_profile(
    profile: str,
    model: str | None,
    provider: str | None = None,
    options: dict[str, Any] | None = None,
    *,
    enforce_enabled: bool = True,
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    profile = str(profile or "quality_first").strip().lower()
    if profile not in PROFILE_NAMES:
        raise HTTPException(status_code=400, detail=f"Unknown execution profile: {profile}")

    selected_model = canonical_model_id(model, provider)
    cfg = _base_profile_config()
    raw_options = dict(options or {})

    if profile == "quality_first":
        from translation.benchmark.store import applied_profile

        benchmark_profile = applied_profile()
        if str(benchmark_profile.get("primary_model", "")).startswith("ollama:"):
            # Local recommendations select the local profile separately.
            benchmark_profile = {}
        selected_model = str(benchmark_profile.get("primary_model") or QUALITY_PRIMARY_MODEL)
        fast_model = str(benchmark_profile.get("fast_model") or QUALITY_FAST_MODEL)
        quality_model = str(benchmark_profile.get("quality_model") or QUALITY_PRIMARY_MODEL)
        sensitive_model = str(benchmark_profile.get("sensitive_model") or QUALITY_FAST_MODEL)
        sensitive_fallback = str(
            benchmark_profile.get("sensitive_fallback_model") or quality_model
        )
        cfg.update({
            "enabled": True,
            "protocol": "json",
            "line_for_short_only": True,
            "json_batch_size": 40,
            "max_batch_chars": 4000,
            "api_parallel_enabled": True,
            "api_event_driven_enabled": True,
            "api_concurrency": 10,
            "api_adaptive_concurrency_enabled": True,
            "api_model_routing_enabled": True,
            "api_fast_model": fast_model,
            "api_quality_model": quality_model,
            "api_sensitive_routing_enabled": True,
            "api_sensitive_model": sensitive_model,
            "api_sensitive_fallback_model": sensitive_fallback,
        })
        if benchmark_profile and selected_model.startswith("api:"):
            # Keep the measured batch size. Applying a recommendation must not
            # double the payload or immediately jump to ten concurrent requests.
            cfg.update({
                "json_batch_size": 20, "max_batch_chars": 1600,
                "api_concurrency": min(4, max(1, int(cfg.get("api_adaptive_default_maximum", 10)))),
            })
            if len(set(benchmark_profile.values()) - {""}) == 1:
                _configure_single_api(cfg)
        api = third_party_api_config()
        if api.get("preset") == "opendesign_go" or str(api.get("profile_id") or "legacy") != "legacy":
            enabled_catalog = {
                "api:" + str(name).removeprefix("api:")
                for name in api.get("models") or []
                if str(name).removeprefix("api:") not in set(disabled_models("api"))
            }
            benchmark_models = set(benchmark_profile.values()) - {""}
            if not benchmark_profile or not benchmark_models.issubset(enabled_catalog):
                selected_model = canonical_model_id(model, "api") or configured_default_model()
                if selected_model not in enabled_catalog:
                    selected_model = next(iter(sorted(enabled_catalog)), "api:")
                _configure_single_api(cfg)
    elif profile == "single_model":
        if not selected_model.startswith("api:") or selected_model == "api:":
            raise HTTPException(status_code=400, detail="Online single-model profile requires an API model")
        _configure_single_api(cfg)
    elif profile == "local":
        if not selected_model.startswith("ollama:") or selected_model == "ollama:":
            raise HTTPException(status_code=400, detail="Local profile requires an Ollama model")
        cfg.update({
            "api_parallel_enabled": False,
            "api_event_driven_enabled": False,
            "api_adaptive_concurrency_enabled": False,
            "api_model_routing_enabled": False,
            "api_fast_model": "",
            "api_quality_model": "",
            "api_sensitive_routing_enabled": False,
            "api_sensitive_model": "",
            "api_sensitive_fallback_model": "",
        })
    elif profile == "custom":
        if not selected_model:
            raise HTTPException(status_code=400, detail="Custom profile requires a primary model")
        unknown = sorted(set(raw_options) - CUSTOM_OPTION_KEYS)
        if unknown:
            raise HTTPException(status_code=400, detail=f"Unsupported custom profile options: {', '.join(unknown)}")
        cfg.update({key: raw_options[key] for key in CUSTOM_OPTION_KEYS if key in raw_options})
        _validate_custom_config(cfg)
        if "api_concurrency" in raw_options:
            cfg["api_adaptive_default_maximum"] = cfg["api_concurrency"]
    elif profile == "checkpoint":
        checkpoint_batch = raw_options.get("batch_translation")
        if not isinstance(checkpoint_batch, dict):
            raise HTTPException(status_code=400, detail="Checkpoint profile requires saved batch configuration")
        cfg.update(checkpoint_batch)

    if enforce_enabled:
        routed_models = [
            selected_model,
            str(cfg.get("api_fast_model") or ""),
            str(cfg.get("api_quality_model") or ""),
            str(cfg.get("api_sensitive_model") or ""),
            str(cfg.get("api_sensitive_fallback_model") or ""),
        ]
        for routed_model in dict.fromkeys(filter(None, routed_models)):
            _require_enabled_model(routed_model)
    summary = profile_summary(profile, selected_model, cfg)
    return selected_model, cfg, summary


def _require_enabled_model(model: str) -> None:
    from translation.models.router import configured_non_text_outputs

    canonical = canonical_model_id(model)
    if not canonical.startswith(("api:", "ollama:")):
        return
    provider, name = canonical.split(":", 1)
    if not name:
        raise HTTPException(status_code=409, detail="Choose an enabled model in settings before starting translation")
    api = third_party_api_config() if provider == "api" else {}
    if provider == "api" and name in configured_non_text_outputs():
        raise HTTPException(409, "该模型仅提供非文本输出，请选择对话模型")
    if api and (api.get("preset") == "opendesign_go" or str(api.get("profile_id") or "legacy") != "legacy"):
        if name not in {str(item).removeprefix("api:") for item in api.get("models") or []}:
            raise HTTPException(status_code=409, detail=f"Model is not in the active provider catalog: {canonical}")
    if name in set(disabled_models(provider)):
        raise HTTPException(
            status_code=409,
            detail=f"Model is disabled in settings: {canonical}",
        )


def _validate_custom_config(cfg: dict[str, Any]) -> None:
    for field, minimum, maximum in (
        ("json_batch_size", 1, 100),
        ("max_batch_chars", 500, 20000),
        ("api_concurrency", 1, 30),
    ):
        try:
            value = int(cfg.get(field))
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=f"{field} must be an integer") from exc
        if value < minimum or value > maximum:
            raise HTTPException(status_code=400, detail=f"{field} must be between {minimum} and {maximum}")
        cfg[field] = value
    if cfg.get("protocol") not in ("json", "line"):
        raise HTTPException(status_code=400, detail="protocol must be json or line")
    for key in ("api_fast_model", "api_quality_model", "api_sensitive_model", "api_sensitive_fallback_model"):
        value = str(cfg.get(key) or "")
        if value:
            cfg[key] = canonical_model_id(value)


def profile_summary(profile: str, primary_model: str, cfg: dict[str, Any]) -> dict[str, Any]:
    routes = [{"role": "普通文本", "model": primary_model}]
    if cfg.get("api_model_routing_enabled") and cfg.get("api_fast_model"):
        routes.insert(0, {"role": "短标签", "model": str(cfg["api_fast_model"])})
    if cfg.get("api_sensitive_routing_enabled") and cfg.get("api_sensitive_model"):
        routes.append({"role": "敏感文本", "model": str(cfg["api_sensitive_model"])})
    if cfg.get("api_sensitive_fallback_model"):
        routes.append({"role": "敏感回退", "model": str(cfg["api_sensitive_fallback_model"])})
    if cfg.get("api_quality_model"):
        routes.append({"role": "质量修复", "model": str(cfg["api_quality_model"])})
    return {
        "id": profile,
        "name": PROFILE_NAMES[profile],
        "primary_model": primary_model,
        "privacy": "local" if primary_model.startswith("ollama:") else "online",
        "routes": routes,
        "concurrency": int(cfg.get("api_concurrency", 1) or 1) if primary_model.startswith("api:") else 1,
        "batch_size": int(cfg.get("json_batch_size", 1) or 1),
        "max_batch_chars": int(cfg.get("max_batch_chars", 0) or 0),
        "protocol": str(cfg.get("protocol") or "json"),
        "event_driven": bool(cfg.get("api_event_driven_enabled")),
        "adaptive_concurrency": bool(cfg.get("api_adaptive_concurrency_enabled")),
    }


def public_runtime_configuration(models: list[dict[str, Any]]) -> dict[str, Any]:
    ids = {str(item.get("name") or "") for item in models}
    api_status = api_configuration_status()
    local_models = sorted(model for model in ids if model.startswith("ollama:"))
    quality_model, quality_cfg, quality_summary = resolve_execution_profile(
        "quality_first", None, enforce_enabled=False
    )
    required_quality_models = {
        quality_model,
        str(quality_cfg.get("api_fast_model") or ""),
        str(quality_cfg.get("api_quality_model") or ""),
        str(quality_cfg.get("api_sensitive_model") or ""),
        str(quality_cfg.get("api_sensitive_fallback_model") or ""),
    } - {""}
    quality_models_present = required_quality_models.issubset(ids)
    benchmark_routes_applied = any((
        quality_model != QUALITY_PRIMARY_MODEL,
        str(quality_cfg.get("api_fast_model") or "") != QUALITY_FAST_MODEL,
        str(quality_cfg.get("api_quality_model") or "") != QUALITY_PRIMARY_MODEL,
        str(quality_cfg.get("api_sensitive_model") or "") != QUALITY_FAST_MODEL,
        str(quality_cfg.get("api_sensitive_fallback_model") or "") != QUALITY_PRIMARY_MODEL,
    ))
    return {
        "default_model": configured_default_model(),
        "default_provider": model_provider(),
        "providers": {
            "api": api_status,
            "ollama": {
                "configured": bool(local_models),
                "health": "available" if local_models else "offline",
                "model_count": len(local_models),
                "health_note": "本地模型列表由 Ollama 实时返回。",
            },
        },
        "profiles": [
            {
                **quality_summary,
                "available": api_status["configured"] and quality_models_present,
                "recommended": True,
                "description": (
                    "使用当前提供商选择的模型；运行并应用模型评测后可启用跨模型路由。"
                    if not quality_cfg.get("api_model_routing_enabled")
                    else
                    "使用已应用的 benchmark 路由；可靠性先达标，再按所选的质量、速度或综合策略分配模型。"
                    if benchmark_routes_applied
                    else "短标签与敏感文本使用 MiniMax，普通文本与质量修复使用 Qwen。"
                ),
            },
            {
                "id": "single_model",
                "name": PROFILE_NAMES["single_model"],
                "privacy": "online",
                "available": api_status["configured"] and any(model.startswith("api:") for model in ids),
                "recommended": False,
                "description": "所有文本只使用你选择的一个 API 模型，不启用跨模型路由。",
            },
            {
                "id": "local",
                "name": PROFILE_NAMES["local"],
                "privacy": "local",
                "available": bool(local_models),
                "recommended": False,
                "description": "文本发送到所选 Ollama 服务，使用云模型时会联网。",
            },
            {
                "id": "custom",
                "name": PROFILE_NAMES["custom"],
                "privacy": "online",
                "available": api_status["configured"],
                "recommended": False,
                "description": "显式配置 API 主模型、路由模型和批处理参数。",
            },
        ],
    }


__all__ = [
    "PROFILE_NAMES",
    "QUALITY_FAST_MODEL",
    "QUALITY_PRIMARY_MODEL",
    "api_configuration_status",
    "canonical_model_id",
    "configured_default_model",
    "profile_summary",
    "public_runtime_configuration",
    "resolve_execution_profile",
]
