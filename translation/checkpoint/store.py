from __future__ import annotations

import hashlib
import json
import os
import tempfile
from contextlib import contextmanager
from functools import wraps
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from common.paths import runtime_base_dir
from translation.checkpoint.context import same_translation_settings
from translation.checkpoint.live import COMMIT_LOCK, active_rows


CHECKPOINT_DIR = str(runtime_base_dir() / ".checkpoints")
VERSION = 2
FINAL_STATUSES = {"translated", "preserved", "translated_needs_review", "review_required"}
COMPLETED_STATUSES = {"translated", "preserved", "translated_needs_review", "review_required"}
LEGACY_STATUS_MAP = {
    "done": "translated",
    "skipped": "preserved",
    "failed_refusal": "review_required",
    "failed_untranslated": "review_required",
}
_JOURNAL_LOCK = COMMIT_LOCK
_CONTEXT_CACHE: dict[str, dict[str, Any]] = {}


def _serialized(operation):
    """Keep journal replay, compaction and edit publication in one write order."""
    @wraps(operation)
    def locked(*args, **kwargs):
        with _JOURNAL_LOCK:
            return operation(*args, **kwargs)
    return locked


def _ensure_dir() -> None:
    os.makedirs(CHECKPOINT_DIR, exist_ok=True)


def _now_iso() -> str:
    return datetime.now().isoformat()


