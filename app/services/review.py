from __future__ import annotations

import os
import re
import threading
import time
import unicodedata
import uuid
from collections import defaultdict
from typing import Any, Mapping, MutableMapping
from weakref import WeakValueDictionary

from fastapi import HTTPException
from app.services.files import translated_path
from app.services.task_coordinator import default_task_coordinator
from translation import checkpoint
from translation.config import output_constraints
from translation.input import is_mtool_items, load_json_items
from translation.output import TranslationWriter
from translation.quality import get_violations, translation_issues


_ACTIONABLE_STATUSES = {"translated_needs_review", "review_required"}
_REVIEW_CACHE: dict[str, dict[str, Any]] = {}
_REVIEW_CACHE_LOCK = threading.RLock()
_PROJECT_LOCKS: WeakValueDictionary = WeakValueDictionary()
_CACHE_PROJECTS = 2

_ISSUE_LABELS = {
    "review_required": "翻译失败",
    "validation_issue": "建议复核",
    "model_refusal": "模型拒译",
    "untranslated_japanese": "日文残留",
    "identical_japanese_source": "日文未翻译",
    "japanese_residue": "日文残留",
    "empty_translation": "译文为空",
    "english_residue": "英文残留",
    "line_too_long": "单行过长",
    "too_many_lines": "行数过多",
    "length_expansion": "译文过长",
    "short_label_expansion": "短标签过长",
    "term_preservation": "术语不一致",
    "term_placeholder_leak": "术语占位符残留",
    "internal_placeholder_leak": "内部占位符残留",
    "runtime_token_preservation": "控制符或变量不一致",
    "resource_identifier_preservation": "资源标识不一致",
    "symbol_preservation": "符号不一致",
    "line_break_preservation": "换行不一致",
    "numeric_preservation": "数字不一致",
    "numeric_value_preservation": "数字不一致",
    "version_marker_lost": "版本号缺失",
    "marker_lost": "标记缺失",
    "marker_loss": "标记缺失",
    "missing_output_key": "缺少原文键",
    "replacement_character_corruption": "译文乱码",
    "honorific_rendering_review": "敬语需核对",
    "uncertain_person_name": "人名待确认",
    "unsupported_glossary_name": "术语引入了额外人名",
    "unsupported_proper_name": "译文多出专名",
    "contextual_term_pollution": "术语带入多余内容",
    "glossary_contextual_expansion": "术语带入上下文",
    "glossary_proper_name_pollution": "术语混入专名",
    "glossary_short_term_expansion": "术语译文过长",
    "glossary_repair_unverified": "术语修复待核对",
    "glossary_update_pending": "术语变更待更新",
    "context_contamination": "混入其他行内容",
    "suspected_meta_response": "疑似模型解释",
    "short_fragment_repetition": "片段重复",
    "duplicated_clause": "语句重复",
    "reply_polarity": "肯定与否定相反",
    "ambiguous_plant_term": "植物与角色译名歧义",
    "duration_unit": "时间单位改变",
    "suspicious_artifact": "疑似多余字符",
    "composed_dependency_needs_review": "关联行待复核",
    "composed_dependency_review_required": "关联行翻译失败",
    "request_error": "模型请求失败",
    "translation_error": "翻译请求失败",
    "transport_error": "连接失败",
    "timeout": "请求超时",
    "api_batch_transport_error": "批次请求失败",
    "api_batch_response_error": "模型返回格式异常",
    "api_quota_exhausted": "模型额度已用完",
    "retranslation_failed": "重译失败，已保留旧译文",
    "api_request_fallback": "接口请求失败后已切换",
    "api_content_filter_fallback": "内容过滤后已切换",
    "api_parallel_batch_retry_failed": "并发批次重试失败",
    "batch_fallback": "批次失败后已切换",
    "batch_fallback_error": "批次回退失败",
    "fallback_error": "备用模型请求失败",
    "term_retry_error": "术语重试失败",
    "english_retry_error": "英文残留重试失败",
    "sensitive_parent_repair_failed": "关联行修复失败",
    "ai_review_error": "AI 复核失败",
}
_ISSUE_FILTERS = {
    "refusal": {"model_refusal"},
    "term": {"term_preservation", "ambiguous_plant_term"},
    "english": {"english_residue"},
    "symbol": {"symbol_preservation"},
    "length": {"line_too_long", "too_many_lines"},
    "japanese": {"untranslated_japanese", "identical_japanese_source", "japanese_residue"},
    "format": {
        "duration_unit",
        "runtime_token_preservation", "symbol_preservation", "line_break_preservation",
        "internal_placeholder_leak", "term_placeholder_leak", "resource_identifier_preservation",
        "numeric_preservation", "numeric_value_preservation", "marker_lost", "marker_loss",
        "version_marker_lost", "missing_output_key", "replacement_character_corruption", "api_batch_response_error",
    },
    "transport": {
        "retranslation_failed",
        "request_error", "translation_error", "api_request_fallback", "api_content_filter_fallback",
        "api_batch_transport_error", "api_quota_exhausted",
        "api_parallel_batch_retry_failed", "batch_fallback", "batch_fallback_error", "fallback_error",
        "english_retry_error", "term_retry_error", "ai_review_error", "transport_error", "timeout",
    },
}
_AI_FILTERS = ("ai_reclassified", "ai_fixed", "ai_confirmed", "ai_unresolved", "ai_conflict", "ai_pending")
_FILTERS = (
    "all", "translated", "issues", "required", "advisory", "preserved", "violated", "pending",
    "manual", "draft", "my_edits", "done", "diagnostics", "batch_undo", "sampled", "sample_attention",
    *_ISSUE_FILTERS, *_AI_FILTERS,
)


