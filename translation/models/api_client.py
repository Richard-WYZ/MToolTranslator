from __future__ import annotations

import os
import time
import uuid
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import requests

from translation.config import third_party_api_config
import translation.usage as token_usage
from translation.models.transport import (
    ModelConfigurationError, check_cancelled, connection_scope, operation_commit, request as transport_request,
)
from translation.models.providers import allow_keyless_api, normalize_api_base_url, provider_preset
from translation.models import protocols as protocol_selection


OPENCODE_GO_BASE_URL = "https://opencode.ai/zen/go/v1"
OPENCODE_GO_LOW_REASONING_EFFORT = "low"
OPENCODE_GO_LOW_THINKING_BUDGET = 1024
LOW_THINKING_TRANSLATION_SUFFIX = (
    "\n\nTranslation-only constraint: use the minimum necessary reasoning. "
    "Do not analyze, explain, summarize, critique, or discuss the task. "
    "Return only the requested translation or required structured output, "
    "with no preamble or reasoning text."
)
OPENCODE_GO_CHAT_MODELS = {
    "glm-5.3-flash",
    "glm-5.3",
    "glm-5.2",
    "glm-5.1",
    "kimi-k3",
    "kimi-k2.7-code",
    "kimi-k2.6",
    "longcat-2.0",
    "deepseek-v4.1-flash",
    "deepseek-v4-pro",
    "deepseek-v4-flash",
    "deepseek-v4-flash-vision-exp",
    "mimo-v2.5",
    "mimo-v2.5-pro",
    "hy4-preview",
    "hy3",
}
OPENCODE_GO_MESSAGES_MODELS = {
    "minimax-m3",
    "minimax-m2.7",
    "minimax-m2.5",
    "qwen3.8-max",
    "qwen3.8-flash",
    "qwen3.7-max",
    "qwen3.7-plus",
    "qwen3.6-plus",
    "union-alpha",
}
OPENCODE_GO_RESPONSES_MODELS = {
    "grok-4.6",
    "gpt-5.6-luna",
    "muse-spark-1.3-contributor",
    "muse-spark-1.2-contributor",
}
OPENCODE_GO_MODELS = sorted(
    OPENCODE_GO_CHAT_MODELS
    | OPENCODE_GO_MESSAGES_MODELS
    | OPENCODE_GO_RESPONSES_MODELS
)
MAGPIE_APP_ID = "magpie-mtooltranslator"
SUPPORTED_PROTOCOLS = ("chat_completions", "messages", "responses")


class APIRequestError(requests.HTTPError):
    """HTTP failure annotated for provider-neutral retry and fallback policy."""

    def __init__(self, message: str, *, response: requests.Response, body: str = "") -> None:
        super().__init__(message, response=response)
        self.status_code = int(response.status_code)
        self.response_body = body
        self.retry_after_seconds = _retry_after_seconds(
            str(response.headers.get("Retry-After", ""))
            if getattr(response, "headers", None) is not None
            else ""
        )
        lowered = body.lower()
        self.quota_exhausted = self.status_code == 429 and any(marker in lowered for marker in (
            "gousagelimiterror",
            "monthly usage limit",
            "quota exceeded",
            "insufficient_quota",
            "no credits remaining",
            "credit_balance_exhausted",
        ))
        self.retryable = (
            self.status_code >= 500 or self.status_code in {408, 409, 425, 429}
        ) and not self.quota_exhausted
        self.content_rejected = self.status_code == 400 and any(marker in lowered for marker in (
            "datainspectionfailed",
            "inappropriate content",
            "content policy",
            "content_filter",
        ))


def _retry_after_seconds(
    value: str,
    *,
    now: datetime | None = None,
) -> float | None:
    """Parse an RFC Retry-After delay-seconds or HTTP-date value."""
    rendered = str(value or "").strip()
    if not rendered:
        return None
    if rendered.isdigit():
        return float(rendered)
    try:
        target = parsedate_to_datetime(rendered)
    except (TypeError, ValueError, OverflowError):
        return None
    if target.tzinfo is None:
        target = target.replace(tzinfo=timezone.utc)
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return max(0.0, (target - current).total_seconds())


