"""Distinguish an unavailable service from a rejected translation candidate."""

from __future__ import annotations

from translation.checkpoint.live import COMMIT_LOCK, current_rows


_MESSAGES = {
    "quota_exhausted": "模型额度已耗尽，请补充额度或切换模型后继续",
    "authentication": "模型认证或访问权限异常，请检查账号、密钥和模型权限后继续",
    "region_restricted": "服务限制了当前地区的访问，请切换可用模型后继续",
    "model_not_found": "找不到模型或服务地址，请核对模型 ID 和连接后继续",
    "configuration_error": "模型配置异常，请检查服务地址、协议和模型后继续",
    "service_unavailable": "模型服务暂时不可用，请检查连接或稍后继续",
    "budget_exceeded": "已到达本次翻译预算，请调整预算后继续",
}


class TranslationInterrupted(RuntimeError):
    """A resumable service failure. Never include raw provider response bodies."""
    retryable = False
    configuration_error = True

    def __init__(self, reason_code: str, message: str = "") -> None:
        self.reason_code = reason_code
        super().__init__(message or _MESSAGES[reason_code])


def service_error(error: Exception, *, exhausted: bool = False) -> TranslationInterrupted | None:
    """Recognize permanent failures or a transport failure after allowed retries."""
    if isinstance(error, TranslationInterrupted):
        return error
    if getattr(error, "budget_exceeded", False):
        return TranslationInterrupted("budget_exceeded", str(error))
    status = getattr(error, "status_code", None)
    if status is None:
        status = getattr(getattr(error, "response", None), "status_code", None)
    if status is None and (cause := error.__cause__):
        status = getattr(getattr(cause, "response", None), "status_code", None)
    if getattr(error, "quota_exhausted", False) or status == 402:
        return TranslationInterrupted("quota_exhausted")
    if status == 401:
        return TranslationInterrupted("authentication")
    if getattr(error, "content_rejected", False):
        return None
    if status in (400, 403, 404, 429):
        body = str(getattr(error, "response_body", "") or error).casefold()
        if any(marker in body for marker in (
            "insufficient_quota", "insufficient_balance", "insufficient credits", "insufficient balance",
            "no credits remaining", "balance is too low", "billing_hard_limit", "exceeded your current quota",
            "余额不足", "额度用尽", "配额耗尽",
        )):
            return TranslationInterrupted("quota_exhausted")
        if any(marker in body for marker in (
            "unsupported_country", "region_restricted", "unsupported_region", "regionerror",
            "not available in your country", "not available in your region", "地区限制", "地区不可用",
        )):
            return TranslationInterrupted("region_restricted")
        if any(marker in body for marker in (
            "content_filter", "content policy", "content_policy", "safety_policy", "datainspectionfailed",
        )):
            return None
        if status == 404 or "model_not_found" in body or "model not found" in body:
            return TranslationInterrupted("model_not_found")
        if status == 403 or "invalid_api_key" in body or "authentication_error" in body:
            return TranslationInterrupted("authentication")
    if getattr(error, "configuration_error", False):
        if "模型不存在" in str(error):
            return TranslationInterrupted("model_not_found")
        return TranslationInterrupted("configuration_error")
    if exhausted and (
        isinstance(error, (ConnectionError, TimeoutError))
        or (isinstance(error, OSError) and status is None)
        or (isinstance(status, int) and (status >= 500 or status in {408, 425, 429}))
    ):
        return TranslationInterrupted("service_unavailable")
    return None


def interrupt(error: Exception, *, exhausted: bool = False) -> TranslationInterrupted | None:
    """Stop future admissions; threads already sending requests may still succeed."""
    live = current_rows()
    if live is None:
        return None
    reason = service_error(error, exhausted=exhausted)
    if reason:
        with COMMIT_LOCK:
            if live.interruption is None:
                live.interruption = reason
    return reason


def interrupted() -> TranslationInterrupted | None:
    live = current_rows()
    return live.interruption if live is not None else None


def check_service() -> None:
    blocked = interrupted()
    if blocked is not None:
        raise TranslationInterrupted(blocked.reason_code, str(blocked)) from None
