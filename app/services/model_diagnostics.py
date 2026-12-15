"""Classify failed model probes without exposing provider messages or credentials."""

from __future__ import annotations

import json
import re
from typing import Any


# Only these static strings are displayed or saved for new errors. Provider
# messages can include the request URL, a token, the prompt or an account ID.
_REASONS = {
    "quota_exhausted": ("额度用尽", "请核对上游账号的余额与用量上限，恢复额度后再测，或切换模型。"),
    "rate_limited": ("请求限流", "请稍后重试。频繁限流时可降低并发。"),
    "region_restricted": ("地区限制", "服务商限制了当前地区的访问，请选择本地区可用的模型。"),
    "authentication": ("认证失败", "请检查当前连接的密钥或重新登录。使用网关时也请检查上游账号。"),
    "permission": ("访问受限", "请确认当前账号和密钥有权使用此模型。"),
    "model_not_found": ("找不到模型", "请刷新模型目录，核对完整的模型 ID 与账号权限。"),
    "upstream_not_found": ("上游 404", "网关报告上游资源未找到，请核对上游服务地址、接口路径和模型 ID。"),
    "endpoint_not_found": ("接口或模型 404", "请检查服务地址、接口路径和模型 ID，再刷新目录。"),
    "protocol": ("协议不兼容", "请检查服务的接口类型和模型支持的请求格式。"),
    "configuration": ("配置异常", "请检查当前连接的服务地址、认证设置和模型 ID。"),
    "request_invalid": ("参数异常", "服务拒绝了请求参数，请检查模型、接口和所选选项。"),
    "content_restricted": ("内容限制", "服务拒绝了本次测试内容。可以单独检查普通连接。"),
    "sample_failed": ("样本未通过", "模型已返回内容，结果未达到本项测试要求。可查看普通连接结果。"),
    "timeout": ("请求超时", "响应超时。请确认模型已加载，稍后重试。"),
    "network": ("连接失败", "请检查服务是否已启动、连接地址和网络，恢复后再试。"),
    "service_unavailable": ("服务异常", "模型服务或上游网关暂时异常，请稍后重试。"),
    "empty_response": ("返回为空", "服务没有返回可用文本，请检查接口格式和模型输出设置。"),
    "unknown": ("测试失败", "请检查服务地址、模型和账号状态，再单独测试此模型。"),
}
_TRANSIENT = {"timeout", "network", "rate_limited", "service_unavailable"}
# Error type and code are untrusted provider data too. Do not pass through an
# arbitrary string just because it looks like an identifier.
_SAFE_FIELDS = frozenset({
    "insufficient_quota", "credit_balance_exhausted", "insufficient_balance",
    "billing_hard_limit_reached", "quota_exceeded", "rate_limit_error",
    "rate_limit_exceeded", "too_many_requests", "RegionError",
    "unsupported_country_region_territory", "region_restricted", "unsupported_region",
    "model_not_found", "upstream_error", "not_found_error", "invalid_api_key",
    "authentication_error", "permission_denied", "permission_error",
    "invalid_request_error", "invalid_argument", "invalid_parameter", "api_error",
    "server_error", "service_unavailable", "overloaded_error", "resource_exhausted",
    "content_filter", "content_policy_violation", "safety_policy", "DataInspectionFailed",
    "unsupported_protocol", "unsupported_endpoint", "ModelConfigurationError",
    "APIRequestError", "ConnectionError", "ConnectTimeout", "ReadTimeout", "Timeout", "request_error",
    "TimeoutError", "SSLError", "HTTPError", "ProxyError", "RuntimeError", "ValueError",
})


def public_error_field(value: Any) -> str:
    """Return a known public error identifier, or omit arbitrary service data."""
    return value if isinstance(value, str) and value in _SAFE_FIELDS else ""


def _http_status(value: Any) -> int | None:
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) == 3:
        value = int(value)
    return value if type(value) is int and 100 <= value <= 599 else None


