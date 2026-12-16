from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
from copy import deepcopy
from typing import Any

from common.config_paths import runtime_model_benchmark_path
from translation.benchmark.suite import SUITE_VERSION
from translation.config import ollama_host, third_party_api_config


STORE_VERSION = 2
_LEGACY_SUITE = "ja-zh-model-selection-v1"
_LOCK = threading.Lock()


def _context_hash(provider: str, models: list[str], *, suite: str = SUITE_VERSION) -> str:
    api = third_party_api_config() if provider == "api" else {}
    secret = str(api.get("api_key") or "")
    resolved_protocols: dict[str, str] = {}
    if provider == "api":
        try:
            from translation.models.api_client import model_protocol

            resolved_protocols = {
                model: model_protocol(api, model.removeprefix("api:"))
                for model in models
            }
        except Exception:
            resolved_protocols = {}
    payload = {
        "provider": provider,
        "models": sorted(str(model) for model in models),
        "style": str(api.get("style") or ""),
        "preset": str(api.get("preset") or ""),
        "profile_id": str(api.get("profile_id") or "legacy"),
        "disable_thinking": bool(api.get("disable_thinking", True)),
        "base_url": str(api.get("base_url") or ""),
        "model_protocols": dict(api.get("model_protocols") or {}),
        "resolved_protocols": resolved_protocols,
        "secret_hash": hashlib.sha256(secret.encode("utf-8")).hexdigest(),
        "suite_version": suite,
    }
    if suite != _LEGACY_SUITE:
        if provider == "ollama":
            payload["base_url"] = ollama_host().rstrip("/")
        else:
            names = {model.removeprefix("api:") for model in models}
            payload["model_protocols"] = {
                key: value for key, value in payload["model_protocols"].items()
                if str(key).removeprefix("api:") in names
            }
    serialized = json.dumps(payload, ensure_ascii=True, sort_keys=True)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def load_benchmark() -> dict[str, Any]:
    path = runtime_model_benchmark_path()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError):
        return {"version": STORE_VERSION, "result": None, "applied": None}
    if not isinstance(payload, dict):
        return {"version": STORE_VERSION, "result": None, "applied": None}
    result = payload.get("result")
    if isinstance(result, dict):
        provider = str(result.get("provider") or "api")
        models = [str(model) for model in result.get("models") or []]
        result["stale"] = result.get("context") != _context_hash(provider, models)
        applied = payload.get("applied")
        if isinstance(applied, dict) and applied.get("context") == result.get("context"):
            # v0.6 kept the identity only on the report. Carry it forward
            # before a later benchmark replaces that report.
            applied.setdefault("provider", provider)
            applied.setdefault("models", models)
            applied.setdefault("suite", result.get("benchmark_version") or SUITE_VERSION)
    return payload


def save_benchmark(result: dict[str, Any]) -> bool:
    stored = deepcopy(result)
    stored["context"] = _context_hash(
        str(stored.get("provider") or "api"),
        [str(model) for model in stored.get("models") or []],
    )
    with _LOCK:
        payload = load_benchmark()
        payload["version"] = STORE_VERSION
        payload["result"] = stored
        # Running a comparison is read-only with respect to the chosen strategy.
        return _write(payload)


def apply_strategy(strategy: str) -> dict[str, str]:
    selected = str(strategy or "balanced").strip().lower()
    with _LOCK:
        payload = load_benchmark()
        result = payload.get("result")
        if not isinstance(result, dict) or result.get("stale"):
            raise ValueError("Benchmark result is missing or stale")
        profiles = (result.get("recommendations") or {}).get("profiles") or {}
        if (result.get("recommendations") or {}).get("auto_applicable") is False:
            raise ValueError("No model passed the reliability gate")
        profile = profiles.get(selected)
        if not isinstance(profile, dict):
            raise ValueError(f"Unknown benchmark strategy: {selected}")
        payload["applied"] = {
            "strategy": selected, "profile": dict(profile), "context": result.get("context"),
            "provider": result.get("provider") or "api", "models": result.get("models") or [],
            "suite": SUITE_VERSION,
        }
        if not _write(payload):
            raise OSError("Unable to persist benchmark selection")
        return dict(profile)


def applied_profile() -> dict[str, str]:
    payload = load_benchmark()
    applied = payload.get("applied")
    if not isinstance(applied, dict) or not isinstance(applied.get("models"), list):
        return {}
    suite, provider = applied.get("suite"), applied.get("provider")
    if suite not in {SUITE_VERSION, _LEGACY_SUITE} or provider not in {"api", "ollama"}:
        return {}
    # Old local reports did not identify the host. Never reuse across hosts.
    if suite == _LEGACY_SUITE and provider == "ollama":
        return {}
    models = [str(model) for model in applied["models"]]
    profile = applied.get("profile")
    if (not isinstance(profile, dict) or not profile.get("primary_model")
            or any(str(name) not in models for name in profile.values() if name)):
        return {}
    if applied.get("context") != _context_hash(provider, models, suite=suite):
        return {}
    return dict(profile)


def _write(payload: dict[str, Any]) -> bool:
    path = runtime_model_benchmark_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", newline="\n", dir=path.parent,
            prefix=f".{path.name}.", suffix=".tmp", delete=False,
        ) as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            temp_path = stream.name
        os.replace(temp_path, path)
        return True
    except OSError:
        if temp_path and os.path.exists(temp_path):
            os.unlink(temp_path)
        return False


__all__ = ["applied_profile", "apply_strategy", "load_benchmark", "save_benchmark"]
