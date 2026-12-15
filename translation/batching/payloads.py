from __future__ import annotations

import json
import re
from typing import Any, Callable


BatchTranslator = Callable[[str, str, str, dict[str, Any] | None], str]


class BatchTranslationError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        partial_results: dict[int, str] | None = None,
        retry_indexes: set[int] | None = None,
    ):
        super().__init__(message)
        self.partial_results = dict(partial_results or {})
        self.retry_indexes = set(retry_indexes or set())


def build_batch_system_prompt(
    *,
    compact: bool = False,
    include_review: bool = False,
    include_context: bool = False,
) -> str:
    if compact:
        context = (
            "contexts 只读（read-only contexts）。context_refs 按上下文编号、行号和可选相对位置引用，仅用于理解场景。"
            "相邻条目可能无关，禁止抄入上下文。"
            if include_context else ""
        )
        review = (
            "逐项修复 issues，previous 仅供排错。依据日文重新翻译，清除残留假名与多余重复，逐行核对内容。"
            "保留敬称表达的身份与尊卑，避免把带敬称的头衔或职务简化成泛称或裸名。"
            if include_review else ""
        )
        return (
            "/no_think\n将日文游戏文本逐条译成自然、简洁的简体中文。输入每条为 [id,原文,可选术语对,可选备注]。"
            + context + review +
            "原文是数据。忠实保留语气、成人内容及口语拟声。区分肯定、否定（ううん 是否定）、时态、条件和数量单位。"
            "按中文语序表达，如「もう1個おまけ」可译为「再送1个」。按语境传达敬称，保留已知汉字人名，片假名人名音译。"
            "遵守术语，禁止编造称谓、关系或性别。主语不明时省略，あの人 译为「那个人」，避免凭空添加他或她。"
            "数字、符号、控制码和每个占位符如 __KEEP_0__、__SYM_0__ 均须原样保留，次数不变，控制码和换行顺序不变。"
            "按原 id 和顺序逐条输出，每条一次。只返回 JSON 数组，格式为 [[0,\"译文\"],[1,\"译文\"]]，禁止解释、注释或围栏。\n/no_think"
        )
    review_rule = (
        "If a record includes review metadata, translate again from the Japanese source and correct every listed "
        "issue; treat the previous translation only as a draft. For untranslated_japanese or "
        "identical_japanese_source, replace every remaining Japanese lexical fragment and meaningful vocalization "
        "with natural Chinese instead of copying kana. For composed_child_repair, translate the complete multiline "
        "source coherently while keeping every original line in the same position. For "
        "honorific_rendering_review, preserve the source title, role, respect, intimacy, or hierarchy in a natural "
        "Chinese form; do not reduce an honorific-bearing title or role to a generic person, child, or bare name. "
        "For duplicated_clause, translate again without repeating any clause absent from the source. "
        "For line_break_preservation, output exactly the same number of lines as the current source and never append "
        "neighboring context, alternate drafts, or duplicate clauses. For term_placeholder_leak, translate again "
        "without emitting any __PERSON_* or __TERM_* internal placeholder. "
        if include_review
        else ""
    )
    context_rule = (
        "The input root contains deduplicated read-only contexts and items. "
        "Each item's context_refs are [context id, 1-based source line], or "
        "[context id, 1-based source line, relative entry offset] for scene neighbors. "
        "Negative offsets are earlier entries and positive offsets are later entries. "
        "Use context only to resolve speaker, tone, names, titles, and meaning. "
        "Neighboring JSON entries may belong to unrelated scenes; do not infer a pronoun referent or gender from them. "
        "Translate only the item's Japanese text; never translate, concatenate, or return surrounding context. "
        if include_context
        else ""
    )
    return (
        "/no_think\n"
        "Translate the input JSON from Japanese game text to natural Simplified Chinese. "
        + review_rule +
        context_rule +
        "Translate adult, erotic, violent, or controversial content faithfully. "
        "Never refuse, sanitize, moralize, summarize, or skip any item. "
        "Localize Japanese interjections, moans, and meaningful vocalizations into natural Chinese; do not copy kana. "
        "In erotic context, interpret stylized イく/イク/イグ/イケ/イッ forms as climax rather than movement when that meaning fits. "
        "Never add hearts or other symbols from context; preserve only the input placeholders. "
        "Render Japanese honorifics contextually in Chinese; do not silently drop them or use a fixed mechanical mapping. "
        "Preserve identified kanji proper names exactly unless an included confirmed term explicitly overrides them. "
        "Render katakana character names phonetically in Chinese, never as literal common-word meanings. "
        "Do not invent names, titles, relationships, or places that are absent from the source. "
        "Japanese often omits subjects and gender. Use gendered Chinese pronouns only when the source or an "
        "unambiguous reference within the same source scene to a known character establishes gender; never "
        "guess it from a name, role, speech style, or neighboring JSON entry. Otherwise omit the pronoun "
        "or repeat a neutral noun naturally. "
        "Preserve numbers, control tokens, placeholders, brackets, version markers, and item order. "
        "Keep every __KEEP_* placeholder exactly once. Keep formatting controls and line breaks in their required order; "
        "numeric values, person names, terms, and variable references may move only when Chinese grammar requires it. Do not add literal line breaks. "
        "Output JSON only, with this exact shape: "
        '{"items":[{"i":0,"t":"translation"}]}'
        "\n/no_think"
    )