def _project_lock(path: str):
    # Cold loads and edits must serialize per project, not across the entire library.
    with _REVIEW_CACHE_LOCK:
        return _PROJECT_LOCKS.setdefault(os.path.normcase(os.path.abspath(path)), threading.RLock())


def checkpoint_path_review(file_path: str) -> str:
    return f"{os.path.abspath(file_path)}.checkpoint.json"


def load_checkpoint_data(file_path: str) -> dict:
    import json

    checkpoint_path = checkpoint_path_review(file_path)
    if os.path.exists(checkpoint_path):
        with open(checkpoint_path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    return {}


def save_checkpoint_data(file_path: str, data: dict) -> None:
    import json

    checkpoint_path = checkpoint_path_review(file_path)
    checkpoint_dir = os.path.dirname(checkpoint_path)
    if checkpoint_dir:
        os.makedirs(checkpoint_dir, exist_ok=True)
    with open(checkpoint_path, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)


def find_glossary_hits(original: str, glossary_terms: dict) -> list:
    if not original or not glossary_terms:
        return []
    hits = []
    for source, target in glossary_terms.items():
        if source in original:
            hits.append({"source": source, "target": target})
    return hits


def checkpoint_violations(cp_entry: dict, status: str) -> list[dict]:
    violations = []
    if isinstance(cp_entry, dict):
        for issue in cp_entry.get("issues") or []:
            if not isinstance(issue, dict):
                continue
            issue_type = str(issue.get("type", "translation_issue"))
            violations.append({
                "type": issue_type,
                "message": issue.get("message", issue_type),
            })
    if status == "failed_refusal" and not any(item.get("type") == "model_refusal" for item in violations):
        violations.append({"type": "model_refusal", "message": "Model refused translation; manual review is required."})
    if status == "failed_untranslated" and not any(item.get("type") == "untranslated_japanese" for item in violations):
        violations.append({"type": "untranslated_japanese", "message": "Model returned Japanese source text; manual review is required."})
    return violations


def is_reviewed_status(status: str) -> bool:
    return status in (
        "done",
        "failed_refusal",
        "failed_untranslated",
        "translated",
        "translated_needs_review",
        "review_required",
        "preserved",
    )


def normalized_review_status(status: str) -> str:
    raw_status = str(status or "pending")
    return checkpoint.LEGACY_STATUS_MAP.get(raw_status, raw_status)


def review_violations(translated_text: str, cp_entry: dict, status: str, max_chars: int, max_lines: int) -> list[dict]:
    status = normalized_review_status(status)
    if status in ("pending", "preserved") or not is_reviewed_status(status):
        return []
    violations = get_violations(translated_text, max_chars=max_chars, max_lines=max_lines)
    if cp_entry.get("issues"):
        violations.extend(checkpoint_violations(cp_entry, status))
    if len(violations) < 2:
        return violations
    unique: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for violation in violations:
        key = (str(violation.get("type", "")), str(violation.get("message", "")))
        if key not in seen:
            unique.append(violation)
            seen.add(key)
    return unique


def _column_filters(column: dict) -> set[str]:
    """Classify each column once, instead of scanning all filters for every row."""
    status = column.get("status")
    actionable = status in _ACTIONABLE_STATUSES and not column.get("derived_review")
    names = {"all"}
    if actionable:
        names.add("issues")
        names.add("required" if status == "review_required" else "advisory")
    elif status in {"translated", "pending", "preserved"}:
        names.add(status)
    if status in {"translated", "preserved"}:
        names.add("done")
    if column.get("manual_action"):
        names.add("my_edits")
    if column.get("undo_batch"):
        names.add("batch_undo")
    if (column.get("ai_review") or {}).get("sampled") and not column.get("manual_action"):
        names.add("sampled")
        if column["ai_review"].get("status") in {"suggested", "unresolved"}:
            names.add("sample_attention")
    if column.get("manual_confirmed"):
        names.add("manual")
    if column.get("manual_action") == "draft":
        names.add("draft")
    ai_status = (column.get("ai_review") or {}).get("status")
    if ai_status and f"ai_{ai_status}" in _AI_FILTERS:
        names.add(f"ai_{ai_status}")
    elif actionable:
        names.add("ai_pending")
    if column.get("is_refusal"):
        names.add("refusal")
    violations = column.get("violations")
    reasons = column.get("review_reasons")
    if violations:
        names.add("violated")
        if not actionable:
            names.add("diagnostics")
    if violations or reasons:
        codes = {str(item.get("type", "")) for item in violations or [] if isinstance(item, dict)}
        codes.update(str(reason) for reason in reasons or [])
        names.update(name for name, types in _ISSUE_FILTERS.items() if not codes.isdisjoint(types))
    return names


def review_filter_matches(columns: list[dict], filter_name: str) -> bool:
    if filter_name not in _FILTERS or filter_name == "all":
        return bool(columns)
    return any(filter_name in _column_filters(column) for column in columns)


def _review_stats(rows: dict[str, list[int]], total_rows: int) -> dict[str, int]:
    return {
        "total": len(rows["all"]),
        "reviewed": len(rows["translated"]) + len(rows["preserved"]),
        "needs_review": len(rows["issues"]),
        "required_review": len(rows["required"]),
        "advisory_review": len(rows["advisory"]),
        "system_preserved": len(rows["preserved"]),
        "pending": len(rows["pending"]),
        "my_edits": len(rows["my_edits"]),
        "done": len(rows["done"]),
        "confirmed_translation": len(rows["translated"]),
        "violations_count": len(rows["violated"]),
        "diagnostics_count": len(rows["diagnostics"]),
        "total_rows": total_rows,
        **{name: len(rows[name]) for name in _AI_FILTERS},
    }


def _index_totals(ctx: dict) -> None:
    rows = ctx["rows_by_filter"]
    ctx["stats"] = _review_stats(rows, ctx["total_rows"])
    ctx["retryable_rows"] = frozenset(
        row for row in rows["required"] if not ctx["columns_by_row"][row][0]["manual_action"]
    )


def review_totals(ctx: dict) -> dict:
    batch = max(
        (ctx["columns_by_row"][row][0]["undo_batch"] for row in ctx["rows_by_filter"]["batch_undo"]),
        default="",
    )
    return {
        "stats": ctx["stats"],
        "undo_batch": batch,
        "filter_counts": {name: len(rows) for name, rows in ctx["rows_by_filter"].items()},
    }


def _search_text(value: str) -> str:
    # Compatibility folding includes full-width Latin text and half-width kana.
    return unicodedata.normalize("NFKC", value).casefold()


def _search_reasons(column: dict) -> str:
    ai_message = column["ai_review"].get("message")
    if not column["violations"] and not column["review_reasons"] and not ai_message:
        return ""
    terms = list(column["review_reasons"])
    if ai_message:
        terms.append(str(ai_message))
    for issue in column["violations"]:
        terms.extend((str(issue.get("type", "")), str(issue.get("message", ""))))
    labels = [_ISSUE_LABELS[term] for term in terms if term in _ISSUE_LABELS]
    return _search_text("\n".join(dict.fromkeys([*terms, *labels])))


def _file_stamp(path: str) -> tuple[int, int] | None:
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return stat.st_mtime_ns, stat.st_size


def _review_signature(file_path: str) -> tuple[Any, ...]:
    from translation.review.ai import ai_review_store_path

    return (
        _file_stamp(file_path),
        _file_stamp(translated_path(file_path)),
        _file_stamp(checkpoint.get_checkpoint_path(file_path)),
        _file_stamp(checkpoint.get_checkpoint_journal_path(file_path)),
        _file_stamp(checkpoint.get_glossary_path(file_path)),
        _file_stamp(ai_review_store_path(file_path)),
        output_constraints(),
    )


def invalidate_review_cache(file_path: str) -> None:
    with _project_lock(file_path), _REVIEW_CACHE_LOCK:
        _REVIEW_CACHE.pop(os.path.abspath(file_path), None)


def _cache_snapshot(file_path: str, ctx: dict) -> None:
    key = os.path.abspath(file_path)
    with _REVIEW_CACHE_LOCK:
        _REVIEW_CACHE.pop(key, None)
        _REVIEW_CACHE[key] = ctx
        while len(_REVIEW_CACHE) > _CACHE_PROJECTS:
            _REVIEW_CACHE.pop(next(iter(_REVIEW_CACHE)))


def _manual_structure_issues(source: str, translated: str) -> list[dict]:
    """Warn about damaged game syntax without reopening a deliberate manual decision."""
    return [
        issue for issue in translation_issues(source, translated)
        if issue["type"] in _ISSUE_FILTERS["format"] or issue["type"] == "empty_translation"
    ]


def _labeled_violations(violations: list[dict]) -> list[dict]:
    return [
        {**issue, "label": _ISSUE_LABELS.get(issue.get("type"), issue.get("type") or "翻译提示")}
        for issue in violations
    ]


def _review_column(ctx: dict, row: int, entry: dict, translated: str) -> dict:
    source = ctx["source_texts"][row]
    previous = (ctx.get("previous_rows") or {}).get(str(row))
    if not isinstance(previous, (list, tuple)) or len(previous) != 2:
        previous = ("", "")
    status = "pending" if entry.get("pending_retranslation") else normalized_review_status(entry.get("status", "pending"))
    violations = review_violations(translated, entry, status, ctx["max_chars"], ctx["max_lines"])
    ai_metadata = ctx["ai_review_by_row"].get(row) or {}
    if ai_metadata and str(ai_metadata.get("translation", "")) != translated:
        ai_metadata = {}
    manual_action = entry["manual_review"]["action"] if checkpoint.manual_review_matches(entry, source) else ""
    if manual_action in ("draft", "accept"):
        violations.extend(_manual_structure_issues(source, translated))
    reasons = entry.get("review_reasons") or []
    return {
        "col": 0,
        "key": source,
        "original": source,
        "translated": translated,
        "status": status,
        "violations": violations,
        "is_refusal": any(item.get("type") == "model_refusal" for item in violations),
        "derived_review": checkpoint.is_derived_composition_review(entry),
        "entry_classification": entry.get("entry_classification", ""),
        "model_identifier": entry.get("model_identifier", ""),
        "batch_id": entry.get("batch_id", ""),
        "retry_count": int(entry.get("retry_count", 0) or 0),
        "review_reasons": [str(reason) for reason in reasons] if isinstance(reasons, list) else [str(reasons)],
        "updated_at": entry.get("updated_at", ""),
        "ai_review": ai_metadata,
        "manual_action": manual_action,
        "undo_batch": str((entry.get("manual_batch") or {}).get("id") or "") if manual_action == "accept" else "",
        "previous_source": str(previous[0] or ""),
        "previous_translation": str(previous[1] or ""),
        "pending_retranslation": bool(entry.get("pending_retranslation")),
        "manual_confirmed": status == "translated" and manual_action == "accept",
    }


def _build_review_context(file_path: str, signature: tuple[Any, ...]) -> dict:
    from translation.terminology import Glossary
    from translation.review.ai import latest_ai_review_by_row

    if os.path.splitext(file_path)[1].lower() != ".json":
        raise HTTPException(status_code=400, detail="Only MTool JSON files are supported")
    try:
        original_items = load_json_items(file_path)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"Invalid JSON file: {exc}") from exc
    if not is_mtool_items(original_items):
        raise HTTPException(status_code=400, detail="Only flat MTool JSON mappings are supported")
    output_path = translated_path(file_path)
    output_items = load_json_items(output_path) if os.path.isfile(output_path) else []
    checkpoint_data = checkpoint.load_checkpoint(file_path, share_model_configuration=True)
    cp_entries = checkpoint_data.get("entries", {})
    if not isinstance(cp_entries, dict):
        cp_entries = {}
    max_chars, max_lines = output_constraints()
    glossary = Glossary(file_path=checkpoint.get_glossary_path(file_path))

    # MTool JSON keys are authoritative even when the original values are empty.
    sources = [key for key, _ in original_items]
    translated_texts: list[str] = []
    columns_by_row: list[list[dict]] = []
    reasons: list[str] = []
    rows_by_filter: dict[str, list[int]] = {name: [] for name in _FILTERS}
    ctx = {
        "signature": signature,
        "file_type": "json",
        "original_items": original_items,
        "output_items": output_items,
        "output_aligned": len(output_items) == len(sources),
        "has_compositions": False,
        "mtool": True,
        "total_rows": len(original_items),
        "header": ["Key", "Value"],
        "cp_entries": cp_entries,
        "project_model": str(checkpoint_data.get("model") or ""),
        "previous_rows": checkpoint_data.get("previous_rows") or {},
        "project_configuration": checkpoint_data.get("model_configuration") or {},
        "ai_review_by_row": latest_ai_review_by_row(file_path),
        "max_chars": max_chars,
        "max_lines": max_lines,
        "glossary_terms": glossary.terms,
        "source_texts": sources,
        "translated_texts": translated_texts,
        "search_results": {},
        "columns_by_row": columns_by_row,
        "rows_by_filter": rows_by_filter,
        "search_reasons": reasons,
    }
    for row, source in enumerate(sources):
        entry = cp_entries.get(f"{row}_0", {})
        if not isinstance(entry, dict) or entry.get("original", source) != source:
            entry = {}
        output = ""
        if row < len(output_items):
            key, value = output_items[row]
            if key == source and isinstance(value, str):
                output = value
            else:
                ctx["output_aligned"] = False
        if entry.get("status") in checkpoint.FINAL_STATUSES and isinstance(entry.get("translated"), str):
            output = entry["translated"]
        translated_texts.append(output)
        if not source.strip():
            columns_by_row.append([])
            reasons.append("")
            continue
        column = _review_column(ctx, row, entry, output)
        if column["entry_classification"] == "composed_multiline":
            ctx["has_compositions"] = True
        columns_by_row.append([column])
        reasons.append(_search_reasons(column))
        for name in _column_filters(column):
            rows_by_filter[name].append(row)

    _index_totals(ctx)
    ctx["search_sources"] = [_search_text(text) for text in sources]
    ctx["search_targets"] = [_search_text(text) for text in translated_texts]
    return ctx


