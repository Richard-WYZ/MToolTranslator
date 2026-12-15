from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass


SYMBOL_PROTECTION_VERSION = "protected-symbols-exactly-once-v8-partial-edges"

SYMBOL_RE = re.compile(
    r"[\u2661\u2665\u2764\U0001f495\U0001f496\U0001f497\U0001f498"
    r"\u266a\u266b\u266c\u2605\u2606\u203b\u2640\u2642"
    r"\u300c\u300d\u300e\u300f\u3010\u3011\u3014\u3015()\uff08\uff09<>]"
)
SYMBOL_PLACEHOLDER_RE = re.compile(r"__SYM_\d+__")


@dataclass(frozen=True)
class SymbolToken:
    token: str
    symbol: str
    index: int


def protect_symbols(text: str) -> tuple[str, list[SymbolToken]]:
    """Replace protected non-text symbols with stable placeholders."""
    if not text:
        return text, []

    tokens: list[SymbolToken] = []
    reserved = set(SYMBOL_PLACEHOLDER_RE.findall(text))
    index = 0

    def repl(match: re.Match[str]) -> str:
        nonlocal index
        while f"__SYM_{index}__" in reserved:
            index += 1
        token = f"__SYM_{index}__"
        index += 1
        tokens.append(SymbolToken(token=token, symbol=match.group(0), index=match.start()))
        return token

    return SYMBOL_RE.sub(repl, text), tokens


def restore_symbols(
    original_text: str,
    protected_text: str,
    translated_text: str,
    tokens: list[SymbolToken],
) -> tuple[str, list[dict]]:
    """Restore authoritative source symbols, rebuilding them when necessary."""

    def render(text: str, symbols: dict[str, str]) -> str:
        allowed = Counter(SYMBOL_PLACEHOLDER_RE.findall(original_text))

        def replace(match: re.Match[str]) -> str:
            marker = match[0]
            if allowed[marker]:
                allowed[marker] -= 1
                return marker
            return symbols.get(marker, "")

        return SYMBOL_PLACEHOLDER_RE.sub(replace, text)

    if not tokens:
        # Parent/neighbor context can contain protected symbols that do not
        # belong to this source item. A model may copy those internal
        # placeholders into an otherwise valid translation. They are never
        # user text and must not leak into the final artifact.
        return render(translated_text, {}) if "__SYM_" in translated_text else translated_text, []

    warnings: list[dict] = []
    # Every source-side protected symbol was replaced by a placeholder before
    # the model call. Any literal protected symbol returned by the model is
    # therefore copied from context or hallucinated and must not survive in
    # addition to the authoritative source symbols restored below.
    sanitized_text = SYMBOL_RE.sub("", translated_text)
    expected = {t.token: t.symbol for t in tokens}
    markers = [marker for marker in SYMBOL_PLACEHOLDER_RE.findall(sanitized_text) if marker in expected]
    if markers == list(expected):
        return render(sanitized_text, expected), warnings

    # Only source-edge symbols have an unambiguous reconstruction position.
    # Appending omitted internal quote pairs produced artifacts such as ``「」``
    # at the end of otherwise readable translations. Keep the readable text,
    # restore safe edge symbols, and leave the warning for review instead.
    non_symbol_indexes = [
        index
        for index, character in enumerate(original_text)
        if not SYMBOL_RE.fullmatch(character)
    ]
    if not non_symbol_indexes:
        return "".join(token.symbol for token in tokens), warnings
    first_text_index = min(non_symbol_indexes)
    last_text_index = max(non_symbol_indexes)
    leading = "".join(token.symbol for token in tokens if token.index < first_text_index)
    trailing = "".join(token.symbol for token in tokens if token.index > last_text_index)
    # Literal symbols are also valid if their order and edge placement agree.
    if (
        not markers
        and translated_text.startswith(leading)
        and translated_text.endswith(trailing)
        and SYMBOL_RE.findall(translated_text) == [t.symbol for t in tokens]
    ):
        return render(translated_text, {}), warnings
    internal = {
        token.token: token.symbol
        for token in tokens if first_text_index < token.index < last_text_index
    }
    present = [marker for marker in markers if marker in internal]
    if present != list(internal):
        warnings.append({
            "type": "symbol_preservation",
            "message": "Internal protected symbols are missing or out of order; verify their position.",
        })
        internal.clear()
    cleaned = render(sanitized_text, internal)
    return leading + cleaned + trailing, warnings


__all__ = [
    "SYMBOL_PROTECTION_VERSION",
    "SymbolToken",
    "protect_symbols",
    "restore_symbols",
]