def _source_hash(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _normalized_source(text: str) -> str:
    return " ".join((text or "").split())


def normalize_status(
    status: str,
    issues: list[dict[str, Any]] | None = None,
    *,
    translated: str = "",
    original: str = "",
) -> str:
    normalized = LEGACY_STATUS_MAP.get(status, status)
    if normalized not in FINAL_STATUSES:
        normalized = "review_required" if status else "translated"
    if normalized == "translated" and (original or translated):
        from translation.quality.status import status_for_output

        return status_for_output(original, translated, issues)
    if normalized == "translated" and issues:
        return "translated_needs_review"
    return normalized


def is_completed_status(status: str) -> bool:
    return status in FINAL_STATUSES or status in LEGACY_STATUS_MAP


def is_completed_entry(entry: dict[str, Any] | None) -> bool:
    return bool(entry and is_completed_status(str(entry.get("status", ""))))


def manual_review_matches(entry: dict[str, Any] | None, source: str) -> bool:
    """Only carry forward edits that still describe this exact source and output."""
    if not isinstance(entry, dict) or not isinstance(source, str):
        return False
    evidence = entry.get("manual_review")
    return bool(
        isinstance(evidence, dict)
        and evidence.get("action") in ("accept", "preserve", "draft")
        and entry.get("original") == evidence.get("source") == source
        and isinstance(entry.get("translated"), str)
        and entry["translated"] == evidence.get("translation")
    )


def is_resumable_entry(
    entry: dict[str, Any] | None,
    *,
    source: str,
    translation_direction: str,
    prompt_version: str,
    glossary_version: str,
    model_configuration: dict[str, Any],
) -> bool:
    """Return whether a completed entry is valid for the exact current run context."""
    if not is_completed_entry(entry) or entry.get("pending_retranslation"):
        return False
    assert entry is not None
    if str(entry.get("source_hash", "")) != _source_hash(source):
        return False
    if str(entry.get("translation_direction", "")) != translation_direction:
        return False
    if str(entry.get("prompt_version", "")) != prompt_version:
        return False
    if str(entry.get("glossary_version", "")) != glossary_version:
        return False
    previous = entry.get("model_configuration", {})
    return same_translation_settings(previous, model_configuration)


def _canonical_json(value: Any) -> str:
    return json.dumps(value or {}, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _stored_entries(
    pairs: Iterable[tuple[str, dict[str, Any]]], default_config: dict[str, Any] | None,
) -> Iterator[tuple[str, dict[str, Any]]]:
    """Version 2 readers inherit missing per-row configurations from the root.

    Overrides travel with their own entry, including data from a previous
    provider or run. JSON identity distinguishes 0, false, and 0.0.
    """
    if not default_config:
        yield from pairs
        return
    canonical = _canonical_json(default_config)
    for key, entry in pairs:
        config = entry.get("model_configuration") if isinstance(entry, dict) else None
        if config is default_config or (config == default_config and _canonical_json(config) == canonical):
            entry = entry.copy()
            del entry["model_configuration"]
        yield key, entry


def _safe_name(file_path: str) -> str:
    name = Path(file_path).stem or "translation"
    return "".join(c if c.isalnum() else "_" for c in name)


def _stable_hash(file_path: str) -> str:
    abs_path = os.path.abspath(file_path)
    return hashlib.sha256(abs_path.encode("utf-8")).hexdigest()[:12]


def get_checkpoint_path(file_path: str) -> str:
    _ensure_dir()
    return os.path.join(CHECKPOINT_DIR, f"{_safe_name(file_path)}_{_stable_hash(file_path)}.json")


def get_glossary_path(file_path: str) -> str:
    cp = get_checkpoint_path(file_path)
    return cp[:-5] + ".glossary.json"


def get_checkpoint_journal_path(file_path: str) -> str:
    return get_checkpoint_path(file_path) + ".journal.jsonl"


def _empty_checkpoint(file_path: str) -> dict[str, Any]:
    now = _now_iso()
    ext = Path(file_path).suffix.lower().lstrip(".") or "json"
    return {
        "version": VERSION,
        "file_path": os.path.abspath(file_path),
        "file_name": os.path.basename(file_path),
        "file_type": ext,
        "task_id": "",
        "model": "",
        "model_configuration": {},
        "translation_direction": "ja-Hans",
        "prompt_version": "default",
        "glossary_version": "0",
        "prompt_style": "",
        "translate_columns": [],
        "created_at": now,
        "updated_at": now,
        "entries": {},
        "stats": {"total": 0, "completed": 0, "failed": 0},
    }


@_serialized
def load_checkpoint(file_path: str, *, share_model_configuration: bool = False) -> dict[str, Any]:
    """Restore model identities. Only read-only consumers may share the root configuration."""
    cp_path = get_checkpoint_path(file_path)
    data: dict[str, Any]
    stamp = _checkpoint_stamp(cp_path)
    if stamp:
        with open(cp_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if data.get("version") != VERSION:
            data = _empty_checkpoint(file_path)
        elif _CONTEXT_CACHE.get(cp_path, {}).get("_stamp") != stamp:
            _remember_context(cp_path, data, stamp)
    else:
        data = _empty_checkpoint(file_path)
    _replay_journal(cp_path, data)
    _normalize_loaded_entries(data, share_model_configuration=share_model_configuration)
    _update_checkpoint_stats(data)
    return data


def _replay_journal(cp_path: str, data: dict[str, Any]) -> None:
    journal_path = cp_path + ".journal.jsonl"
    if not os.path.exists(journal_path):
        return
    entries = data.setdefault("entries", {})
    with _JOURNAL_LOCK:
        try:
            with open(journal_path, "rb") as stream:
                for line in stream:
                    if not line.strip():
                        continue
                    try:
                        event = json.loads(line)
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        continue
                    if not isinstance(event, dict):
                        continue
                    key = str(event.get("key", ""))
                    entry = event.get("entry")
                    if key and isinstance(entry, dict):
                        entries[key] = entry
                        if str(entry.get("updated_at", "")) > str(data.get("updated_at", "")):
                            data["updated_at"] = entry["updated_at"]
        except OSError:
            return


_DEPENDENCY_ISSUES = frozenset({"composed_dependency_review_required", "composed_dependency_needs_review"})


def is_derived_composition_review(entry: dict[str, Any]) -> bool:
    """A generated parent with only linked issues is fixed by reviewing its children."""
    if entry.get("entry_classification") != "composed_multiline":
        return False
    issues = entry.get("issues")
    return bool(issues) and all(
        isinstance(issue, dict) and issue.get("type") in _DEPENDENCY_ISSUES for issue in issues
    )


_USAGE_FIELDS = ("prompt_tokens", "completion_tokens", "total_tokens", "request_calls", "calls")


def _update_usage_totals(data: dict[str, Any]) -> None:
    """Fold the current snapshot into a fixed baseline, once per run.

    v0.6 checkpoints only know their latest run. Preserve those known counts
    and never multiply them when writing repeated progress snapshots.
    """
    def reported(field, key):
        snapshot = data.get(field)
        value = snapshot.get(key) if isinstance(snapshot, dict) else None
        return value if isinstance(value, int) and value > 0 else 0

    data["usage_totals"] = {
        key: reported("usage_before_run", key) + reported("token_usage", key)
        for key in _USAGE_FIELDS
    }


def _update_checkpoint_stats(data: dict[str, Any]) -> None:
    _update_usage_totals(data)
    entries = data.setdefault("entries", {})
    stats = data.setdefault("stats", {})
    completed = failed = advisory = 0
    for entry in entries.values():
        if not isinstance(entry, dict):
            continue
        if entry.get("pending_retranslation"):
            continue
        status = normalize_status(str(entry.get("status", "")))
        completed += status in FINAL_STATUSES
        if is_derived_composition_review(entry):
            continue
        failed += status == "review_required"
        advisory += status == "translated_needs_review"
    stats.update(
        pending=max(0, int(stats.get("total") or 0) - completed),
        completed=completed, failed=failed, translated_needs_review=advisory,
        review_queue_size=failed + advisory,
    )


def _checkpoint_stamp(path: str) -> tuple[int, int, int] | None:
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return stat.st_ino, stat.st_mtime_ns, stat.st_size


def _remember_context(cp_path: str, data: dict[str, Any], stamp: tuple | None) -> dict[str, Any]:
    context = {
        "model": data.get("model", ""),
        "model_configuration": deepcopy(data.get("model_configuration", {"model": data.get("model", "")})),
        "translation_direction": data.get("translation_direction", "ja-Hans"),
        "prompt_version": data.get("prompt_version", "default"),
        "glossary_version": data.get("glossary_version", "0"),
        "_stamp": stamp,
    }
    _CONTEXT_CACHE[cp_path] = context
    return context


def _checkpoint_context(file_path: str) -> dict[str, Any]:
    cp_path = get_checkpoint_path(file_path)
    with _JOURNAL_LOCK:
        stamp = _checkpoint_stamp(cp_path)
    cached = _CONTEXT_CACHE.get(cp_path)
    if cached is not None and cached["_stamp"] == stamp:
        return cached
    if stamp:
        try:
            with open(cp_path, "r", encoding="utf-8") as stream:
                data = json.load(stream)
        except (OSError, json.JSONDecodeError):
            data = _empty_checkpoint(file_path)
    else:
        data = _empty_checkpoint(file_path)
    return _remember_context(cp_path, data, stamp)


def _normalize_loaded_entries(data: dict[str, Any], *, share_model_configuration: bool = False) -> None:
    default_config = data.get("model_configuration", {"model": data.get("model", "")})
    for entry in data.get("entries", {}).values():
        if not isinstance(entry, dict):
            continue
        issues = entry.get("issues", [])
        if entry.get("status") in ("failed_refusal", "failed_untranslated"):
            issues = _progress_issues(entry["status"], issues)
            entry["issues"] = issues
        if "validation_issues" not in entry:
            entry["validation_issues"] = issues if isinstance(issues, list) else []
        original = str(entry.get("original", ""))
        translated = str(entry.get("translated", ""))
        entry["status"] = normalize_status(
            str(entry.get("status", "")),
            entry.get("issues", []) if isinstance(entry.get("issues"), list) else [],
            translated=translated,
            original=original,
        )
        entry.setdefault("source_key", entry.get("json_key", original))
        # Most checkpoints already carry these fields. Avoid hashing every
        # line and allocating review explanations merely to discard them.
        if "source_hash" not in entry:
            entry["source_hash"] = _source_hash(original)
        if "normalized_source" not in entry:
            entry["normalized_source"] = _normalized_source(original)
        entry.setdefault("output_translation", translated)
        entry.setdefault("entry_classification", "")
        entry.setdefault("batch_id", "")
        entry.setdefault("model_identifier", data.get("model", ""))
        if "model_configuration" not in entry:
            entry["model_configuration"] = default_config if share_model_configuration else deepcopy(default_config)
        entry.setdefault("translation_direction", data.get("translation_direction", "ja-Hans"))
        entry.setdefault("prompt_version", data.get("prompt_version", "default"))
        entry.setdefault("glossary_version", data.get("glossary_version", "0"))
        entry.setdefault("retry_count", 0)
        if "review_reasons" not in entry:
            entry["review_reasons"] = _review_reasons(entry["status"], entry.get("issues", []))
        entry.setdefault("updated_at", data.get("updated_at", ""))


@contextmanager
def _stage_checkpoint(cp_path: str, data: dict[str, Any]) -> Iterator[str]:
    entries = _stored_entries(data["entries"].items(), data.get("model_configuration"))
    fd, temp_path = tempfile.mkstemp(
        prefix=".checkpoint_",
        suffix=".tmp",
        dir=os.path.dirname(os.path.abspath(cp_path)) or ".",
        text=True,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            json.dump({**data, "entries": dict(entries)}, stream, ensure_ascii=False, separators=(",", ":"))
            # The journal is removed after the replacement. Flush its durable
            # successor first, including on a full disk or interrupted write.
            stream.flush()
            os.fsync(stream.fileno())
        yield temp_path
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)


@_serialized
def save_checkpoint(file_path: str, data: dict[str, Any]) -> None:
    live = active_rows(file_path)
    if live is not None:
        for row, entry in live.edits.items():
            data["entries"][f"{row}_0"] = entry
    data["version"] = VERSION
    data["file_path"] = os.path.abspath(file_path)
    data["file_name"] = os.path.basename(file_path)
    data["updated_at"] = _now_iso()
    _update_checkpoint_stats(data)
    cp_path = get_checkpoint_path(file_path)
    journal_path = cp_path + ".journal.jsonl"
    with _stage_checkpoint(cp_path, data) as temp_path:
        os.replace(temp_path, cp_path)
        _remember_context(cp_path, data, _checkpoint_stamp(cp_path))
        if os.path.exists(journal_path):
            os.remove(journal_path)


def initialize_import(
    file_path: str, records: list[dict[str, Any]], *, write_output: Callable[[], None],
    model: str = "imported", previous_rows: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    """Create one complete imported checkpoint without replacing existing work.

    The callback must publish the translated file atomically, without calling
    checkpoint APIs. A failed callback leaves the project eligible for retry.
    """
    cp_path = get_checkpoint_path(file_path)
    journal_path = cp_path + ".journal.jsonl"

    def require_new_project() -> None:
        if os.path.lexists(cp_path) or os.path.lexists(journal_path):
            raise FileExistsError("已有翻译记录，请打开当前项目继续校对")

    require_new_project()
    data = _empty_checkpoint(file_path)
    data.update(model=model, model_configuration={"model": model})
    if previous_rows:
        data["previous_rows"] = previous_rows
    data["stats"]["total"] = len(records)
    for index, record in enumerate(records):
        entry = _progress_entry(data, {"row": index, **record}, data["updated_at"])
        key = f"{entry['row']}_0"
        if entry["col"] != 0 or not 0 <= entry["row"] < len(records) or key in data["entries"]:
            raise ValueError("已有译文的行号或列号无效")
        data["entries"][key] = entry
    _update_checkpoint_stats(data)

    with _stage_checkpoint(cp_path, data) as temp_path, _JOURNAL_LOCK:
        require_new_project()
        # Both operations fail if a competing process created the destination.
        if os.name == "nt":
            os.rename(temp_path, cp_path)
        else:
            os.link(temp_path, cp_path)
        stamp = _checkpoint_stamp(cp_path)
        try:
            if os.path.lexists(journal_path):
                raise FileExistsError("已有翻译进度，请打开当前项目继续校对")
            write_output()
        except BaseException:
            if stamp is not None and _checkpoint_stamp(cp_path) == stamp:
                os.remove(cp_path)
            _CONTEXT_CACHE.pop(cp_path, None)
            raise
        _remember_context(cp_path, data, stamp)
    return data


@_serialized
def init_checkpoint(
    file_path: str,
    total: int = 0,
    task_id: str = "",
    model: str = "",
    prompt_style: str = "",
    translate_columns: list[int] | None = None,
    file_type: str | None = None,
    model_configuration: dict[str, Any] | None = None,
    translation_direction: str = "ja-Hans",
    prompt_version: str = "default",
    glossary_version: str = "0",
    *,
    share_model_configuration: bool = False,
    prepare_run: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    data = load_checkpoint(file_path, share_model_configuration=share_model_configuration)
    data["task_id"] = task_id or data.get("task_id", "")
    data["model"] = model or data.get("model", "")
    previous = data.get("model_configuration")
    current = model_configuration or previous or {"model": data["model"]}
    if share_model_configuration and previous is not current and same_translation_settings(previous, current):
        # The workflow can compare the exact same configuration by identity
        # on every resumed row, after checking the persisted value once.
        for entry in data.get("entries", {}).values():
            if isinstance(entry, dict) and entry.get("model_configuration") is previous:
                entry["model_configuration"] = current
    data["model_configuration"] = current
    data["translation_direction"] = translation_direction
    data["prompt_version"] = prompt_version
    data["glossary_version"] = glossary_version
    data["prompt_style"] = prompt_style or data.get("prompt_style", "")
    data["translate_columns"] = translate_columns if translate_columns is not None else data.get("translate_columns", [])
    if file_type:
        data["file_type"] = file_type
    if total:
        data.setdefault("stats", {})["total"] = total
    if prepare_run:
        data["usage_before_run"] = dict(data["usage_totals"])
        data["token_usage"] = {}
        data.pop("interruption", None)
        prepare_run(data)
    save_checkpoint(file_path, data)
    return data


@_serialized
def set_glossary_version(
    file_path: str, glossary_version: str, *,
    update_entries: bool = False, token_usage: dict[str, Any] | None = None,
) -> None:
    data = load_checkpoint(file_path, share_model_configuration=True)
    data["glossary_version"] = glossary_version
    if token_usage is not None:
        data["token_usage"] = token_usage
    if update_entries:
        for entry in data.get("entries", {}).values():
            if isinstance(entry, dict) and not entry.get("glossary_pending_sources"):
                entry["glossary_version"] = glossary_version
    save_checkpoint(file_path, data)


@_serialized
def set_token_usage(file_path: str, token_usage: dict[str, Any]) -> None:
    data = load_checkpoint(file_path, share_model_configuration=True)
    data["token_usage"] = token_usage or {}
    save_checkpoint(file_path, data)


def _progress_issues(status: str, issues: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Keep the reason when importing pre-v2 failure statuses."""
    issues = issues or []
    if status not in ("failed_refusal", "failed_untranslated"):
        return issues
    code = "model_refusal" if status == "failed_refusal" else "untranslated_japanese"
    if any(isinstance(issue, dict) and issue.get("type") == code for issue in issues):
        return issues
    return [*issues, {"type": code, "message": code}]


def _progress_entry(data: dict[str, Any], record: dict[str, Any], now: str) -> dict[str, Any]:
    row, col = int(record.get("row", 0)), int(record.get("col", 0))
    original, translated = str(record.get("original", "")), str(record.get("translated", ""))
    status = str(record.get("status", "translated"))
    issue_list = _progress_issues(status, record.get("issues"))
    normalized_status = normalize_status(status, issue_list, translated=translated, original=original)
    entry = {
        "row": row,
        "col": col,
        "original": original,
        "translated": translated,
        "source_key": record.get("json_key", original),
        "source_hash": _source_hash(original),
        "normalized_source": _normalized_source(original),
        "output_translation": translated,
        "entry_classification": record.get("entry_classification", record.get("classification", "")),
        "status": normalized_status,
        "batch_id": record.get("batch_id", ""),
        "model_identifier": record.get("model_identifier", data.get("model", "")),
        "model_configuration": record.get("model_configuration", data.get("model_configuration", {"model": data.get("model", "")})),
        "translation_direction": record.get("translation_direction", data.get("translation_direction", "ja-Hans")),
        "prompt_version": record.get("prompt_version", data.get("prompt_version", "default")),
        "glossary_version": record.get("glossary_version", data.get("glossary_version", "0")),
        "retry_count": int(record.get("retry_count", 0) or 0),
        "issues": issue_list,
        "validation_issues": issue_list,
        "review_reasons": record.get("review_reasons", _review_reasons(normalized_status, issue_list)),
        "updated_at": now,
    }
    if record.get("error"):
        entry["error"] = record["error"]
    entry.update({
        key: value for key, value in record.items()
        if key not in {"row", "col", "original", "translated", "status", "issues", "error"} and value is not None
    })
    return entry


@_serialized
def save_progress(
    file_path: str,
    row: int,
    col: int,
    original: str,
    translated: str,
    status: str = "translated",
    issues: list[dict[str, Any]] | None = None,
    error: str | None = None,
    **metadata: Any,
) -> None:
    record = {
        "row": row, "col": col, "original": original, "translated": translated,
        "status": status, "issues": issues, "error": error, **metadata,
    }
    if active_rows(file_path) is not None:
        commit_progress_batch(file_path, [record])
        return
    data = load_checkpoint(file_path, share_model_configuration=True)
    data.setdefault("entries", {})[f"{row}_{col}"] = _progress_entry(data, record, _now_iso())
    save_checkpoint(file_path, data)


def save_progress_many(file_path: str, records: list[dict[str, Any]]) -> None:
    commit_progress_batch(file_path, records)


@_serialized
def commit_progress_batch(
    file_path: str,
    records: list[dict[str, Any]],
    *,
    write_output: Callable[[], None] | None = None,
) -> dict[str, dict[str, Any]]:
    """Journal one batch and return its exact entries for immutable review snapshots.

    When supplied, write_output must atomically replace the output without
    calling back into checkpoint code. Readers wait until both writes finish.
    """
    if not records:
        return {}
    data = deepcopy(_checkpoint_context(file_path))
    journal_entries: list[tuple[str, dict[str, Any]]] = []
    now = _now_iso()
    live = active_rows(file_path)
    for record in records:
        if live is not None and not manual_review_matches(record, record.get("original")):
            record = live.protect(record)
            if record is None:
                continue
        entry = _progress_entry(data, record, now)
        journal_entries.append((f"{entry['row']}_{entry['col']}", entry))
    _append_progress_journal(file_path, journal_entries, context=data, write_output=write_output)
    if live is not None:
        # Never lock in a user edit whose own output write failed.
        for _key, entry in journal_entries:
            if manual_review_matches(entry, entry["original"]):
                live.accept_edit(entry)
    return dict(journal_entries)


def _append_progress_journal(
    file_path: str,
    entries: list[tuple[str, dict[str, Any]]],
    *,
    context: dict[str, Any],
    write_output: Callable[[], None] | None = None,
) -> None:
    if not entries:
        return
    cp_path = get_checkpoint_path(file_path)
    journal_path = cp_path + ".journal.jsonl"
    with _JOURNAL_LOCK:
        default = None
        if context["_stamp"] and context["_stamp"] == _checkpoint_stamp(cp_path):
            default = context["model_configuration"]
        with open(journal_path, "a+b") as stream:
            start = stream.tell()
            try:
                # Isolate new records from a truncated line left after interruption.
                if start:
                    stream.seek(-1, os.SEEK_END)
                    if stream.read(1) != b"\n":
                        stream.write(b"\n")
                for key, entry in _stored_entries(entries, default):
                    event = json.dumps(
                        {"key": key, "entry": entry},
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    stream.write((event + "\n").encode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
                if write_output is not None:
                    write_output()
            except BaseException:
                # Do not publish a partial batch if serialization, storage
                # or the atomic output replacement failed.
                stream.truncate(start)
                stream.flush()
                os.fsync(stream.fileno())
                raise


def _review_reasons(status: str, issues: list[dict[str, Any]] | None) -> list[str]:
    reasons = [str(issue.get("type", "translation_issue")) for issue in issues or [] if isinstance(issue, dict)]
    if status == "review_required" and not reasons:
        reasons.append("review_required")
    if status == "translated_needs_review" and not reasons:
        reasons.append("validation_issue")
    return reasons


def load_progress(
    file_path: str, *, share_model_configuration: bool = False,
) -> dict[tuple[int, int], dict[str, Any]]:
    data = load_checkpoint(file_path, share_model_configuration=share_model_configuration)
    result: dict[tuple[int, int], dict[str, Any]] = {}
    for key, entry in data.get("entries", {}).items():
        try:
            r, c = key.split("_", 1)
            result[(int(r), int(c))] = dict(entry)
        except (ValueError, TypeError):
            continue
    return result


def get_entry(file_path: str, row: int, col: int) -> dict[str, Any] | None:
    return load_checkpoint(file_path, share_model_configuration=True).get("entries", {}).get(f"{row}_{col}")


def is_translated(file_path: str, row: int, col: int) -> bool:
    entry = get_entry(file_path, row, col) or {}
    return not entry.get("pending_retranslation") and is_completed_status(str(entry.get("status", "")))


def get_translated_count(file_path: str) -> int:
    return load_checkpoint(file_path, share_model_configuration=True).get("stats", {}).get("completed", 0)


def get_total_count(file_path: str) -> int:
    return load_checkpoint(file_path, share_model_configuration=True).get("stats", {}).get("total", 0)


def clear_checkpoint(file_path: str, include_glossary: bool = True) -> list[str]:
    deleted: list[str] = []
    checkpoint_path = get_checkpoint_path(file_path)
    for path in [
        checkpoint_path,
        get_checkpoint_journal_path(file_path),
        get_glossary_path(file_path) if include_glossary else "",
    ]:
        if path and os.path.exists(path):
            os.remove(path)
            deleted.append(path)
    _CONTEXT_CACHE.pop(checkpoint_path, None)
    return deleted


def merge_checkpoints(file_path: str, new_data: dict[tuple[int, int], dict[str, Any]]) -> None:
    data = load_checkpoint(file_path)
    for (row, col), entry in new_data.items():
        data.setdefault("entries", {})[f"{row}_{col}"] = {
            "row": row,
            "col": col,
            "original": entry.get("original", ""),
            "translated": entry.get("translated", ""),
            "status": entry.get("status", "done"),
            "issues": entry.get("issues", []),
        }
    save_checkpoint(file_path, data)


def list_translation_sessions(*, include_completed: bool = True) -> list[dict[str, Any]]:
    _ensure_dir()
    sessions: list[dict[str, Any]] = []
    with _JOURNAL_LOCK:
        paths = list(Path(CHECKPOINT_DIR).glob("*.json"))
    for path in paths:
        if path.name.endswith(".glossary.json"):
            continue
        try:
            with path.open("r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue
        if data.get("version") != VERSION:
            continue
        _replay_journal(str(path), data)
        _normalize_loaded_entries(data, share_model_configuration=True)
        _update_checkpoint_stats(data)
        stats = data.get("stats", {})
        total = int(stats.get("total") or 0)
        completed = int(stats.get("completed") or 0)
        is_complete = bool(total and completed >= total)
        if is_complete and not include_completed:
            continue
        file_path = data.get("file_path", "")
        sessions.append(
            {
                "checkpoint_path": str(path),
                "file_path": file_path,
                "file_exists": bool(file_path and os.path.exists(file_path)),
                "file_name": data.get("file_name") or os.path.basename(file_path),
                "file_type": data.get("file_type", ""),
                "task_id": data.get("task_id", ""),
                "model": data.get("model", ""),
                "prompt_style": data.get("prompt_style", ""),
                "translate_columns": data.get("translate_columns", []),
                "completed": completed,
                "total": total,
                "updated_at": data.get("updated_at", ""),
                "status": "completed" if is_complete else "incomplete",
                "review_required": int(stats.get("failed") or 0),
                "translated_needs_review": int(stats.get("translated_needs_review") or 0),
                "review_queue_size": int(stats.get("review_queue_size") or 0),
                "token_usage": data.get("token_usage", {}),
            }
        )
    sessions.sort(key=lambda s: s.get("updated_at", ""), reverse=True)
    return sessions


def list_recovery_sessions() -> list[dict[str, Any]]:
    # Imported projects are review-only, even when a partial old checkpoint
    # makes their progress appear incomplete.
    return [
        session for session in list_translation_sessions(include_completed=False)
        if session["model"] != "imported"
    ]