def load_review_context(file_path: str) -> dict:
    if not os.path.isfile(file_path):
        raise HTTPException(status_code=404, detail=f"File does not exist: {file_path}")
    cache_key = os.path.abspath(file_path)
    with _project_lock(file_path):
        signature = _review_signature(file_path)
        with _REVIEW_CACHE_LOCK:
            cached = _REVIEW_CACHE.get(cache_key)
            if cached and cached.get("signature") == signature:
                return cached
        context = _build_review_context(file_path, signature)
        _cache_snapshot(file_path, context)
        return context


def _snapshot_after_edits(
    ctx: dict, output_items: list[tuple[str, str]], changes: dict[str, dict], signature: tuple,
) -> dict:
    """Publish a new snapshot without changing results already being paged or exported."""
    updated = {
        **ctx,
        "signature": signature,
        "output_items": output_items,
        "cp_entries": {**ctx["cp_entries"], **changes},
        "search_results": {},
        "rows_by_filter": ctx["rows_by_filter"].copy(),
    }
    for field in ("translated_texts", "columns_by_row", "search_targets", "search_reasons"):
        updated[field] = ctx[field].copy()
    removed: dict[str, set[int]] = defaultdict(set)
    added: dict[str, list[int]] = defaultdict(list)
    for entry in changes.values():
        row = entry["row"]
        translated = entry["translated"]
        updated["translated_texts"][row] = translated
        updated["search_targets"][row] = _search_text(translated)
        if not ctx["columns_by_row"][row]:
            continue
        column = _review_column(updated, row, entry, translated)
        updated["columns_by_row"][row] = [column]
        updated["search_reasons"][row] = _search_reasons(column)
        before = _column_filters(ctx["columns_by_row"][row][0])
        after = _column_filters(column)
        for name in before - after:
            removed[name].add(row)
        for name in after - before:
            added[name].append(row)
    indexes = updated["rows_by_filter"]
    for name in removed.keys() | added.keys():
        exclude = removed[name]
        previous = indexes[name]
        kept = [row for row in previous if row not in exclude] if exclude else previous
        indexes[name] = sorted(kept + added[name]) if added[name] else kept
    _index_totals(updated)
    return updated