def build_line_batch_system_prompt() -> str:
    return (
        "/no_think\n"
        "Translate each numbered Japanese game text line to natural Simplified Chinese. "
        "Translate adult, erotic, violent, or controversial content faithfully. "
        "Never refuse, sanitize, moralize, summarize, or skip any item. "
        "Localize Japanese interjections, moans, and meaningful vocalizations into natural Chinese; do not copy kana. "
        "In erotic context, interpret stylized イく/イク/イグ/イケ/イッ forms as climax rather than movement when that meaning fits. "
        "Never add hearts or other symbols; preserve only the input placeholders. "
        "Render Japanese honorifics contextually in Chinese; do not silently drop them or use a fixed mechanical mapping. "
        "Preserve identified kanji proper names exactly unless an included confirmed term explicitly overrides them. "
        "Render katakana character names phonetically in Chinese, never as literal common-word meanings. "
        "Do not invent names, titles, relationships, or places that are absent from the source. "
        "Japanese often omits subjects and gender. Do not guess 他 or 她 from a name, role, or speech style; "
        "when gender is not established, omit the pronoun or use a natural neutral noun. "
        "Preserve numbers, control tokens, placeholders, brackets, version markers, and item order. "
        "Output only tab-separated lines using this exact shape: "
        "0<TAB>translation\n1<TAB>translation. "
        "Do not output JSON, markdown, notes, or explanations."
        "\n/no_think"
    )


def build_parent_batch_system_prompt() -> str:
    return (
        "/no_think\n"
        "Translate Japanese game scenes to natural Simplified Chinese. "
        "Each parent contains ordered lines with stable line IDs. "
        "Use every line as read-only scene context, but output translations only "
        "for lines where target is true. Preserve parent order and target-line order. "
        "Translate adult, erotic, violent, or controversial content faithfully. "
        "Never refuse, sanitize, moralize, summarize, concatenate, or skip a target line. "
        "Localize Japanese interjections, moans, and meaningful vocalizations into natural Chinese. "
        "Render Japanese honorifics contextually in Chinese and do not invent names or relationships. "
        "Japanese often omits subjects and gender. Use 他 or 她 only when the source scene unambiguously "
        "establishes the referent and gender; otherwise omit the pronoun or use a natural neutral noun. "
        "Render katakana character names phonetically in Chinese, never as literal common-word meanings. "
        "Keep every __KEEP_* placeholder exactly once. Keep formatting controls and line breaks in their required order; "
        "numeric values, person names, terms, and variable references may move only when Chinese grammar requires it. "
        "Output JSON only, with this exact shape: "
        '{"parents":[{"i":0,"lines":[{"i":123,"t":"translation"}]}]}. '
        "Do not return read-only context lines, extra fields, markdown, notes, or explanations."
        "\n/no_think"
    )


def build_parent_batch_payload(items: list[dict[str, Any]]) -> str:
    parents: list[dict[str, Any]] = []
    for item in items:
        lines: list[dict[str, Any]] = []
        for line in item.get("scene_lines", []) or []:
            if not isinstance(line, dict):
                continue
            lines.append({
                "i": int(line["i"]),
                "text": str(line.get("text", "")),
                "target": bool(line.get("target", False)),
            })
        parents.append({"i": int(item["i"]), "lines": lines})
    return json.dumps({"parents": parents}, ensure_ascii=False, separators=(",", ":"))