def _raise_for_status_with_body(resp: requests.Response, *, secret: str = "") -> None:
    if 300 <= getattr(resp, "status_code", 200) < 400:
        raise ModelConfigurationError("模型服务返回重定向，请填写最终的 API 服务地址")
    try:
        resp.raise_for_status()
    except requests.HTTPError as exc:
        body = (resp.text or "").strip()
        if secret:
            body = body.replace(secret, "[redacted]")
        body = body[:500]
        message = str(exc).replace(secret, "[redacted]") if secret else str(exc)
        if body:
            message += f"; response body: {body}"
        raise APIRequestError(message, response=resp, body=body) from exc


def _api_config() -> dict[str, Any]:
    return third_party_api_config()


def _api_key(cfg: dict[str, Any]) -> str:
    env_name = str(cfg.get("api_key_env") or "THIRD_PARTY_API_KEY")
    key = os.environ.get(env_name, "")
    if key:
        return key
    return str(cfg.get("api_key") or "")


def _connection_key(cfg: dict[str, Any], base_url: str, *, explicit: bool = False) -> str:
    preset = str(cfg.get("preset") or "")
    local = allow_keyless_api(preset, base_url)
    # Local profiles must not borrow a different provider's environment key.
    # Explicit discovery also runs before profile activation or persistence.
    key = str(cfg.get("api_key") or "") if explicit or local else _api_key(cfg)
    if key.strip():
        return key.strip()
    if not local:
        raise ModelConfigurationError("Third-party API key is not configured")
    return MAGPIE_APP_ID if preset == "magpie" else ""


def _base_url(cfg: dict[str, Any]) -> str:
    base_url = str(os.environ.get("THIRD_PARTY_API_BASE_URL") or cfg.get("base_url") or "").rstrip("/")
    if not base_url and _api_style(cfg) == "opencode_go":
        return OPENCODE_GO_BASE_URL
    if not base_url:
        return str(provider_preset(str(cfg.get("preset") or "")).get("base_url") or "")
    return base_url


def _api_style(cfg: dict[str, Any]) -> str:
    style = str(os.environ.get("THIRD_PARTY_API_STYLE") or cfg.get("style") or "openai")
    return style.strip().lower().replace("-", "_")


def _api_model_id(model: str) -> str:
    model = (model or "").strip()
    if model.startswith("opencode-go/"):
        return model.split("/", 1)[1]
    return model


def _persist_thinking_mode(model: str, mode: str) -> None:
    """Best-effort persistence of a provider capability discovered at runtime."""
    try:
        from app.services.model_status import record_model_thinking_mode

        record_model_thinking_mode(f"api:{_api_model_id(model)}", mode)
    except Exception:
        # Translation must not fail because capability bookkeeping failed.
        return


def _stored_thinking_mode(model: str) -> str:
    try:
        from app.services.model_status import model_thinking_mode

        return model_thinking_mode(f"api:{_api_model_id(model)}")
    except Exception:
        return ""


def _request_headers(key: str, *, style: str, auth_header: str = "Authorization") -> dict[str, str]:
    """Build provider headers, including the current OpenCode Go session key."""
    headers = {"Content-Type": "application/json"}
    if key:
        headers[auth_header] = f"Bearer {key}" if auth_header == "Authorization" else key
    if style == "opencode_go":
        # OpenCode Go requires this header for request routing.  Keep the
        # identifier bounded to one physical request so a failed request
        # cannot be replayed as an accidental continuation.
        headers["x-opencode-session"] = str(uuid.uuid4())
    return headers


def _endpoint_url(base_url: str, endpoint: str) -> str:
    return f"{normalize_api_base_url(base_url)}/{endpoint.lstrip('/')}"


def _endpoint_for_model(cfg: dict[str, Any], model: str) -> str:
    protocol = model_protocol(cfg, model)
    return {
        "chat_completions": "chat/completions",
        "messages": "messages",
        "responses": "responses",
    }[protocol]


def _normalize_protocol(value: Any) -> str:
    return protocol_selection.normalize_protocol(value)


def _provider_protocol_hint(style: str, model_id: str) -> str:
    if style in ("anthropic", "messages"):
        return "messages"
    if style in ("response", "responses"):
        return "responses"
    if style == "opencode_go":
        if model_id in OPENCODE_GO_RESPONSES_MODELS:
            return "responses"
        if model_id in OPENCODE_GO_MESSAGES_MODELS:
            return "messages"
    return "chat_completions"


