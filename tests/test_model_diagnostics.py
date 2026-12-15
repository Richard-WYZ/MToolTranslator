"""Model-test diagnostics use synthetic errors and never contact providers."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app.services.model_diagnostics import analyze_error, diagnose_test, public_error_field


def _error(http_status, *, kind="", code="", message=""):
    error = RuntimeError("Bad request at https://example.invalid/v1?token=secret")
    error.status_code = http_status
    error.response_body = json.dumps({"error": {"type": kind, "code": code, "message": message}})
    return error


@pytest.mark.parametrize(("status", "kind", "code", "message", "reason", "temporary"), [
    (429, "insufficient_quota", "credit_balance_exhausted", "", "quota_exhausted", False),
    (429, "rate_limit_error", "", "You have no credits remaining.", "quota_exhausted", False),
    (429, "rate_limit_error", "", "Too many requests", "rate_limited", True),
    (429, "", "", "Quota exceeded per minute. Please retry in 2s.", "rate_limited", True),
    (402, "", "", "", "quota_exhausted", False),
    (403, "RegionError", "", "Unsupported territory.", "region_restricted", False),
    (403, "", "", "This model is not available in your country.", "region_restricted", False),
    (403, "permission_denied", "", "", "permission", False),
    (401, "authentication_error", "invalid_api_key", "", "authentication", False),
    (404, "upstream_error", "", "", "upstream_not_found", False),
    (404, "upstream_error", "model_not_found", "", "model_not_found", False),
    (404, "", "", "", "endpoint_not_found", False),
    (400, "", "unsupported_protocol", "", "protocol", False),
    (400, "", "", "Model not supported for format", "protocol", False),
    (400, "", "content_filter", "", "content_restricted", False),
    (422, "invalid_request_error", "", "", "request_invalid", False),
    (503, "overloaded_error", "", "", "service_unavailable", True),
    (504, "", "", "", "timeout", True),
])
def test_normalize_failure_and_legacy_record(status, kind, code, message, reason, temporary):
    error = _error(status, kind=kind, code=code, message=message)
    result = analyze_error(error)
    assert result["reason_code"] == reason
    assert result["retryable"] is temporary
    assert result["http_status"] == status
    assert "example.invalid" not in json.dumps(result)
    legacy = {
        "status": "unavailable", "http_status": str(status), "provider_error_type": kind,
        "error_summary": f"HTTP {status} response body: {error.response_body}",
    }
    assert diagnose_test(legacy)["reason_code"] == reason
    assert diagnose_test({"status": "error", **result})["reason_code"] == reason


@pytest.mark.parametrize(("failure", "expected"), [
    (TimeoutError(), "timeout"),
    (ConnectionError(), "network"),
    (RuntimeError("Third-party API key is not configured"), "configuration"),
    (RuntimeError("Third-party Responses API returned empty content"), "empty_response"),
    (RuntimeError("模型不存在: test-tag"), "model_not_found"),
    (RuntimeError("Ollama 返回空响应"), "empty_response"),
    (RuntimeError("other failure"), "unknown"),
])
def test_adapter_failures_without_http_status(failure, expected):
    result = analyze_error(failure)
    assert result["http_status"] is None
    assert result["reason_code"] == expected


def test_http_cause_and_truncated_legacy_summary():
    error = RuntimeError("HTTP 错误")
    error.__cause__ = RuntimeError("upstream failed")
    error.__cause__.response = SimpleNamespace(status_code=502)
    assert analyze_error(error)["reason_code"] == "service_unavailable"
    legacy = {
        "status": "error", "http_status": 429, "provider_error_type": "rate_limit_error",
        "error_summary": '429 ... response body: {"error":{"message":"No credits remaining. Add cre',
    }
    assert diagnose_test(legacy)["reason_code"] == "quota_exhausted"


def test_diagnosis_ignores_hints_in_a_request_url_and_accepts_transport_flags():
    exc = RuntimeError("HTTP 500 for https://timeout.invalid/v1?invalid_api_key=private-value")
    exc.status_code = 500
    assert analyze_error(exc)["reason_code"] == "service_unavailable"
    exc = _error(429, message="Quota exceeded")
    exc.quota_exhausted = True
    assert analyze_error(exc)["reason_code"] == "quota_exhausted"
    exc.response_body = '{"error": {"message": "Quota exceeded per minute"}}'
    assert analyze_error(exc)["reason_code"] == "rate_limited"
    exc = RuntimeError("no response")
    exc.content_rejected = True
    assert analyze_error(exc)["reason_code"] == "content_restricted"


def test_malformed_error_payloads_never_leak_untrusted_data():
    exc = RuntimeError("sensitive text")
    exc.response_body = b'{"error": {"message": "secret",' + b'\xff'
    exc.status_code = "502"
    result = analyze_error(exc)
    assert result["http_status"] == 502 and result["retryable"]
    assert "secret" not in repr(result) and "sensitive text" not in repr(result)


def test_only_fixed_reason_strings_and_allowlisted_metadata_leave_the_classifier():
    assert public_error_field("RegionError") == "RegionError"
    assert public_error_field("this-might-be-a-secret") == ""
    assert public_error_field(["authentication_error"]) == ""
    error = _error(401, kind="secret_key", code="private_data", message="echoed private prompt")
    public = analyze_error(error)
    assert public["provider_error_type"] == "request_error"
    assert public["provider_error_code"] == ""
    raw = json.dumps(public)
    assert all(s not in raw for s in ("secret", "private", "example.invalid", "prompt", "token"))
    result = diagnose_test({
        "status": "unavailable", "reason_code": "private_code", "reason_detail": "private detail",
        "provider_error_type": "private_data", "error_summary": "private message", "http_status": "private",
    })
    assert "private" not in json.dumps(result)


def test_skips_non_failure_states_and_distinguishes_restricted_sample():
    for status in ("available", "untested", "testing", "stopped", "cancelled", None):
        assert diagnose_test({"status": status, "http_status": 429}) == {}
    assert diagnose_test({"status": "restricted"})["reason_code"] == "sample_failed"
    assert diagnose_test({"status": "error", "reason_code": "empty_response"})["reason_code"] == "empty_response"
    assert diagnose_test({"status": "error", "http_status": 403, "error_summary": "content policy"})[
        "reason_code"
    ] == "content_restricted"