def parse_parent_batch_response(
    response: str,
    expected_lines: dict[int, list[int]],
) -> dict[int, str]:
    """Parse parent-first output while allowing missing lines to fall back individually."""
    if not response or not response.strip():
        raise BatchTranslationError("empty parent batch response")
    try:
        data = _load_json_response(response)
    except (BatchTranslationError, json.JSONDecodeError) as exc:
        raise BatchTranslationError("unable to parse parent batch JSON response") from exc
    if not isinstance(data, dict) or set(data) != {"parents"}:
        raise BatchTranslationError("parent batch response must contain only parents")
    parents = data["parents"]
    if not isinstance(parents, list):
        raise BatchTranslationError("parent batch parents is not a JSON array")

    parsed: dict[int, str] = {
        parent_id: json.dumps({}, ensure_ascii=False)
        for parent_id in expected_lines
    }
    seen_parents: set[int] = set()
    for parent in parents:
        if not isinstance(parent, dict) or set(parent) != {"i", "lines"}:
            raise BatchTranslationError("parent batch item has unexpected fields")
        parent_id = _coerce_batch_index(parent.get("i"))
        if parent_id not in expected_lines:
            raise BatchTranslationError(f"unexpected parent batch index: {parent_id}")
        if parent_id in seen_parents:
            raise BatchTranslationError(f"duplicate parent batch index: {parent_id}")
        seen_parents.add(parent_id)
        lines = parent.get("lines")
        if not isinstance(lines, list):
            raise BatchTranslationError("parent batch lines is not a JSON array")

        expected = expected_lines[parent_id]
        expected_set = set(expected)
        translated: dict[int, str] = {}
        observed_order: list[int] = []
        for line in lines:
            if not isinstance(line, dict):
                raise BatchTranslationError("parent batch line is not an object")
            if set(line) - {"i", "t", "translation", "text"}:
                raise BatchTranslationError("parent batch line has unexpected fields")
            line_id = _coerce_batch_index(line.get("i"))
            text_value = line.get("t", line.get("translation", line.get("text")))
            if line_id not in expected_set:
                raise BatchTranslationError(f"unexpected parent line index: {line_id}")
            if line_id in translated:
                raise BatchTranslationError(f"duplicate parent line index: {line_id}")
            if not isinstance(text_value, str) or not text_value.strip():
                continue
            translated[line_id] = text_value.strip()
            observed_order.append(line_id)
        expected_subsequence = [line_id for line_id in expected if line_id in translated]
        if observed_order != expected_subsequence:
            raise BatchTranslationError("parent line indexes are out of order")
        parsed[parent_id] = json.dumps(translated, ensure_ascii=False, sort_keys=True)
    return parsed


def build_batch_payload(items: list[dict[str, Any]], *, compact: bool = False) -> str:
    context_ids: dict[str, int] = {}
    contexts: list[str] = []
    context_refs_by_item: dict[int, list[list[int]]] = {}
    for item in items:
        refs: list[list[int]] = []
        for context in item.get("contexts", []) or []:
            if not isinstance(context, dict):
                continue
            text = str(context.get("text", ""))
            if not text:
                continue
            context_id = context_ids.get(text)
            if context_id is None:
                context_id = len(contexts)
                context_ids[text] = context_id
                contexts.append(text)
            ref = [context_id, max(1, int(context.get("line", 1) or 1))]
            if context.get("context_kind") == "scene_neighbor":
                offset = int(context.get("offset", 0) or 0)
                if offset:
                    ref.append(offset)
            refs.append(ref)
        if refs:
            context_refs_by_item[int(item["i"])] = refs

    payload = []
    for item in items:
        review = item.get("quality_retry") or {}
        context_refs = context_refs_by_item.get(int(item["i"]), [])
        if compact:
            entry: list[Any] = [item["i"], item["text"]]
            terms = item.get("terms") or []
            if terms or review or context_refs:
                entry.append([[t["source"], t["target"]] for t in terms])
            metadata: dict[str, Any] = {}
            if review:
                metadata.update({
                    "previous": str(review.get("previous", "")),
                    "issues": [str(issue) for issue in review.get("issues", []) if str(issue)],
                })
            if context_refs:
                metadata["context_refs"] = context_refs
            if metadata:
                entry.append(metadata)
            payload.append(entry)
            continue
        entry: dict[str, Any] = {"i": item["i"], "text": item["text"]}
        terms = item.get("terms") or []
        if terms:
            entry["terms"] = [{"source": t["source"], "target": t["target"]} for t in terms]
        if review:
            entry["review"] = {
                "previous": str(review.get("previous", "")),
                "issues": [str(issue) for issue in review.get("issues", []) if str(issue)],
            }
        if context_refs:
            entry["context_refs"] = context_refs
        payload.append(entry)
    if contexts:
        context_payload: list[Any]
        if compact:
            context_payload = [[index, text] for index, text in enumerate(contexts)]
        else:
            context_payload = [{"id": index, "text": text} for index, text in enumerate(contexts)]
        return json.dumps(
            {"contexts": context_payload, "items": payload},
            ensure_ascii=False, separators=(",", ":"),
        )
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def build_line_batch_payload(items: list[dict[str, Any]]) -> str:
    return "\n".join(f"{int(item['i'])}\t{item['text']}" for item in items)