def model_protocol(cfg: dict[str, Any], model: str) -> str:
    """Resolve a model's wire protocol from its current connection evidence."""
    style = _api_style(cfg)
    model_id = _api_model_id(model)
    automatic = protocol_selection.automatic_protocols(cfg)
    overrides = cfg.get("model_protocols") or {}
    if not automatic and isinstance(overrides, dict):
        override = _normalize_protocol(overrides.get(model_id))
        if override in SUPPORTED_PROTOCOLS:
            return override
    try:
        from app.services.model_status import model_protocol as stored_model_protocol

        stored = _normalize_protocol(stored_model_protocol(f"api:{model_id}"))
    except Exception:
        stored = ""
    hint = _provider_protocol_hint(style, model_id)
    if automatic:
        return protocol_selection.protocol_candidates(cfg, model_id, stored=stored, provider_hint=hint)[0]
    return stored if stored in SUPPORTED_PROTOCOLS else hint


def _persist_model_protocol(model: str, protocol: str) -> None:
    try:
        from app.services.model_status import record_model_protocol

        record_model_protocol(f"api:{_api_model_id(model)}", protocol)
    except Exception:
        return


def _is_explicit_protocol_mismatch(exc: Exception) -> bool:
    return protocol_selection.explicit_protocol_mismatch(exc)


def _should_try_next_protocol(exc: Exception, *, exhaustive_probe: bool, strict: bool = False) -> bool:
    if strict and isinstance(exc, (requests.Timeout, requests.ConnectionError, TimeoutError)):
        return False
    return protocol_selection.may_change_protocol(exc, strict=strict, exhaustive_probe=exhaustive_probe)


def _protocol_for_request(
    cfg: dict[str, Any], model: str, protocol_override: str | None,
) -> tuple[str, bool]:
    """Keep old direct-call overrides available only in explicit legacy mode."""
    if protocol_selection.automatic_protocols(cfg):
        return model_protocol(cfg, model), True
    override = _normalize_protocol(protocol_override)
    if override == "auto":
        clean_cfg = dict(cfg)
        configured = dict(cfg.get("model_protocols") or {})
        configured.pop(_api_model_id(model), None)
        clean_cfg["model_protocols"] = configured
        return model_protocol(clean_cfg, model), True
    if override in SUPPORTED_PROTOCOLS:
        return override, False
    explicitly_configured = _api_model_id(model) in dict(cfg.get("model_protocols") or {})
    return model_protocol(cfg, model), not explicitly_configured


def _build_user_text(text: str, terminology: Any = None) -> str:
    if not terminology:
        return text
    term_lines: list[str] = []
    if isinstance(terminology, dict):
        term_lines = [f"{src} -> {tgt}" for src, tgt in terminology.items()]
    elif isinstance(terminology, list):
        for item in terminology:
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                term_lines.append(f"{item[0]} -> {item[1]}")
            elif isinstance(item, str):
                term_lines.append(item)
    elif isinstance(terminology, str):
        term_lines.append(terminology)
    if term_lines:
        return "Terminology:\n" + "\n".join(term_lines) + "\n\nText:\n" + text
    return text


def _build_messages(text: str, system_prompt: str = "", terminology: Any = None) -> list[dict[str, str]]:
    messages: list[dict[str, str]] = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": _build_user_text(text, terminology=terminology)})
    return messages


def _translation_system_prompt(system_prompt: str, thinking_mode: str) -> str:
    if thinking_mode != "low":
        return system_prompt
    if LOW_THINKING_TRANSLATION_SUFFIX.strip() in system_prompt:
        return system_prompt
    return f"{system_prompt}{LOW_THINKING_TRANSLATION_SUFFIX}" if system_prompt else LOW_THINKING_TRANSLATION_SUFFIX.lstrip()


