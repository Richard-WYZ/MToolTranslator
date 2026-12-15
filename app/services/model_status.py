from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
from datetime import datetime, timezone
from copy import deepcopy
from pathlib import Path
from typing import Any

from common.config_paths import runtime_model_status_path
from app.services.model_diagnostics import diagnose_test, public_error_field
from translation.config import ollama_host, third_party_api_config


_LOCK = threading.Lock()
_READ_LOCK = threading.Lock()
_READ_CACHE: dict[str, Any] = {}
_VERSION = 1
_PUBLIC_DIAGNOSTIC_KEYS = (
    "protocol",
    "protocol_attempts",
    "http_status",
    "provider_error_type",
    "provider_error_code",
    "reason_code",
    "error_summary",
    "latency_ms",
)


def _empty_store() -> dict[str, Any]:
    return {"version": _VERSION, "models": {}}


def _read_store() -> dict[str, Any]:
    path = runtime_model_status_path()
    try:
        stat = path.stat()
        stamp = (str(path.resolve()), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        with _READ_LOCK:
            if _READ_CACHE.get("stamp") == stamp:
                return deepcopy(_READ_CACHE["payload"])
            payload = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict) or not isinstance(payload.get("models"), dict):
                return _empty_store()
            _READ_CACHE.update(stamp=stamp, payload=deepcopy(payload))
    except (OSError, ValueError, TypeError):
        return _empty_store()
    return payload


def _write_store(payload: dict[str, Any]) -> bool:
    path = runtime_model_status_path()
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
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            temp_path = Path(stream.name)
        os.replace(temp_path, path)
        with _READ_LOCK:
            _READ_CACHE.clear()
        return True
    except OSError:
        if temp_path and temp_path.exists():
            temp_path.unlink()
        return False


def _provider_context(provider: str) -> str:
    if provider == "api":
        config = third_party_api_config()
        secret_hash = hashlib.sha256(
            str(config.get("api_key") or "").encode("utf-8")
        ).hexdigest()
        values = {
            "provider": "api",
            "style": str(config.get("style") or ""),
            "preset": str(config.get("preset") or ""),
            "profile_id": str(config.get("profile_id") or "legacy"),
            "disable_thinking": bool(config.get("disable_thinking", True)),
            "model_protocols": dict(config.get("model_protocols") or {}),
            "protocol_mode": str(config.get("protocol_mode") or "legacy"),
            "model_endpoints": dict(config.get("model_endpoints") or {}),
            "base_url": str(config.get("base_url") or ""),
            "secret_hash": secret_hash,
        }
    else:
        values = {"provider": "ollama", "host": ollama_host()}
    serialized = json.dumps(values, ensure_ascii=True, sort_keys=True)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _public_record(
    model_id: str,
    record: dict[str, Any],
    contexts: dict[str, str] | None = None,
) -> dict[str, Any]:
    provider = model_id.split(":", 1)[0]
    current_context = (contexts or {}).get(provider) or _provider_context(provider)
    result = {
        "status": str(record.get("status") or "untested"),
        "tested_at": str(record.get("tested_at") or ""),
        "stale": record.get("context") != current_context,
    }
    thinking_mode = str(record.get("thinking_mode") or "").strip()
    if thinking_mode:
        result["thinking_mode"] = thinking_mode
    for key in _PUBLIC_DIAGNOSTIC_KEYS:
        value = record.get(key)
        if key in {"error_summary", "reason_code"}:
            # Older files contain complete provider errors including URLs. Work
            # on the private copy and expose only the classified explanation.
            continue
        if key in {"provider_error_type", "provider_error_code"}:
            value = public_error_field(value)
        if value not in (None, ""):
            result[key] = value
    diagnostic = diagnose_test(record)
    if diagnostic:
        result.update(diagnostic)
        result["error_summary"] = diagnostic["reason_detail"]
    return result


def _context_tests(payload: dict[str, Any], model_id: str, *, create: bool = False) -> dict[str, Any]:
    """Keep same-named model results separate for each saved connection."""
    context = _provider_context(model_id.split(":", 1)[0])
    latest = payload.setdefault("models", {}).get(model_id, {})
    histories = payload.setdefault("contexts", {})
    current = histories.get(context, {}).get(model_id)
    if isinstance(current, dict):
        if create:
            payload["models"][model_id] = current
        return current
    if not create:
        return latest if isinstance(latest, dict) else {}
    # Migrate prior schema-one results to their original context before a new
    # provider's test replaces the latest public view.
    if isinstance(latest, dict):
        for kind, record in latest.items():
            if isinstance(record, dict) and record.get("context"):
                histories.setdefault(record["context"], {}).setdefault(model_id, {}).setdefault(kind, dict(record))
    current = histories.setdefault(context, {}).setdefault(model_id, {})
    payload["models"][model_id] = current
    return current


