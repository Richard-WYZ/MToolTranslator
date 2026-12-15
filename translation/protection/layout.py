"""Extract MTool field syntax without treating the message itself as code."""

from __future__ import annotations

import re


_SPACE = " \t\u3000"
_FIELD_PREFIX = re.compile(
    r"(?:表示テキスト|表示文字列|表示メッセージ|テキスト|メッセージ|説明文|選択肢)"
    r"[ \t\u3000]*=(?!=)[ \t\u3000]*"
)


def split_message_wrapper(text: str) -> tuple[str, str, str] | None:
    """Split single-line field assignments and exported edge quotes.

    MTool can emit both a complete message and variants with just the opening
    or closing ASCII quote. Only consume the outer delimiters, never Japanese
    dialogue punctuation or embedded quotes.
    """
    if not text or not ("=" in text or '"' in text or "'" in text):
        return None
    if "\r" in text or "\n" in text:
        return None
    start = len(text) - len(text.lstrip(_SPACE))
    end = len(text.rstrip(_SPACE))
    field = _FIELD_PREFIX.match(text, start)
    if field:
        start = field.end()
    leading = text[start:start + 1]
    trailing = text[end - 1:end]
    quotes = ('"', "'")
    if leading in quotes or trailing in quotes:
        if leading in quotes and trailing in quotes and leading != trailing:
            return None
        start += int(leading in quotes)
        end -= int(trailing in quotes)
    elif not field:
        return None
    value = text[start:end]
    body = value.strip(_SPACE)
    if field and not body:
        return text, "", ""
    if not body or '"' in body or "'" in body:
        return None
    start += len(value) - len(value.lstrip(_SPACE))
    return text[:start], body, text[start + len(body):]


_LOCALIZED_FIELDS = {
    "表示テキスト": {"显示文本", "表示文本", "显示文字", "顯示文本", "顯示文字"},
    "表示文字列": {"显示字符串", "顯示字串"},
    "表示メッセージ": {"显示消息", "显示信息", "顯示訊息"},
    "テキスト": {"文本", "文字"},
    "メッセージ": {"消息", "信息", "訊息"},
    "説明文": {"说明文", "说明文字", "說明文"},
    "選択肢": {"选项", "選項"},
}


def restore_message_field(source: str, current: str) -> str | None:
    """Restore a known translated field name without guessing at the message."""
    if "=" not in source or "=" not in current:
        return None
    field, _, _ = source.partition("=")
    label, _, body = current.partition("=")
    if label.strip() not in _LOCALIZED_FIELDS.get(field.strip(), ()):
        return None
    original = split_message_wrapper(source)
    translated = split_message_wrapper(field + "=" + body)
    if not original or not original[1] or not translated or not translated[1]:
        return None
    # An export can deliberately end mid-quote. Accept an extra matching
    # closing delimiter only on an otherwise unambiguous wrapped field.
    if original[0].rstrip() != translated[0].rstrip():
        return None
    end = translated[2].strip()
    paired = end in ('"', "'") and original[0].rstrip().endswith(end)
    if original[2].strip() != end and not (paired and not original[2].strip()):
        return None
    return original[0] + translated[1] + original[2]


__all__ = ["restore_message_field", "split_message_wrapper"]