def list_models() -> list[dict[str, Any]]:
    cfg = _api_config()
    models = cfg.get("models") or []
    if not models and _api_style(cfg) == "opencode_go":
        models = OPENCODE_GO_MODELS
    result = []
    metadata = cfg.get("model_endpoints") or {}
    for model in models:
        item = {"name": str(model), "provider": "api"}
        endpoints = protocol_selection.normalize_endpoint_types(metadata.get(str(model))) if isinstance(metadata, dict) else []
        if endpoints:
            item["supported_endpoint_types"] = endpoints
        result.append(item)
    return result


def discover_models(timeout: int = 30, *, config: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Read the model catalog without inference, profile mutation or credential inheritance."""
    from translation.endpoint_types import non_text_outputs

    if config is None:
        cfg = _api_config()
        base_url, style = _base_url(cfg), _api_style(cfg)
    else:
        cfg = dict(config)
        preset = provider_preset(str(cfg.get("preset") or ""))
        base_url = str(cfg.get("base_url") or preset.get("base_url") or "").strip()
        style = str(cfg.get("style") or preset.get("style") or "openai").lower()
    if not base_url:
        raise ModelConfigurationError("API Base URL is not configured")
    key = _connection_key(cfg, base_url, explicit=config is not None)
    headers: dict[str, str] = {}
    if style in ("anthropic", "messages"):
        headers["anthropic-version"] = str(cfg.get("anthropic_version") or "2023-06-01")
        if key:
            headers["x-api-key"] = key
    elif key:
        headers = {"Authorization": f"Bearer {key}"}
    response = transport_request(
        "api", "get", _endpoint_url(base_url, "models"),
        headers=headers, timeout=(min(10, timeout), timeout), allow_redirects=False,
    )
    _raise_for_status_with_body(response, secret=key)
    try:
        raw_models = response.json()
    except ValueError as exc:
        raise ModelConfigurationError("模型目录返回非 JSON 内容，请检查 API 地址及路径") from exc
    for _ in range(2):
        if not isinstance(raw_models, dict):
            break
        raw_models = raw_models.get("data") or raw_models.get("models") or []
    if not isinstance(raw_models, list):
        raise ModelConfigurationError("服务返回的模型目录格式无法识别，可手动填写模型 ID")
    models: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw_models:
        if isinstance(item, str):
            name = item
        elif isinstance(item, dict):
            name = item.get("id") or item.get("name") or item.get("model")
        else:
            name = ""
        rendered = name.strip() if isinstance(name, str) else ""
        if cfg.get("preset") == "gemini":
            rendered = rendered.removeprefix("models/")
        if rendered and rendered not in seen:
            seen.add(rendered)
            model_info = {"name": rendered, "provider": "api"}
            endpoints = protocol_selection.catalog_endpoint_types(item)
            if endpoints:
                model_info["supported_endpoint_types"] = endpoints
            outputs = non_text_outputs(item)
            if outputs:
                model_info["non_text_outputs"] = outputs
            models.append(model_info)
    if not models:
        raise RuntimeError("Provider returned an empty model catalog")
    return models


def _post_inference(
    cfg: dict[str, Any], model_id: str, url: str, headers: dict[str, str],
    payload: dict[str, Any], timeout: int, key: str,
) -> dict[str, Any]:
    """Record one physical request and keep a configured profile on its selected endpoint."""
    options = {"allow_redirects": False} if cfg.get("preset") else {}
    request_started = token_usage.record_request_start("api", model_id)
    try:
        resp = transport_request(
            "api", "post", url, headers=headers, json=payload, timeout=(10, timeout), **options,
        )
    finally:
        token_usage.record_response_received("api", model_id, request_started)
    _raise_for_status_with_body(resp, secret=key)
    data = resp.json()
    if not isinstance(data, dict):
        raise RuntimeError("模型服务返回格式异常，请检查接口协议")
    token_usage.record("api", model_id, data.get("usage"))
    return data


def _chat_provider_options(cfg: dict[str, Any], payload: dict[str, Any]) -> None:
    """Use provider-specific fields only for the preset that documents them."""
    preset = cfg.get("preset")
    model = str(payload["model"]).lower()
    if preset == "moonshot" and model.startswith(("kimi-k2", "kimi-k3")):
        # Kimi's sampling settings can be fixed by the model and reasoning mode.
        payload.pop("temperature", None)
        payload.pop("top_p", None)
    if not cfg.get("disable_thinking", True):
        return
    if preset == "deepseek" or (
        preset == "zhipu" and model.startswith(("glm-4.5", "glm-4.6", "glm-4.7", "glm-5"))
    ):
        payload["thinking"] = {"type": "disabled"}
    elif preset in {"dashscope", "siliconflow"} and "thinking" not in model:
        if model.removeprefix("qwen/").startswith(("qwen3", "qwen4", "qwen-plus", "qwen-flash")):
            payload["enable_thinking"] = False
    elif preset == "gemini":
        if model.startswith("gemini-2.5-flash"):
            payload["reasoning_effort"] = "none"
        elif model.startswith(("gemini-2.5-pro", "gemini-3", "gemini-4")):
            payload["reasoning_effort"] = "low"


def _openai_translate_once(
    cfg: dict[str, Any],
    base_url: str,
    key: str,
    model: str,
    text: str,
    system_prompt: str = "",
    terminology: Any = None,
    timeout: int = 60,
    options: dict[str, Any] | None = None,
    response_format: Any = None,
    thinking_mode: str = "disabled",
) -> str:
    url = _endpoint_url(base_url, "chat/completions")
    headers = _request_headers(key, style=_api_style(cfg))
    model_id = _api_model_id(model) if _api_style(cfg) == "opencode_go" else model
    payload: dict[str, Any] = {
        "model": model_id,
        "messages": _build_messages(
            text,
            system_prompt=_translation_system_prompt(system_prompt, thinking_mode),
            terminology=terminology,
        ),
        "temperature": 0,
    }
    if options:
        if "temperature" in options:
            payload["temperature"] = options["temperature"]
        if "num_predict" in options:
            payload["max_tokens"] = options["num_predict"]
        for key_name in ("top_p", "frequency_penalty", "presence_penalty", "seed"):
            if key_name in options:
                payload[key_name] = options[key_name]
    if response_format:
        payload["response_format"] = response_format
    if _api_style(cfg) == "opencode_go":
        payload["reasoning_effort"] = (
            OPENCODE_GO_LOW_REASONING_EFFORT
            if thinking_mode == "low"
            else "none"
        )
    elif cfg.get("preset") == "opendesign_go" and cfg.get("disable_thinking", True):
        payload["reasoning_effort"] = "none"
    else:
        _chat_provider_options(cfg, payload)

    data = _post_inference(cfg, model_id, url, headers, payload, timeout, key)
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError("Third-party API returned no choices")
    message = choices[0].get("message") or {}
    raw = message.get("content")
    if isinstance(raw, list):
        content = "".join(
            str(part.get("text") or "") for part in raw
            if isinstance(part, dict) and part.get("type") in {"text", "output_text"}
        ).strip()
    else:
        content = raw.strip() if isinstance(raw, str) else ""
    if not content:
        raise RuntimeError("Third-party API returned empty content")
    return content


def _anthropic_translate_once(
    cfg: dict[str, Any],
    base_url: str,
    key: str,
    model: str,
    text: str,
    system_prompt: str = "",
    terminology: Any = None,
    timeout: int = 60,
    options: dict[str, Any] | None = None,
    thinking_mode: str = "disabled",
) -> str:
    url = _endpoint_url(base_url, "messages")
    headers = _request_headers(key, style=_api_style(cfg), auth_header="x-api-key")
    headers.update({
        "anthropic-version": str(cfg.get("anthropic_version") or "2023-06-01"),
    })
    model_id = _api_model_id(model) if _api_style(cfg) == "opencode_go" else model
    payload: dict[str, Any] = {
        "model": model_id,
        "messages": [{"role": "user", "content": _build_user_text(text, terminology=terminology)}],
        "max_tokens": 2048,
        "temperature": 0,
    }
    if system_prompt:
        payload["system"] = _translation_system_prompt(system_prompt, thinking_mode)
    if _api_style(cfg) == "opencode_go":
        payload["thinking"] = (
            {"type": "enabled", "budget_tokens": OPENCODE_GO_LOW_THINKING_BUDGET}
            if thinking_mode == "low"
            else {"type": "disabled"}
        )
    elif cfg.get("preset") == "opendesign_go" and cfg.get("disable_thinking", True):
        payload["thinking"] = {"type": "disabled"}
    if options:
        if "temperature" in options:
            payload["temperature"] = options["temperature"]
        if "num_predict" in options:
            payload["max_tokens"] = options["num_predict"]
        for key_name in ("top_p",):
            if key_name in options:
                payload[key_name] = options[key_name]

    if cfg.get("preset") == "anthropic_official":
        # Current Claude models reject non-default sampling parameters.
        payload.pop("temperature", None)
        payload.pop("top_p", None)
    data = _post_inference(cfg, model_id, url, headers, payload, timeout, key)
    blocks = data.get("content") or []
    if isinstance(blocks, str):
        content = blocks.strip()
    elif isinstance(blocks, list):
        content = "".join(str(block.get("text") or "") for block in blocks if isinstance(block, dict)).strip()
    else:
        content = ""
    if not content:
        raise RuntimeError("Third-party API returned empty content")
    return content


def _responses_translate_once(
    cfg: dict[str, Any],
    base_url: str,
    key: str,
    model: str,
    text: str,
    system_prompt: str = "",
    terminology: Any = None,
    timeout: int = 60,
    options: dict[str, Any] | None = None,
    response_format: Any = None,
    thinking_mode: str = "disabled",
) -> str:
    url = _endpoint_url(base_url, "responses")
    headers = _request_headers(key, style=_api_style(cfg))
    model_id = _api_model_id(model) if _api_style(cfg) == "opencode_go" else model
    payload: dict[str, Any] = {
        "model": model_id,
        "input": _build_user_text(text, terminology=terminology),
    }
    if system_prompt:
        payload["instructions"] = _translation_system_prompt(system_prompt, thinking_mode)
    if options and options.get("num_predict"):
        payload["max_output_tokens"] = int(options["num_predict"])
    else:
        payload["max_output_tokens"] = 2048
    if response_format:
        payload["text"] = {"format": response_format}
    if _api_style(cfg) == "opencode_go":
        payload["reasoning"] = {
            "effort": OPENCODE_GO_LOW_REASONING_EFFORT
            if thinking_mode == "low"
            else "none"
        }
    elif cfg.get("preset") == "opendesign_go" and cfg.get("disable_thinking", True):
        payload["reasoning"] = {"effort": "none"}

    if cfg.get("preset") == "openai_official":
        payload["store"] = False
    data = _post_inference(cfg, model_id, url, headers, payload, timeout, key)
    content = str(data.get("output_text") or "").strip()
    if not content:
        pieces: list[str] = []
        for item in data.get("output") or []:
            if not isinstance(item, dict):
                continue
            for block in item.get("content") or []:
                if isinstance(block, dict) and block.get("type") in {"output_text", "text"}:
                    pieces.append(str(block.get("text") or ""))
        content = "".join(pieces).strip()
    if not content:
        raise RuntimeError("Third-party Responses API returned empty content")
    return content


def _translate_with_protocol(
    protocol: str,
    cfg: dict[str, Any],
    base_url: str,
    key: str,
    model: str,
    text: str,
    *,
    system_prompt: str,
    terminology: Any,
    timeout: int,
    options: dict[str, Any] | None,
    response_format: Any,
    thinking_mode: str,
) -> str:
    if protocol == "messages":
        return _anthropic_translate_once(
            cfg, base_url, key, model, text,
            system_prompt=system_prompt, terminology=terminology,
            timeout=timeout, options=options, thinking_mode=thinking_mode,
        )
    if protocol == "responses":
        return _responses_translate_once(
            cfg, base_url, key, model, text,
            system_prompt=system_prompt, terminology=terminology,
            timeout=timeout, options=options, response_format=response_format,
            thinking_mode=thinking_mode,
        )
    return _openai_translate_once(
        cfg, base_url, key, model, text,
        system_prompt=system_prompt, terminology=terminology,
        timeout=timeout, options=options, response_format=response_format,
        thinking_mode=thinking_mode,
    )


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
    if not text or not text.strip():
        return ""

    cfg = _api_config()
    base_url = _base_url(cfg)
    if not base_url:
        raise ModelConfigurationError("Third-party API base_url is not configured")
    key = _connection_key(cfg, base_url)

    strict_auto = protocol_selection.automatic_protocols(cfg)
    is_opencode_go = _api_style(cfg) == "opencode_go"
    stored_mode = _stored_thinking_mode(model) if is_opencode_go else ""
    preferred_mode = stored_mode if stored_mode in {"disabled", "low"} else "disabled"
    # Two attempts with the current mode, then one bounded fallback with the
    # lowest known thinking setting.  A model previously discovered to need
    # thinking is never silently switched back to disabled thinking.
    modes = (
        (["low", "low", "low"] if preferred_mode == "low"
         else ["disabled", "disabled", "low"])
        if is_opencode_go and not strict_auto
        else [preferred_mode]
    )
    preferred_protocol, automatic_selection = _protocol_for_request(
        cfg, model, protocol_override
    )
    manual_selection = not automatic_selection
    protocol_candidates = [preferred_protocol]
    if automatic_selection:
        protocol_candidates = protocol_selection.protocol_candidates(
            cfg, _api_model_id(model), stored=preferred_protocol,
            provider_hint=_provider_protocol_hint(_api_style(cfg), _api_model_id(model)),
        ) if strict_auto else [preferred_protocol, *(
            protocol for protocol in SUPPORTED_PROTOCOLS if protocol != preferred_protocol
        )]

    last_error: Exception | None = None
    attempted_protocols: list[str] = []
    for protocol in protocol_candidates:
        attempted_protocols.append(protocol)
        advance_protocol = False
        for thinking_mode in modes:
            check_cancelled()
            try:
                output = _translate_with_protocol(
                    protocol, cfg, base_url, key, model, text,
                    system_prompt=system_prompt, terminology=terminology,
                    timeout=timeout, options=options, response_format=response_format,
                    thinking_mode=thinking_mode,
                )
                with operation_commit():
                    if automatic_selection:
                        _persist_model_protocol(model, protocol)
                    if is_opencode_go and thinking_mode == "low" and stored_mode != "low":
                        _persist_thinking_mode(model, "low")
                return output
            except Exception as exc:
                check_cancelled()
                last_error = exc
                # Legacy thinking-mode discovery is unrelated to auth,
                # quota, congestion or transport failures. The scheduler
                # owns backoff and retry limits for these requests.
                status = getattr(exc, "status_code", None)
                if (
                    status in {401, 402, 403, 408, 409, 425, 429}
                    or (isinstance(status, int) and status >= 500)
                    or getattr(exc, "quota_exhausted", False)
                    or getattr(exc, "content_rejected", False)
                    or isinstance(exc, (requests.Timeout, requests.ConnectionError, TimeoutError))
                ):
                    break
                if automatic_selection and _should_try_next_protocol(
                    exc, exhaustive_probe=probe_all_protocols, strict=strict_auto
                ):
                    suggested = protocol_selection.suggested_protocol(exc) if strict_auto else ""
                    if suggested in protocol_candidates and suggested not in attempted_protocols:
                        index = protocol_candidates.index(protocol)
                        protocol_candidates.remove(suggested)
                        protocol_candidates.insert(index + 1, suggested)
                    advance_protocol = True
                    break
                if strict_auto:
                    break
                continue

        if manual_selection:
            break
        if advance_protocol:
            continue
        break

    if last_error is None:
        last_error = RuntimeError("Third-party API translation failed")
    try:
        last_error.protocol_attempts = tuple(attempted_protocols)
    except Exception:
        pass
    raise last_error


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
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            return translate_once(
                model,
                text,
                system_prompt=system_prompt,
                terminology=terminology,
                timeout=timeout,
                options=options,
                think=think,
                response_format=response_format,
            )
        except Exception as exc:
            last_error = exc
            if getattr(exc, "retryable", True) is False:
                break
            if attempt < 2:
                retry_after = getattr(exc, "retry_after_seconds", None)
                delay = retry_after if retry_after is not None else 2 ** attempt
                time.sleep(max(0.0, float(delay)))
    raise last_error or RuntimeError("Third-party API translation failed")


__all__ = [
    "APIRequestError",
    "OPENCODE_GO_MODELS",
    "OPENCODE_GO_RESPONSES_MODELS",
    "connection_scope",
    "discover_models",
    "list_models",
    "model_protocol",
    "translate",
    "translate_once",
]
