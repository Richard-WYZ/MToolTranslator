"""Review routes and a stable, secret-free identity for what the user approved."""
from __future__ import annotations

import hashlib
import json
import os
import re
from typing import Any
from urllib.parse import urlsplit

from translation.models.ollama_client import model_catalog_snapshot
from translation.models.providers import is_loopback_http_url
from translation.models.router import connection_changed, model_configuration


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _destination(model: str) -> dict[str, Any]:
    cfg = model_configuration(model)
    url = str(cfg.get("base_url") or "").rstrip("/")
    name = model.partition(":")[2]
    ollama = model.startswith("ollama:")
    remote = None
    if ollama:
        for item in model_catalog_snapshot().get("models", []):
            if item.get("name") in (name, model) and (item.get("remote_host") or item.get("remote_model")):
                remote = (item.get("remote_host"), item.get("remote_model"))
                break
    cloud = bool(ollama and (remote or re.search(r"[:-]cloud$", name, re.I)))
    preset = str(cfg.get("api_preset") or "")
    loopback = is_loopback_http_url(url)
    # Even a loopback gateway (Magpie, local OpenAI proxy) can forward to the
    # internet. Never label that destination as an on-device model.
    local = loopback and ((ollama and not cloud) or preset == "lmstudio")
    service = ("Ollama 云端" if cloud else "Ollama") if ollama else {
        "lmstudio": "LM Studio", "magpie": "Magpie", "ollama_cloud": "Ollama 云端",
    }.get(preset, "API")
    return {
        "model": model,
        "label": f"{service} · {name}",
        "host": urlsplit(url).hostname or "",
        "local": local,
        "identity": _digest([model, url, cfg.get("api_profile_id", ""), preset, remote]),
    }


def project_model(ctx: dict) -> str:
    model = ctx.get("project_model", "")
    return model if model.startswith(("api:", "ollama:")) else ""


def is_device_model(model: str) -> bool:
    return bool(model and _destination(model)["local"])


def review_delivery(file_path: str, ctx: dict, items: list[dict], models: dict[str, str], quick_retry: bool) -> dict:
    """Bind an estimate to the exact project, recipients and source snapshot.

    Cache permission per destination set in the current window, never across a
    provider switch. A change to the reviewed rows invalidates only the quote.
    """
    original = project_model(ctx)
    saved = ctx.get("project_configuration") or {}
    unchanged = bool(original and saved.get("base_url") and not connection_changed(original, saved))
    model_ids = sorted({value for value in models.values() if value.startswith(("api:", "ollama:"))})
    recipients = [_destination(model) for model in model_ids] if items else []
    needs_consent = any(not item["local"] and not (unchanged and item["model"] == original) for item in recipients)
    recipient_ids = [item["identity"] for item in recipients]
    scope_id = _digest([os.path.normcase(os.path.abspath(file_path)), original, unchanged, recipient_ids])
    delivery_id = _digest([scope_id, ctx.get("signature"), quick_retry, models, [item["row"] for item in items]])
    return {
        "delivery_id": delivery_id,
        "scope_id": scope_id,
        "recipients": recipients,
        "requires_confirmation": needs_consent,
        "context_limit": 0 if quick_retry or not recipients else min(4, max(
            (len(row.get("neighbors", [])) + min(2, len(row.get("related", []))) for row in items), default=0,
        )),
    }


def check_delivery(plan: dict, *, delivery_id: str | None, allow_extra: bool) -> None:
    if delivery_id and plan["delivery_id"] != delivery_id:
        raise RuntimeError("所选模型、连接或待处理条目已变化，请重新检查后再开始")
    if plan["requires_confirmation"] and not (allow_extra and delivery_id):
        raise RuntimeError("将使用项目以外的模型，请先查看本次发送范围并确认")