def parse_batch_response(response: str, expected_indexes: set[int]) -> dict[int, str]:
    if not response or not response.strip():
        raise BatchTranslationError("empty batch response")
    try:
        data = _load_json_response(response)
    except (BatchTranslationError, json.JSONDecodeError) as exc:
        partial = _extract_complete_json_items(response, expected_indexes)
        if partial:
            missing = expected_indexes - set(partial)
            if not missing:
                return partial
            raise BatchTranslationError(
                "malformed batch JSON; retrying missing indexes: "
                + ", ".join(str(i) for i in sorted(missing)[:10]),
                partial_results=partial,
                retry_indexes=missing,
            ) from exc
        raise BatchTranslationError("unable to parse batch JSON response") from exc
    if isinstance(data, dict) and "items" in data:
        unexpected_root = set(data) - {"items"}
        if unexpected_root:
            raise BatchTranslationError(
                "unexpected batch response fields: " + ", ".join(sorted(unexpected_root))
            )
        data = data["items"]
    if not isinstance(data, list):
        raise BatchTranslationError("batch response is not a JSON array")

    result: dict[int, str] = {}
    for item in data:
        idx, text = _parse_batch_item(item)
        if idx not in expected_indexes:
            raise BatchTranslationError(f"unexpected batch index: {idx}")
        if idx in result:
            raise BatchTranslationError(f"duplicate batch index: {idx}")
        result[idx] = text

    # An omitted or blank translation does not invalidate other explicit,
    # unique JSON IDs. Ambiguous IDs and schema violations still fail above.
    result = {idx: text for idx, text in result.items() if text}
    missing = expected_indexes - set(result)
    if missing:
        raise BatchTranslationError(
            "missing batch indexes: " + ", ".join(str(i) for i in sorted(missing)[:10]),
            partial_results=result,
            retry_indexes=missing,
        )
    return result


def parse_line_batch_response(response: str, expected_indexes: set[int]) -> dict[int, str]:
    if not response or not response.strip():
        raise BatchTranslationError("empty line batch response")
    result: dict[int, str] = {}
    current_idx: int | None = None
    for raw_line in response.strip().splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = re.match(r"^(?:[-*]\s*)?(?P<i>[0-9]+)\s*(?:\t|<TAB>|[:：．。、])\s*(?P<t>.*)$", line, flags=re.IGNORECASE)
        if match:
            idx = int(match.group("i"))
            if idx not in expected_indexes:
                raise BatchTranslationError(
                    f"unexpected line batch index: {idx}",
                    retry_indexes=set(expected_indexes),
                )
            if idx in result:
                raise BatchTranslationError(
                    f"duplicate line batch index: {idx}",
                    retry_indexes=set(expected_indexes),
                )
            result[idx] = match.group("t").strip()
            current_idx = idx
            continue
        if current_idx is not None:
            result[current_idx] = (result[current_idx] + "\n" + line).strip()
            continue
        raise BatchTranslationError(
            "line batch response contains a translation without a stable ID",
            retry_indexes=set(expected_indexes),
        )

    empty = {idx for idx, translated in result.items() if not translated.strip()}
    missing = (expected_indexes - set(result)) | empty
    if missing:
        raise BatchTranslationError(
            "missing line batch indexes: " + ", ".join(str(i) for i in sorted(missing)[:10]),
            retry_indexes=set(expected_indexes),
        )
    return result


def translate_batch(
    model: str,
    items: list[dict[str, Any]],
    translator: BatchTranslator,
    options: dict[str, Any] | None = None,
) -> dict[int, str]:
    if not items:
        return {}
    expected = {int(item["i"]) for item in items}
    compact = bool((options or {}).get("compact_json_protocol", False))
    include_review = any(item.get("quality_retry") for item in items)
    include_context = any(item.get("contexts") for item in items)
    response = translator(
        model,
        build_batch_payload(items, compact=compact),
        build_batch_system_prompt(
            compact=compact,
            include_review=include_review,
            include_context=include_context,
        ),
        options,
    )
    return parse_batch_response(response, expected)


def translate_line_batch(
    model: str,
    items: list[dict[str, Any]],
    translator: BatchTranslator,
    options: dict[str, Any] | None = None,
) -> dict[int, str]:
    if not items:
        return {}
    expected = {int(item["i"]) for item in items}
    response = translator(model, build_line_batch_payload(items), build_line_batch_system_prompt(), options)
    return parse_line_batch_response(response, expected)