def _restore_editor_breaks(source: str, text: str) -> str:
    # Browser textareas expose all line breaks as LF. Restore the exact source
    # sequence only when each user-entered break has one unambiguous counterpart.
    if "\r" not in source or "\r" in text or "\n" not in text:
        return text
    breaks = re.findall(r"\r\n|\r|\n", source)
    if len(breaks) != text.count("\n"):
        return text
    parts = text.split("\n")
    return parts[0] + "".join(separator + part for separator, part in zip(breaks, parts[1:]))


def _prepare_edits(ctx: dict, edits: list[dict]) -> list[dict]:
    # Validate the entire selection before applying even the first edit.
    records = []
    seen: set[int] = set()
    for edit in edits:
        row = edit.get("row")
        if type(row) is not int or not 0 <= row < ctx["total_rows"]:
            raise HTTPException(status_code=400, detail=f"Row out of range: {row}")
        if row in seen:
            raise HTTPException(status_code=400, detail=f"Duplicate row: {row}")
        seen.add(row)
        source = ctx["source_texts"][row]
        previous = ctx["translated_texts"][row]
        if edit.get("expected_original") is not None and edit["expected_original"] != source:
            raise HTTPException(status_code=409, detail=f"第 {row + 1} 行原文已变化，草稿仍保留，请重新检查此条译文")
        expected = edit.get("expected_translation")
        if expected is not None and (expected != previous or expected != ctx["output_items"][row][1]):
            raise HTTPException(status_code=409, detail=f"第 {row + 1} 行译文已变化，草稿仍保留，请重新检查此条译文")

        action = str(edit.get("action") or "accept").lower()
        if action not in ("accept", "draft", "preserve"):
            raise HTTPException(status_code=400, detail=f"Unsupported review action: {action}")
        text = source if action == "preserve" else edit.get("text")
        if not isinstance(text, str) or (action != "preserve" and source.strip() and not text.strip()):
            raise HTTPException(status_code=400, detail=f"第 {row + 1} 行缺少译文")
        text = _restore_editor_breaks(source, text)
        status = {"accept": "translated", "draft": "translated_needs_review", "preserve": "preserved"}[action]
        records.append({
            "row": row, "col": 0, "original": source, "translated": text,
            "status": checkpoint.normalize_status(status, original=source, translated=text),
            "manual_review": {"action": action, "source": source, "translation": text},
        })
    return records