def _reason_code(record: dict) -> str:
    status = _http_status(record.get("http_status"))
    text = " ".join(str(record.get(k) or "")[:4096] for k in (
        "provider_error_code", "provider_error_type", "error_summary",
    )).casefold()
    # A URL can contain misleading words such as "timeout" or "invalid_api_key".
    text = re.sub(r"https?://[^\s\"']+", " ", text)

    def has(*phrases: str) -> bool:
        return any(phrase in text for phrase in phrases)

    # Some gateways flatten quota errors into 429/rate_limit_error. A retry
    # cannot restore exhausted credits. Likewise a bare 403 is not a region ban.
    if status == 402 or has(
        "no credits remaining", "credit_balance_exhausted", "insufficient_quota",
        "insufficient credits", "insufficient_balance", "insufficient balance",
        "balance is too low", "billing_hard_limit", "monthly usage limit",
        "gousagelimiterror", "exceeded your current quota", "余额不足", "额度用尽", "配额耗尽",
    ):
        return "quota_exhausted"
    if has("regionerror", "unsupported_country", "unsupported_region", "region_restricted",
           "not available in your country", "not available in your region", "地区限制", "地区不可用"):
        return "region_restricted"
    if status == 401 or has("invalid_api_key", "authentication_error", "invalid api key", "invalid key", "密钥无效"):
        return "authentication"
    if has("content_filter", "content policy", "content_policy", "safety_policy",
           "datainspectionfailed", "inappropriate content", "内容审核"):
        return "content_restricted"
    if status == 403 or has("permission_error", "permission_denied"):
        return "permission"
    if has("model_not_found", "model not found", "requested model was not found", "模型不存在"):
        return "model_not_found"
    if status == 404 and has("upstream_error"):
        return "upstream_not_found"
    if has("unsupported_protocol", "unsupported endpoint", "unsupported_endpoint",
           "not supported for format", "does not support this protocol", "接口协议", "非 json"):
        return "protocol"
    if status == 404:
        return "endpoint_not_found"
    if status == 429 or has("too many requests", "rate_limit", "请求限流"):
        return "rate_limited"
    if status in {408, 504} or has("timeout", "timed out", "超时"):
        return "timeout"
    if (status and status >= 500) or has("overloaded_error", "service_unavailable"):
        return "service_unavailable"
    if has("connectionerror", "proxyerror", "sslerror", "connection refused", "无法连接", "连接失败"):
        return "network"
    if has("modelconfigurationerror", "not configured", "配置异常"):
        return "configuration"
    if has("empty content", "no choices", "empty response", "空响应", "返回为空"):
        return "empty_response"
    if status in {400, 405, 413, 415, 422}:
        return "request_invalid"
    if record.get("status") == "restricted":
        return "sample_failed"
    return "unknown"


def diagnose_test(record: dict) -> dict:
    """Classify a historical test or restore a saved diagnosis from its code."""
    if record.get("status") not in ("error", "unavailable", "restricted", "failed"):
        return {}
    code = record.get("reason_code")
    if not isinstance(code, str) or code not in _REASONS:
        code = _reason_code(record)
    label, detail = _REASONS[code]
    return {"reason_code": code, "reason_label": label, "reason_detail": detail, "retryable": code in _TRANSIENT}


def _error_fields(body: Any) -> dict:
    if isinstance(body, (bytes, str)):
        try:
            body = json.loads(body[:16384])
        except (ValueError, RecursionError):
            return {}
    if not isinstance(body, dict):
        return {}
    error = body.get("error")
    return error if isinstance(error, dict) else body


def analyze_error(exc: Exception) -> dict:
    """Return persistable diagnostics for a fresh model test failure."""
    cause = exc.__cause__ or exc
    response = getattr(exc, "response", None)
    if response is None:
        response = getattr(cause, "response", None)
    status = (
        _http_status(getattr(exc, "status_code", None))
        or _http_status(getattr(response, "status_code", None))
        or _http_status(getattr(cause, "status_code", None))
    )
    body = getattr(exc, "response_body", None) or getattr(cause, "response_body", None) or ""
    fields = _error_fields(body)
    kind = str(fields.get("type") or type(exc).__name__)
    code = str(fields.get("code") or "")
    message = str(fields.get("message") or body or exc)[:4096]
    if getattr(exc, "content_rejected", False):
        message += " content_filter"
    # The transport's quota flag can also cover short-window provider limits.
    # Preserve their retryability when the concrete error gives a reset window.
    if getattr(exc, "quota_exhausted", False) and not re.search(
        r"\bper (?:second|minute|hour)\b|retry (?:after|in)\b|retry[-_]after", message, re.I,
    ):
        message += " insufficient_quota"
    diagnostic = diagnose_test({
        "status": "error", "http_status": status,
        "provider_error_type": kind, "provider_error_code": code, "error_summary": message,
    })
    return {
        "http_status": status,
        "provider_error_type": public_error_field(kind) or "request_error",
        "provider_error_code": public_error_field(code),
        "error_summary": diagnostic["reason_detail"],
        **diagnostic,
    }
