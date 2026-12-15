from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass

from translation.protection.layout import split_message_wrapper


KEY_NAMES = {
    "a", "b", "x", "y", "q", "e", "w", "s", "d", "z", "c", "v",
    "l", "r", "lb", "rb", "lt", "rt", "l1", "r1", "l2", "r2",
    "f1", "f2", "f3", "f4", "f5", "f6", "f7", "f8", "f9", "f10", "f11", "f12",
    "shift", "ctrl", "control", "alt", "esc", "escape", "space", "enter", "tab",
    "backspace", "delete", "insert", "home", "end", "pageup", "pagedown",
    "up", "down", "left", "right", "wasd", "lmb", "rmb", "mmb",
}

AMBIGUOUS_KEY_NAMES = {"start", "select"}

# RPG Maker commands may have one or two literal backslashes after JSON
# decoding. A nested variable in a command argument belongs to that command.
# MTool also exports partial conditions, e.g. "[disableIf: v[2]".
VARIABLE_RE = re.compile(
    r"\\{1,2}(?:[A-Za-z][A-Za-z_0-9]*\[(?:[^\[\]\r\n]|\[[^\[\]\r\n]*\])*\]"
    r"|[.!|><^{}$]|[Ggnrt](?![A-Za-z_0-9]))"
    r"|\[[A-Za-z_][A-Za-z0-9_]{1,31}[ \t]*[:=]"
    r"(?:[A-Za-z0-9_.,+\-*/&|!<>=()%$'\" \t:]|\[\d+\]){1,200}(?:\]|\[\d*$|$)"
    r"|%(?:[A-Za-z0-9_]+%(?![A-Za-z0-9_])|\d+\$[+\-0#]*\d*(?:\.\d+)?[sdifuxX]"
    r"|\d*(?:\.\d+)?[sdifuxX](?![A-Za-z_])|[1-9]\d*)"
    r"|\{[^{}\r\n]{1,40}\}"
    r"|https?://[A-Za-z0-9._~:/?#\[\]@!$&*+,;=%-]+"
)
ANGLE_FRAGMENT_RE = re.compile(r"<[^<>\r\n]{1,80}>")
MULTILINE_TAG_PREFIX_RE = re.compile(r"<[A-Za-z][A-Za-z0-9_.-]{1,30}:(?![^\r\n]*>)")
_SOURCE_TAG_PREFIX_RE = re.compile(r"^(?P<indent>[ \t\u3000]*)(?P<prefix><[A-Za-z][A-Za-z0-9_.-]{1,30}:)")
_TARGET_TAG_PREFIX_RE = re.compile(r"^[ \t\u3000]*<[^<>\r\n:：]{1,32}[:：]")
RESOURCE_REFERENCE_RE = re.compile(
    r"(?<![A-Za-z0-9_])"
    r"(?:"
    r"(?:[A-Za-z]:[\\/]|\.{1,2}[\\/])?"
    r"(?:[A-Za-z0-9_$@+.-][A-Za-z0-9_$@+.\-\u3040-\u30ff\u3400-\u9fff]*[\\/])+"
    r"[A-Za-z0-9_$@+\-\u3040-\u30ff\u3400-\u9fff]+"
    r"|[A-Za-z0-9_$@+.-]+"
    r")"
    r"\.(?:png|jpg|jpeg|webp|gif|ogg|mp3|wav|dat|json|csv|js|css|txt)"
    r"(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
RESOURCE_EXTENSION_RE = re.compile(
    r"(?<![A-Za-z0-9_])\.(?:png|jpg|jpeg|webp|gif|ogg|mp3|wav|dat|json|csv|js|css|txt)"
    r"(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
CODE_EXPRESSION_RE = re.compile(r"\b[A-Za-z_$][A-Za-z0-9_$]*(?:\.[A-Za-z_$][A-Za-z0-9_$]*\(\)?)+")
CODE_IDENTIFIER_RE = re.compile(
    r"(?<![A-Za-z0-9_])"
    r"(?:[A-Z]{2,}[A-Za-z0-9_]*|[A-Za-z]+[A-Z][A-Za-z0-9_]*|"
    r"[A-Za-z][A-Za-z_]*[0-9][A-Za-z0-9_]*|[A-Za-z]+_[A-Za-z0-9_]+)"
    r"(?![A-Za-z0-9_])"
)
BRACKETED_KEY_RE = re.compile(r"(?P<bracket>[\[\(<])(?P<key>[A-Za-z0-9+ _-]{1,20})(?P<close>[\]\)>])")
LINE_BREAK_RE = re.compile(r"\r\n|\r|\n")
NUMERIC_TOKEN_RE = re.compile(
    r"(?:(?<![0-9０-９])[+\-＋－]|(?<![A-Za-z0-9_]))"
    r"(?:[0-9]+(?:[.,][0-9]+)*|[０-９]+(?:[．，][０-９]+)*)"
    r"(?:[%％])?"
    r"(?![A-Za-z0-9_])"
)
RUNTIME_PLACEHOLDER_RE = re.compile(r"__KEEP_\d+__")
_BREAK_OR_MARKER_RE = re.compile(r"[\r\n]+|__KEEP_\d+__")
FOREIGN_RUNTIME_PLACEHOLDER_RE = re.compile(
    r"__KEEP(?:_[A-Za-z0-9]+)*__",
    re.IGNORECASE,
)

# Scan the original string once. Replacing a placeholder inside an opaque tag
# before protecting the tag created nested markers that could not round-trip.
_RUNTIME_TOKEN_RE = re.compile(
    rf"{VARIABLE_RE.pattern}"
    rf"|(?P<angle>{ANGLE_FRAGMENT_RE.pattern})"
    rf"|{MULTILINE_TAG_PREFIX_RE.pattern}"
    rf"|(?i:{RESOURCE_REFERENCE_RE.pattern}|{RESOURCE_EXTENSION_RE.pattern})"
    rf"|{CODE_EXPRESSION_RE.pattern}|{CODE_IDENTIFIER_RE.pattern}"
    rf"|{LINE_BREAK_RE.pattern}|(?P<number>{NUMERIC_TOKEN_RE.pattern})|{BRACKETED_KEY_RE.pattern}"
)


@dataclass(frozen=True)
class ProtectedToken:
    token: str
    value: str


def runtime_token_kind(value: str) -> str:
    if value in ("\n", "\r", "\r\n"):
        return "line_break"
    # Person/term references and game variables can change position with
    # Chinese grammar. Formatting controls such as \C[1] remain ordered.
    if re.fullmatch(r"__(?:PERSON|TERM)_\d+__", value):
        return "movable_reference"
    if re.fullmatch(r"\\{1,2}[VNP]\[[^\]]+\]|%\d+(?:\$[sdifux])?|\{[^{}\r\n]+\}", value, re.IGNORECASE):
        return "movable_reference"
    if NUMERIC_TOKEN_RE.fullmatch(value):
        return "numeric"
    if value.startswith(("http://", "https://")):
        return "url"
    return "runtime"


def restore_open_tag_prefixes(source: str, translated: str) -> str:
    """Restore source-authoritative command prefixes without replacing body text."""
    source_lines = source.splitlines(keepends=True)
    target_lines = translated.splitlines(keepends=True)
    if len(source_lines) != len(target_lines):
        return translated
    repaired: list[str] = []
    for original_line, target_line in zip(source_lines, target_lines):
        source_match = _SOURCE_TAG_PREFIX_RE.match(original_line)
        target_match = _TARGET_TAG_PREFIX_RE.match(target_line)
        if source_match and target_match:
            repaired.append(source_match.group("indent") + source_match.group("prefix") + target_line[target_match.end():])
        else:
            repaired.append(target_line)
    return "".join(repaired)


def normalize_fixed_key(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().lower())


def is_runtime_angle_fragment(value: str) -> bool:
    """Return whether an angle fragment is syntax rather than translatable UI text."""
    if not ANGLE_FRAGMENT_RE.fullmatch(value or ""):
        return False
    inner = value[1:-1].strip()
    if not inner:
        return True
    if not re.search(r"[\u3040-\u30ff\u3400-\u9fff\uff66-\uff9d]", inner):
        return True
    return bool(
        inner.startswith(("/", "!", "?"))
        or re.search(r"(?:^|\s)[A-Za-z_:][A-Za-z0-9_.:-]*\s*=", inner)
        # Plugin tags can join an ASCII namespace directly to a Japanese
        # command name, for example <HMすり抜け禁止>.
        or re.match(r"[A-Za-z][A-Za-z0-9_.-]{1,20}[\u3040-\u30ff\u3400-\u9fff]", inner)
        or re.search(r"[=:]", inner)
    )


def is_runtime_angle_block(value: str) -> bool:
    """A multiline block of plugin tags is opaque even if one tag has no colon."""
    lines = [line.strip() for line in str(value or "").splitlines() if line.strip()]
    return bool(
        len(lines) > 1
        and all(ANGLE_FRAGMENT_RE.fullmatch(line) for line in lines)
        and any(is_runtime_angle_fragment(line) for line in lines)
    )


def _runtime_spans(text: str, *, protect_numbers: bool = True) -> Iterator[tuple[int, int]]:
    wrapper = split_message_wrapper(text)
    start, end = 0, len(text)
    if wrapper:
        prefix, body, _suffix = wrapper
        start, end = len(prefix), len(prefix) + len(body)
        if start:
            yield 0, start
    while match := _RUNTIME_TOKEN_RE.search(text, start, end):
        if match["angle"] and not is_runtime_angle_fragment(match[0]):
            # Numeric values inside translatable labels such as <アクション1>
            # still need their own marker.
            start = match.start() + 1
            continue
        if match["key"]:
            key = normalize_fixed_key(match["key"].replace("_", " "))
            if key not in KEY_NAMES and key not in AMBIGUOUS_KEY_NAMES:
                start = match.start() + 1
                continue
        if protect_numbers or not match["number"]:
            yield match.span()
        start = match.end()
    if end < len(text):
        yield end, len(text)


def visible_text_ranges(text: str) -> Iterator[tuple[int, int]]:
    """Return visible spans, including numbers in names such as 第2章."""
    cursor = 0
    for start, end in _runtime_spans(text, protect_numbers=False):
        if cursor < start:
            yield cursor, start
        cursor = end
    if cursor < len(text):
        yield cursor, len(text)


def transform_visible_text(text: str, transform: Callable[[str], str]) -> str:
    """Apply a terminology or text fix only between game-control spans."""
    result: list[str] = []
    cursor = 0
    for start, end in visible_text_ranges(text):
        result.extend((text[cursor:start], transform(text[start:end])))
        cursor = end
    result.append(text[cursor:])
    return "".join(result)


def protect_runtime_tokens(text: str) -> tuple[str, list[ProtectedToken]]:
    if not text:
        return text, []
    tokens: list[ProtectedToken] = []
    source_markers = set(RUNTIME_PLACEHOLDER_RE.findall(text))
    parts: list[str] = []
    index = cursor = 0
    for start, end in _runtime_spans(text):
        marker = f"__KEEP_{index}__"
        while marker in source_markers:
            index += 1
            marker = f"__KEEP_{index}__"
        parts.extend((text[cursor:start], marker))
        tokens.append(ProtectedToken(marker, text[start:end]))
        index += 1
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts), tokens


def restore_runtime_tokens(text: str, tokens: list[ProtectedToken]) -> str:
    restored = text
    for token in tokens:
        restored = restored.replace(token.token, token.value)
    return restored


def reconcile_line_break_placeholders(
    text: str,
    tokens: list[ProtectedToken],
    expected_text: str | None = None,
) -> str:
    """Recover line-break placeholders when a model rendered real newlines instead.

    Some providers normalize ``__KEEP_*`` line-break markers into literal ``\n``
    characters even when the number and placement of logical breaks are intact.
    When every missing source line-break run has a one-to-one literal counterpart,
    replace it with the authoritative source markers before normal runtime-token
    validation and restoration. This also recovers providers that collapse a
    mixed ``\n\r\n`` run to one logical newline. Ambiguous partial/mismatched
    cases remain untouched and continue to fail validation.
    """
    if "\n" not in text and "\r" not in text:
        return text
    line_tokens = [token for token in tokens if runtime_token_kind(token.value) == "line_break"]
    if not line_tokens:
        return text
    ordered = (
        sorted(line_tokens, key=lambda item: expected_text.find(item.token))
        if expected_text is not None
        else line_tokens
    )
    groups: list[list[ProtectedToken]] = []
    for token in ordered:
        if (
            groups
            and expected_text is not None
            and expected_text.find(token.token)
            == expected_text.find(groups[-1][-1].token) + len(groups[-1][-1].token)
        ):
            groups[-1].append(token)
        else:
            groups.append([token])
    # Some models preserve a subset of markers and render the rest literally.
    # An existing marker anchors its group and must match the expected ID.
    line_markers = {token.token for token in line_tokens}
    runs: list[tuple[int, int]] = []
    for match in _BREAK_OR_MARKER_RE.finditer(text):
        if match[0].startswith("__") and match[0] not in line_markers:
            continue
        if runs and match.start() == runs[-1][1]:
            runs[-1] = (runs[-1][0], match.end())
        else:
            runs.append(match.span())
    if len(runs) != len(groups):
        return text
    parts: list[str] = []
    start = 0
    for (left, right), group in zip(runs, groups):
        expected = "".join(token.token for token in group)
        actual = text[left:right]
        if actual != expected and actual.strip("\r\n"):
            return text
        parts.extend((text[start:left], expected))
        start = right
    parts.append(text[start:])
    return "".join(parts)


def strip_foreign_runtime_placeholders(text: str, source_text: str) -> str:
    """Remove model-copied runtime markers while preserving literal source text.

    Providers sometimes collapse ``__KEEP_0__`` into ``__KEEP__`` or copy a
    marker from read-only context. Those malformed markers are still internal
    protocol data and must never reach the exported translation.
    """
    allowed = Counter(FOREIGN_RUNTIME_PLACEHOLDER_RE.findall(source_text))
    retained: Counter[str] = Counter()

    def replace(match: re.Match[str]) -> str:
        marker = match.group(0)
        if retained[marker] < allowed[marker]:
            retained[marker] += 1
            return marker
        return ""

    return FOREIGN_RUNTIME_PLACEHOLDER_RE.sub(replace, text)


def validate_runtime_tokens(
    text: str,
    tokens: list[ProtectedToken],
    expected_text: str | None = None,
) -> list[dict[str, str]]:
    """Verify exact multiplicity and preserve order where token order is semantic."""
    if not tokens:
        return []
    counts = [text.count(token.token) for token in tokens]
    order_sensitive = [
        token
        for token in tokens
        if runtime_token_kind(token.value) not in {"numeric", "movable_reference"}
    ]
    expected_order = [token.token for token in order_sensitive]
    if expected_text is not None:
        expected_order = [
            token.token
            for token in sorted(order_sensitive, key=lambda item: expected_text.find(item.token))
        ]
    actual_order = [
        token.token
        for token in sorted(order_sensitive, key=lambda item: text.find(item.token))
    ]
    if all(count == 1 for count in counts) and actual_order == expected_order:
        return []
    missing = [token.token for token, count in zip(tokens, counts) if count == 0]
    duplicated = [token.token for token, count in zip(tokens, counts) if count > 1]
    details = []
    if missing:
        details.append("missing=" + ",".join(missing))
    if duplicated:
        details.append("duplicated=" + ",".join(duplicated))
    if not missing and not duplicated and actual_order != expected_order:
        details.append("order_changed")
    return [{
        "type": "runtime_token_preservation",
        "message": "Protected runtime tokens were not restored exactly once or in required order: " + "; ".join(details),
    }]


__all__ = [
    "ProtectedToken",
    "RUNTIME_PLACEHOLDER_RE",
    "is_runtime_angle_fragment",
    "protect_runtime_tokens",
    "reconcile_line_break_placeholders",
    "restore_runtime_tokens",
    "runtime_token_kind",
    "restore_open_tag_prefixes",
    "strip_foreign_runtime_placeholders",
    "transform_visible_text",
    "validate_runtime_tokens",
    "visible_text_ranges",
]
