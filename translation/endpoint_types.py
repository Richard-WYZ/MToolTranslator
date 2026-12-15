"""Pure endpoint metadata shared by settings startup and model routing.

Importing this module must never initialize the model clients. They depend on
the same settings and translation policy being loaded at application startup.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit


SUPPORTED_PROTOCOLS = ("chat_completions", "messages", "responses")
KNOWN_ENDPOINT_SUFFIXES = ("/chat/completions", "/messages", "/responses", "/models")


def non_text_outputs(item: Any) -> list[str]:
    """An absent or ambiguous catalog declaration leaves the model eligible for testing."""
    if not isinstance(item, dict):
        return []
    modalities = item.get("modalities")
    architecture = item.get("architecture")
    raw = (
        item.get("non_text_outputs") or item.get("output_modalities")
        or (modalities.get("output") if isinstance(modalities, dict) else None)
        or (architecture.get("output_modalities") if isinstance(architecture, dict) else None)
    )
    if not isinstance(raw, (tuple, list)) or not all(isinstance(value, str) for value in raw):
        return []
    outputs = {value.strip().lower() for value in raw}
    return sorted(outputs) if outputs <= {"image", "video", "audio", "embedding", "embeddings", "speech"} else []


def normalize_output_map(value: Any) -> dict[str, list[str]]:
    if not isinstance(value, dict):
        return {}
    return {
        name.removeprefix("api:"): outputs for name, raw in value.items()
        if isinstance(name, str) and (outputs := non_text_outputs({"non_text_outputs": raw}))
    }


def normalize_protocol(value: Any) -> str:
    rendered = str(value or "").strip().lower().replace("-", "_")
    aliases = {
        "chat": "chat_completions", "chat/completions": "chat_completions",
        "openai": "chat_completions", "anthropic": "messages", "response": "responses",
        "openai_response": "responses",
    }
    path = urlsplit(rendered).path.rstrip("/")
    for suffix, protocol in (("/chat/completions", "chat_completions"), ("/messages", "messages"), ("/responses", "responses")):
        if path.endswith(suffix):
            return protocol
    return aliases.get(rendered, rendered)


def normalize_endpoint_types(value: Any) -> list[str]:
    """Accept only supported text endpoints explicitly advertised by a catalog."""
    if not isinstance(value, (list, tuple)):
        return []
    return list(dict.fromkeys(
        protocol for item in value if isinstance(item, str)
        and (protocol := normalize_protocol(item)) in SUPPORTED_PROTOCOLS
    ))