def _recompose_edited_lines(ctx: dict, file_path: str, output_items: list, edits: list[dict]) -> list[dict]:
    """Keep generated multiline values in sync without touching independent edits."""
    if not ctx["has_compositions"]:
        return []
    from translation.analysis import MToolCompositionPlan, apply_mtool_compositions, build_mtool_composition_plan

    # Build the reverse index lazily, once per source file, without prompt context.
    if "parents_by_child" not in ctx:
        full = build_mtool_composition_plan(ctx["original_items"], context_max_chars=0, context_max_per_item=0)
        parents = defaultdict(list)
        for parent in full.entries.values():
            for child in parent.dependency_indexes:
                parents[child].append(parent)
        ctx["parents_by_child"] = parents
    edited = {edit["row"]: edit for edit in edits}
    affected = {}
    entries = {}
    for row in edited:
        for parent in ctx["parents_by_child"].get(row, ()):
            index = parent.parent_index
            previous = ctx["cp_entries"].get(f"{index}_0") or {}
            if (
                index in edited or index in affected
                or previous.get("entry_classification") != "composed_multiline"
                or previous.get("original") != parent.source
                or previous.get("translated") != output_items[index][1]
                or checkpoint.manual_review_matches(previous, parent.source)
            ):
                continue
            affected[index] = parent
            entries[(index, 0)] = previous
            for child in parent.dependency_indexes:
                entries[(child, 0)] = edited.get(child) or ctx["cp_entries"].get(f"{child}_0", {})
    records = []
    if affected:
        apply_mtool_compositions(
            MToolCompositionPlan(entries=affected, contexts_by_child={}, canonical_parent_by_child={}),
            translated_items=output_items, checkpoint_entries=entries, file_path=file_path,
            progress_records=records, processed_targets=0, total_targets=0, progress_callback=None,
            save_record=checkpoint.save_or_buffer_progress, mark_dirty=lambda: None,
            emit_progress=lambda *args, **kwargs: None, progress_status=lambda status: status,
        )
    return records


