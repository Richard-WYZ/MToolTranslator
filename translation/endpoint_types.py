"""Pure endpoint metadata shared by settings startup and model routing.

Importing this module must never initialize the model clients. They depend on
the same settings and translation policy being loaded at application startup.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit


SUPPORTED_PROTOCOLS = ("chat_completions", "messages", "responses")
KNOWN_ENDPOINT_SUFFIXES = ("/chat/completions", "/messages", "/responses", "/models")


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