def public_model_statuses() -> dict[str, dict[str, dict[str, Any]]]:
    payload = _read_store()
    contexts = {
        "api": _provider_context("api"),
        "ollama": _provider_context("ollama"),
    }
    result: dict[str, dict[str, dict[str, Any]]] = {}
    for model_id in list(payload["models"]):
        tests = _context_tests(payload, model_id)
        if not isinstance(model_id, str) or not isinstance(tests, dict):
            continue
        result[model_id] = {}
        for test_kind in ("basic", "adult"):
            record = tests.get(test_kind)
            if isinstance(record, dict):
                result[model_id][test_kind] = _public_record(
                    model_id, record, contexts
                )
    return result


def model_thinking_mode(model_id: str) -> str:
    """Return the persisted thinking mode required by a model, if known."""
    payload = _read_store()
    tests = _context_tests(payload, model_id)
    if not isinstance(tests, dict):
        return ""
    discovered_modes: list[str] = []
    for test_kind in ("basic", "adult"):
        record = tests.get(test_kind)
        if isinstance(record, dict):
            if record.get("context") != _provider_context("api"):
                continue
            mode = str(record.get("thinking_mode") or "").strip().lower()
            if mode:
                discovered_modes.append(mode)
    # Thinking capability belongs to the model, not to the test kind.  In
    # particular, an NSFW test may discover the requirement before a basic
    # test does; prefer the stronger discovered requirement for both paths.
    if "low" in discovered_modes:
        return "low"
    return discovered_modes[0] if discovered_modes else ""


def record_model_thinking_mode(model_id: str, thinking_mode: str) -> bool:
    """Persist a discovered provider capability without resetting test history."""
    mode = str(thinking_mode or "").strip().lower()
    if not mode:
        return False
    with _LOCK:
        payload = _read_store()
        tests = _context_tests(payload, model_id, create=True)
        changed = False
        for test_kind in ("basic", "adult"):
            record = tests.get(test_kind)
            if isinstance(record, dict):
                if record.get("thinking_mode") != mode:
                    record["thinking_mode"] = mode
                    changed = True
        if not changed:
            tests.setdefault("basic", {
                "status": "untested",
                "tested_at": "",
                "context": _provider_context(model_id.split(":", 1)[0]),
                "thinking_mode": mode,
            })
            changed = True
        return _write_store(payload) if changed else True


def model_protocol(model_id: str) -> str:
    """Return a protocol learned for the current provider context, if any."""
    payload = _read_store()
    tests = _context_tests(payload, model_id)
    if not isinstance(tests, dict):
        return ""
    capability = tests.get("_capabilities")
    if not isinstance(capability, dict):
        return ""
    provider = model_id.split(":", 1)[0]
    if capability.get("context") != _provider_context(provider):
        return ""
    return str(capability.get("protocol") or "")


def record_model_protocol(model_id: str, protocol: str) -> bool:
    """Persist a successfully used transport protocol for one model."""
    normalized = str(protocol or "").strip().lower()
    if normalized not in {"chat_completions", "messages", "responses"}:
        return False
    provider = model_id.split(":", 1)[0]
    with _LOCK:
        payload = _read_store()
        tests = _context_tests(payload, model_id, create=True)
        current = tests.get("_capabilities")
        context = _provider_context(provider)
        if (
            isinstance(current, dict)
            and current.get("protocol") == normalized
            and current.get("context") == context
        ):
            return True
        tests["_capabilities"] = {
            "protocol": normalized,
            "context": context,
            "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        return _write_store(payload)


def record_model_test(
    model_id: str,
    test_kind: str,
    status: str,
    *,
    thinking_mode: str | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    provider = model_id.split(":", 1)[0]
    record = {
        "status": status,
        "tested_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "context": _provider_context(provider),
    }
    if thinking_mode:
        record["thinking_mode"] = str(thinking_mode).strip().lower()
    for key in _PUBLIC_DIAGNOSTIC_KEYS:
        value = (details or {}).get(key)
        if value in (None, ""):
            continue
        if key in {"error_summary", "provider_error_type", "provider_error_code", "protocol", "reason_code"}:
            value = str(value).strip()[:500]
        elif key == "protocol_attempts":
            if not isinstance(value, (list, tuple)):
                continue
            value = [
                str(item).strip()[:40]
                for item in value
                if str(item).strip() in {
                    "chat_completions", "messages", "responses"
                }
            ][:3]
        elif key in {"http_status", "latency_ms"}:
            try:
                value = int(value)
            except (TypeError, ValueError):
                continue
        record[key] = value
    diagnosis = diagnose_test(record)
    if diagnosis:
        record.update(reason_code=diagnosis["reason_code"], error_summary=diagnosis["reason_detail"])
    else:
        record.pop("error_summary", None)
    for key in ("provider_error_type", "provider_error_code"):
        if key in record:
            record[key] = public_error_field(record[key])
    with _LOCK:
        payload = _read_store()
        tests = _context_tests(payload, model_id, create=True)
        tests[test_kind] = record
        persisted = _write_store(payload)
    public = _public_record(model_id, record)
    public["persisted"] = persisted
    return public


__all__ = [
    "model_thinking_mode",
    "model_protocol",
    "public_model_statuses",
    "record_model_test",
    "record_model_protocol",
    "record_model_thinking_mode",
]