def _remember_batch(ctx: dict, records: list[dict]) -> None:
    """Store undo evidence in the same journal entry as the confirmation."""
    batch_id = f"{time.time_ns():020d}-{uuid.uuid4().hex[:8]}"
    for record in records:
        row = record["row"]
        before = ctx["cp_entries"].get(f"{row}_0")
        if not before or before.get("original") != record["original"] or before.get("pending_retranslation"):
            continue
        if before.get("status") not in _ACTIONABLE_STATUSES or record["manual_review"]["action"] != "accept":
            continue
        # Keep the model identity at the normal top-level so checkpoint
        # compression continues to share it across thousands of selected rows.
        snapshot = {k: v for k, v in before.items() if k not in {
            "row", "col", "source_hash", "normalized_source", "output_translation",
            "validation_issues", "model_configuration", "updated_at", "manual_batch",
        }}
        record["model_configuration"] = before.get("model_configuration")
        record["manual_batch"] = {"id": batch_id, "total": len(records), "before": snapshot}


def _undo_records(ctx: dict, batch_id: str) -> tuple[list[dict], int]:
    records = []
    total = 0
    for row in ctx["rows_by_filter"]["batch_undo"]:
        current = ctx["cp_entries"][f"{row}_0"]
        batch = current["manual_batch"]
        if batch.get("id") != batch_id:
            continue
        total = max(total, int(batch.get("total") or 0))
        prior = batch["before"]
        source = ctx["source_texts"][row]
        if (prior.get("original") != source or current["translated"] != ctx["output_items"][row][1]
                or not checkpoint.manual_review_matches(current, source)):
            continue
        records.append({**prior, "row": row, "col": 0, "model_configuration": current.get("model_configuration")})
    return records, max(0, total - len(records))