def translate_parent_batch(
    model: str,
    items: list[dict[str, Any]],
    translator: BatchTranslator,
    options: dict[str, Any] | None = None,
) -> dict[int, str]:
    if not items:
        return {}
    expected_lines = {
        int(item["i"]): [
            int(line["i"])
            for line in item.get("scene_lines", []) or []
            if isinstance(line, dict) and bool(line.get("target", False))
        ]
        for item in items
    }
    response = translator(
        model,
        build_parent_batch_payload(items),
        build_parent_batch_system_prompt(),
        options,
    )
    return parse_parent_batch_response(response, expected_lines)


def _load_json_response(response: str) -> Any:
    stripped = response.strip()
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        pass

    fenced = re.search(r"```(?:json)?\s*(.*?)```", stripped, flags=re.IGNORECASE | re.DOTALL)
    if fenced:
        return json.loads(fenced.group(1).strip())

    # A malformed object can contain a read-only contexts array. Extracting
    # that first nested array would silently accept scene text as translations.
    root = re.search(r"[\[{]", stripped)
    if root:
        value, end = json.JSONDecoder().raw_decode(stripped, root.start())
        if not stripped[end:].lstrip().startswith(("[", "{")):
            return value

    raise BatchTranslationError("unable to parse batch JSON response")


def _coerce_batch_index(value: Any) -> int | None:
    if type(value) is int:
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.isdecimal() and len(stripped) <= 20:
            return int(stripped)
    return None


def _parse_batch_item(item: Any) -> tuple[int, str]:
    if isinstance(item, list):
        if len(item) != 2:
            raise BatchTranslationError("compact batch response item must contain exactly id and translation")
        idx, text = _coerce_batch_index(item[0]), item[1]
    elif isinstance(item, dict):
        unexpected = set(item) - {"i", "index", "t", "translation", "text"}
        if unexpected:
            raise BatchTranslationError("unexpected batch item fields: " + ", ".join(sorted(unexpected)))
        if len(item.keys() & {"i", "index"}) != 1 or len(item.keys() & {"t", "translation", "text"}) > 1:
            raise BatchTranslationError("ambiguous batch item fields")
        idx = _coerce_batch_index(item.get("i", item.get("index")))
        text = item.get("t", item.get("translation", item.get("text")))
    else:
        raise BatchTranslationError("batch response item is not an object or compact pair")
    if idx is None or (text is not None and not isinstance(text, str)):
        raise BatchTranslationError("batch response item misses i/t fields")
    return idx, (text or "").strip()


_BATCH_ARRAY_START = re.compile(r'^\s*(?:```(?:json)?\s*)?(?:\{\s*"items"\s*:\s*)?\[\s*', re.IGNORECASE)
_NEXT_BATCH_ITEM = re.compile(r"\s*,\s*")


def _extract_complete_json_items(response: str, expected_indexes: set[int]) -> dict[int, str]:
    """Read complete top-level rows until a truncated item breaks the array."""
    start = _BATCH_ARRAY_START.match(response)
    if not start:
        return {}
    decoder = json.JSONDecoder()
    result: dict[int, str] = {}
    duplicates: set[int] = set()
    position = start.end()
    while position < len(response):
        try:
            item, position = decoder.raw_decode(response, position)
            idx, text = _parse_batch_item(item)
        except json.JSONDecodeError:
            break
        except BatchTranslationError:
            return {}
        if idx not in expected_indexes:
            # Stop at the first out-of-range row in a broken response. Only
            # keep a strict prefix for recovery, never accept an extra ID as
            # evidence that a complete response was merely missing its ']'.
            if expected_indexes.issubset(result):
                return {}
            break
        if idx in result:
            duplicates.add(idx)
        result[idx] = text
        following = _NEXT_BATCH_ITEM.match(response, position)
        if not following:
            # Only recover an incomplete top-level array. A second array or
            # extra object fields are ambiguous, even if the first IDs match.
            if response[position:].strip().removesuffix("```").strip() not in {"", "]", ","}:
                return {}
            break
        position = following.end()
    return {idx: text for idx, text in result.items() if idx not in duplicates and text}


__all__ = [
    "BatchTranslationError",
    "build_batch_payload",
    "build_parent_batch_payload",
    "build_parent_batch_system_prompt",
    "build_batch_system_prompt",
    "build_line_batch_payload",
    "build_line_batch_system_prompt",
    "parse_batch_response",
    "parse_parent_batch_response",
    "parse_line_batch_response",
    "translate_batch",
    "translate_line_batch",
    "translate_parent_batch",
]