def _apply_edits(
    file_path: str, edits: list[dict], task: Any, *, remember_batch: bool = False, undo_id: str = "",
) -> dict:
    ctx = load_review_context(file_path)
    output_path = translated_path(file_path)
    if not os.path.isfile(output_path):
        raise HTTPException(status_code=404, detail="译文文件尚未生成，请先翻译")
    if not ctx["output_aligned"]:
        raise HTTPException(status_code=409, detail="译文文件的键或顺序已变化，请检查文件后重试")
    skipped = 0
    if undo_id:
        records, skipped = _undo_records(ctx, undo_id)
    else:
        records = _prepare_edits(ctx, edits)
        if remember_batch:
            _remember_batch(ctx, records)
    if not records:
        return {"ok": True, "saved_count": 0, "skipped": skipped, **review_totals(ctx)}

    output_items = ctx["output_items"].copy()
    for record in records:
        output_items[record["row"]] = (record["original"], record["translated"])
    derived = _recompose_edited_lines(ctx, file_path, output_items, records)
    if _review_signature(file_path) != ctx["signature"]:
        raise HTTPException(status_code=409, detail="项目已更新，请刷新后再保存")
    if not os.path.isfile(checkpoint.get_checkpoint_path(file_path)):
        # Keep older projects with only a progress journal visible in history.
        checkpoint.init_checkpoint(file_path, total=ctx["total_rows"], share_model_configuration=True)

    writer = TranslationWriter("json", output_items, output_path, periodic_enabled=False)

    def write_output() -> None:
        # A different editor may have written while this batch was prepared.
        if (_file_stamp(file_path), _file_stamp(output_path)) != ctx["signature"][:2]:
            raise HTTPException(status_code=409, detail="原文或译文已变化，请刷新后再保存")
        writer.flush()

    changes = checkpoint.commit_progress_batch(file_path, records + derived, write_output=write_output)
    result = {"ok": True, "saved_count": len(records), "skipped": skipped}
    if task:
        for entry in changes.values():
            task.update_output_cell(entry["row"], 0, entry["translated"])
        # The running worker may have committed other rows while it paused.
        invalidate_review_cache(file_path)
    else:
        updated = _snapshot_after_edits(ctx, output_items, changes, _review_signature(file_path))
        _cache_snapshot(file_path, updated)
        result.update(review_totals(updated))
    if len(records) == 1 and not undo_id:
        record = records[0]
        row = record["row"]
        if task:
            column = _review_column(ctx, row, changes[f"{row}_0"], record["translated"])
        else:
            column = next(iter(updated["columns_by_row"][row]), {})
        result.update(
            status=record["manual_review"]["action"], text=record["translated"],
            violations=_labeled_violations(column.get("violations", [])),
        )
    return result


def save_review_edits(
    file_path: str,
    edits: list[dict],
    *,
    tasks: MutableMapping[str, Any],
    ai_review_tasks: Mapping[str, Any] | None,
    remember_batch: bool = False,
    undo_id: str = "",
) -> dict:
    from app.services.glossary import pause_and_flush_for_edit, resume_after_edit

    coordinator = default_task_coordinator()
    try:
        with _project_lock(file_path), coordinator.cleanup_reservation(file_path):
            if ai_review_tasks and coordinator.active_review(ai_review_tasks, file_path):
                raise HTTPException(status_code=409, detail="AI 复核正在更新译文，请在复核结束后保存")
            task = coordinator.active_translation(tasks, file_path)
            was_running = bool(task and task.status == "running")
            try:
                if task and undo_id:
                    raise HTTPException(status_code=409, detail="翻译结束后可以撤销批量确认")
                if task:
                    if task.status not in ("running", "paused"):
                        raise HTTPException(status_code=409, detail="翻译任务正在切换状态，请稍后再保存")
                    task, was_running = pause_and_flush_for_edit(tasks, file_path)
                    # Acquire after flushing so the worker can finish its last
                    # write. Register the manual revision before it can resume.
                    from translation.checkpoint.live import COMMIT_LOCK

                    with COMMIT_LOCK:
                        return _apply_edits(file_path, edits, task, remember_batch=remember_batch)
                return _apply_edits(file_path, edits, task, remember_batch=remember_batch, undo_id=undo_id)
            finally:
                resume_after_edit(task, was_running)
    except HTTPException:
        raise
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"保存译文失败，{exc}") from exc


def build_review_row(ctx: dict, row: int) -> dict:
    if row < 0 or row >= ctx["total_rows"]:
        raise HTTPException(status_code=400, detail=f"Row out of range: {row}, total rows: {ctx['total_rows']}")

    columns = [dict(column) for column in ctx["columns_by_row"][row]]
    for column in columns:
        column["violations"] = _labeled_violations(column["violations"])
        column["reason_labels"] = [_ISSUE_LABELS.get(reason, reason) for reason in column["review_reasons"]]
        column["glossary_hits"] = find_glossary_hits(column["original"], ctx["glossary_terms"])
    neighbors = []
    for neighbor_row in range(max(0, row - 2), min(ctx["total_rows"], row + 3)):
        if neighbor_row == row:
            continue
        neighbors.append({
            "row": neighbor_row,
            "position": "before" if neighbor_row < row else "after",
            "original": ctx["source_texts"][neighbor_row],
            "translated": ctx["translated_texts"][neighbor_row],
        })
    return {
        "row": row,
        "total_rows": ctx["total_rows"],
        "file_type": "json",
        "columns": columns,
        "header": ctx["header"],
        "neighbors": neighbors,
    }


def matching_review_rows(
    ctx: dict, filter_name: str, query: str = "", scope: str = "both",
) -> list[int]:
    """Search the whole current snapshot before pagination, keeping source text intact."""
    normalized_filter = filter_name if filter_name in ctx["rows_by_filter"] else "all"
    if scope not in {"both", "source", "target", "reason"}:
        raise HTTPException(status_code=400, detail="Search scope must be both, source, target, or reason")
    rows = ctx["rows_by_filter"][normalized_filter]
    needle = _search_text(query)
    if not needle:
        return rows
    cache = ctx.setdefault("search_results", {})
    cache_key = (normalized_filter, scope, needle)
    with _REVIEW_CACHE_LOCK:
        if cache_key in cache:
            return cache[cache_key]
    if scope == "reason":
        reasons = ctx["search_reasons"]
        matched = [row for row in rows if needle in reasons[row]]
    else:
        sources = ctx["search_sources"]
        targets = ctx["search_targets"]
        matched = [
            row for row in rows
            if (scope != "target" and needle in sources[row])
            or (scope != "source" and needle in targets[row])
        ]
    with _REVIEW_CACHE_LOCK:
        # Bound interactive query caches so long editing sessions cannot grow them forever.
        if len(cache) >= 32:
            cache.pop(next(iter(cache)))
        cache[cache_key] = matched
    return matched
