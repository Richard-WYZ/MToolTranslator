"""Small, restart-safe views over translation projects and their recycle bin."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import uuid
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping

from fastapi import HTTPException

from app.services.files import (
    SESSION_METADATA_FILENAME, load_session_metadata, session_project_info, translated_path,
)
from app.services.task_coordinator import AI_REVIEW_ACTIVE_STATUSES, TRANSLATION_ACTIVE_STATUSES
from translation import checkpoint
from translation.checkpoint import store
from translation.models.router import connection_changed
from translation.review.ai import ai_review_store_path

Stamp = tuple[int, int, int] | None
_INVALID = (OSError, ValueError, TypeError, UnicodeError, KeyError, AttributeError, OverflowError, RecursionError)


def path_key(path: str | Path) -> str:
    return os.path.normcase(os.path.abspath(path))


def _stamp(path: Path) -> Stamp:
    try:
        stat = path.stat()
        return stat.st_ino, stat.st_mtime_ns, stat.st_size
    except OSError:
        return None


def _is_link(path: Path) -> bool:
    return path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)())


def _source_path(raw: Any) -> bool:
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        return False
    path = Path(raw)
    return (
        path.is_absolute() and path.suffix.lower() == ".json"
        and path.name.casefold() != SESSION_METADATA_FILENAME
        and not path.drive.startswith("\\\\") and ".." not in path.parts
        and all(":" not in part for part in path.parts[1:])
    )


def _read_json(path: Path) -> dict:
    if _is_link(path):
        raise ValueError("Unexpected project link")
    with path.open("r", encoding="utf-8-sig") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    return data


def _marker(file_path: str) -> Path:
    digest = hashlib.sha256(path_key(file_path).encode("utf-8")).hexdigest()
    return Path(checkpoint.CHECKPOINT_DIR) / "trash" / (digest + ".json")


def is_trashed(file_path: str) -> bool:
    marker = _marker(file_path)
    if not marker.exists():
        return False
    if _is_link(marker.parent) or _is_link(marker):
        raise HTTPException(409, "最近删除目录异常，已保留项目文件")
    try:
        item = _read_json(marker)
        if (not item.get("trashed_at") or not _source_path(item.get("file_path"))
                or path_key(item["file_path"]) != path_key(file_path)):
            raise ValueError("Invalid history marker")
    except _INVALID as exc:
        raise HTTPException(409, "移除记录异常，已保留项目文件") from exc
    return True


def _markers() -> dict[str, dict]:
    directory = Path(checkpoint.CHECKPOINT_DIR) / "trash"
    if _is_link(directory):
        raise HTTPException(409, "最近删除目录异常，已保留项目文件")
    found = {}
    for path in directory.glob("*.json"):
        try:
            data = _read_json(path)
            source = data.get("file_path")
            if _source_path(source) and _marker(source) == path and data.get("trashed_at"):
                found[path_key(source)] = data
        except _INVALID:
            continue
    return found


def set_trashed(file_path: str, trashed: bool) -> None:
    """Only a private marker changes. Keep working files and undo logs in place."""
    marker = _marker(file_path)
    if _is_link(marker.parent) or _is_link(marker):
        raise HTTPException(409, "最近删除目录异常，已保留项目文件")
    if not trashed:
        marker.unlink(missing_ok=True)
        return
    if is_trashed(file_path):
        return
    marker.parent.mkdir(exist_ok=True, parents=True)
    _write_marker(marker, {"file_path": file_path, "trashed_at": datetime.now(timezone.utc).isoformat()})


def _write_marker(marker: Path, payload: dict) -> None:
    staged = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", dir=marker.parent, encoding="utf-8", suffix=".tmp", delete=False,
        ) as handle:
            staged = Path(handle.name)
            json.dump(payload, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(staged, marker)
    finally:
        if staged:
            staged.unlink(missing_ok=True)


@lru_cache(maxsize=512)
def _checkpoint_summary(path: Path, stamp: Stamp, journal_stamp: Stamp) -> dict:
    # Cache only public scalar metadata. Use the same journal replay and status
    # rules as translation, without retaining the potentially large entry map.
    data = _read_json(path)
    source = data.get("file_path")
    if not _source_path(source) or path != Path(checkpoint.get_checkpoint_path(source)):
        raise ValueError("Checkpoint does not belong to this project")
    if data.get("version") != checkpoint.VERSION or not isinstance(data.get("entries"), dict):
        return {"file_path": source, "damaged": True}
    store._replay_journal(str(path), data)
    malformed = any(
        not isinstance(entry, dict) or not checkpoint.is_completed_entry(entry)
        for entry in data["entries"].values()
    )
    store._normalize_loaded_entries(data, share_model_configuration=True)
    store._update_checkpoint_stats(data)
    stats = data["stats"]
    completed = int(stats["completed"])
    total = int(stats.get("total") or data.get("total") or 0)
    config = data.get("model_configuration") or {}
    interruption = data.get("interruption") or {}
    # Avoid loading every large checkpoint a second time just to establish
    # that a finished file agrees. Only divergent/partial pairs need a diff.
    signature = ""
    entries = data["entries"]
    if not malformed and len(entries) == total and total:
        ordered = [entries.get(f"{i}_0") for i in range(total)]
        if all(isinstance(e, dict) for e in ordered):
            signature = _content_signature([(e.get("original"), e.get("translated")) for e in ordered])
    return {
        "file_path": source, "file_name": Path(source).name, "file_type": "json",
        "checkpoint_path": str(path), "task_id": str(data.get("task_id") or ""),
        "model": str(data.get("model") or ""), "prompt_style": str(data.get("prompt_style") or ""),
        "translate_columns": data.get("translate_columns", []), "updated_at": str(data.get("updated_at") or ""),
        "total": total, "completed": completed, "review_required": int(stats["failed"]),
        "_connection": {key: config[key] for key in ("provider", "base_url", "api_profile_id") if key in config},
        "interruption": str(interruption.get("message") or ""),
        "pending": max(0, total - completed),
        "_signature": signature,
        "usage_totals": data.get("usage_totals") or data.get("token_usage") or {},
        "translated_needs_review": int(stats["translated_needs_review"]),
        "review_queue_size": int(stats["review_queue_size"]), "token_usage": data.get("token_usage", {}),
        "damaged": malformed or total < 0 or (total > 0 and completed > total),
    }


@lru_cache(maxsize=256)
def _review_resume(source: str, stamp: Stamp) -> dict | None:
    if not stamp:
        return None
    # A malformed store must not be confused with a project that never ran
    # a review. Expose only enough state for the history action.
    store_data = _read_json(Path(ai_review_store_path(source)))
    sessions = store_data.get("sessions") or []
    if not sessions:
        return None
    last = sessions[-1]
    status = str(last.get("status") or "")
    if status in AI_REVIEW_ACTIVE_STATUSES:
        status = "interrupted"
    if status not in {"interrupted", "cancelled", "error"} or last.get("rolled_back_at"):
        return None
    request = last.get("request") or {}
    items = request.get("items")
    if not isinstance(items, list) or not items or not last.get("task_id") or not last.get("models"):
        raise ValueError("Incomplete review request")
    finished = (last.get("work") or {}).get("primary", {})
    return {
        "task_id": str(last["task_id"]), "status": status, "quick_retry": bool(request.get("quick_retry")),
        "current": min(len(items), len(finished)), "total": len(items),
    }


def _matching_text(original: dict, translated: dict) -> bool:
    return (bool(original) and list(original) == list(translated)
            and all(isinstance(value, str) for value in original.values())
            and all(isinstance(value, str) for value in translated.values()))


def _content_signature(pairs: list) -> str:
    return hashlib.sha256(json.dumps(pairs, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


@lru_cache(maxsize=512)
def _matching_files(source: Path, source_stamp: Stamp, output: Path, output_stamp: Stamp) -> str:
    try:
        original, translated = _read_json(source), _read_json(output)
        return _content_signature(list(translated.items())) if _matching_text(original, translated) else ""
    except _INVALID:
        return ""


def backup_bytes(file_path: str, upload_dir: str | Path | None) -> bytes:
    """Return the exact bytes that passed the check, even if a file is replaced later."""
    if not upload_dir:
        raise HTTPException(400, "仅支持取回内部项目的译文")
    require_internal_files(file_path, upload_dir)
    source, output = Path(file_path), Path(translated_path(file_path))
    if not source.is_file() or not output.is_file():
        raise HTTPException(404, "工作副本或译文文件已丢失")
    try:
        if source.stat().st_nlink != 1 or output.stat().st_nlink != 1:
            raise ValueError("Unexpected hard link")
        data = output.read_bytes()
        translated = json.loads(data.decode("utf-8-sig"))
        if not isinstance(translated, dict) or not _matching_text(_read_json(source), translated):
            raise ValueError("Translation structure differs")
    except _INVALID as exc:
        raise HTTPException(409, "译文结构或文件路径异常，已保留现有文件") from exc
    return data


def rebuild_output(file_path: str, upload_dir: str | Path | None) -> None:
    """Recreate a missing output from complete, source-aligned durable records."""
    from app.services.existing_translations import _publish_copy
    from app.services.review import invalidate_review_cache

    if not upload_dir:
        raise HTTPException(400, "仅支持恢复内部项目的译文")
    require_internal_files(file_path, upload_dir)
    source, target = Path(file_path), Path(translated_path(file_path))
    if target.exists():
        raise HTTPException(409, "译文文件已存在，已保留现有版本")
    cp = Path(checkpoint.get_checkpoint_path(file_path))
    if not source.is_file() or not cp.is_file():
        raise HTTPException(409, "需要完整的工作副本和断点才能恢复译文")
    try:
        original = _read_json(source)
        data = _read_json(cp)
        if (data.get("version") != checkpoint.VERSION or data.get("file_path") != file_path
                or not original or int(data["stats"]["total"]) != len(original)):
            raise ValueError("Invalid checkpoint header")
        store._replay_journal(str(cp), data)
        entries = data["entries"]
        if len(entries) != len(original):
            raise ValueError("Incomplete checkpoint")
        values = []
        for index, (key, value) in enumerate(original.items()):
            entry = entries[f"{index}_0"]
            if (not isinstance(value, str) or not checkpoint.is_completed_entry(entry)
                    or entry.get("original") != key or not isinstance(entry.get("translated"), str)
                    or entry.get("row", index) != index or entry.get("col", 0) != 0
                    or (entry.get("manual_review") and not checkpoint.manual_review_matches(entry, key))):
                raise ValueError("Source or translation mismatch")
            values.append((key, entry["translated"]))
    except _INVALID as exc:
        raise HTTPException(409, "断点不完整或与工作副本不一致，已保留现有文件") from exc
    try:
        _publish_copy(target, values)
    except FileExistsError as exc:
        raise HTTPException(409, "译文已经恢复，请刷新项目") from exc
    invalidate_review_cache(file_path)


def _working_copies(upload_dir: str | Path | None) -> dict[str, dict]:
    if not upload_dir:
        return {}
    copies = {}
    root = Path(upload_dir).resolve()
    for meta in root.glob("*/" + SESSION_METADATA_FILENAME):
        try:
            if _is_link(meta.parent) or meta.parent.resolve().parent != root:
                continue
            data = _read_json(meta)
            source = data.get("working_path")
            if (_source_path(source) and Path(source).parent == meta.parent
                    and data.get("session_id") == meta.parent.name):
                copies[path_key(source)] = {"file_path": source, "updated_at": data.get("created_at", "")}
        except _INVALID:
            continue
    for source in root.glob("*/ManualTransFile.json"):
        try:
            if (path_key(source) not in copies and source.resolve() == source
                    and not (source.parent / SESSION_METADATA_FILENAME).exists()
                    and source.is_file() and Path(translated_path(str(source))).is_file()):
                copies[path_key(source)] = {"file_path": str(source)}
        except _INVALID:
            continue
    return copies


def _classify(item: dict, task: Any, review_active: bool, batch_active: bool) -> None:
    source = item["file_path"]
    path, output = Path(source), Path(translated_path(source))
    has_checkpoint = bool(item.get("checkpoint_path"))
    expected = item.pop("_signature", "")
    source_stamp, output_stamp = _stamp(path), _stamp(output)
    item.update(
        file_name=path.name, file_exists=bool(source_stamp and path.is_file()),
        output_exists=bool(output_stamp and output.is_file()), review_resume=None,
        history_note="", recoverable=False, import_only=False, status="incomplete",
    )
    active = task and task.status in TRANSLATION_ACTIVE_STATUSES
    if active or review_active or batch_active:
        item.update(history_state="active", status=task.status if active else "reviewing" if review_active else "running")
        return
    if not item["file_exists"]:
        item.update(history_state="missing", history_note="工作副本缺失，保留了项目记录")
        return
    actual = _matching_files(path, source_stamp, output, output_stamp) if item["output_exists"] else ""
    if item["output_exists"] and not actual:
        item.update(history_state="damaged", history_note="译文文件受损或条目顺序已变化")
        return
    if item.get("damaged"):
        item.update(history_state="damaged", history_note="断点异常，已保留现有文件")
        item["can_view_output"] = item["output_exists"] and not item["trashed_at"]
        return
    if has_checkpoint and item["output_exists"] and not item["trashed_at"] and actual != expected:
        from app.services.versions import conflict_count
        conflicts = conflict_count(source)
        if conflicts:
            item.update(history_state="conflict", conflicts=conflicts,
                        history_note=f"{conflicts} 条译文与断点有差异，请比较版本")
            return
    if item["output_exists"]:
        try:
            item["review_resume"] = _review_resume(source, _stamp(Path(ai_review_store_path(source))))
        except _INVALID:
            item.update(history_state="damaged", history_note="复核记录异常，已保留译文",
                        damaged=True, can_view_output=not item["trashed_at"])
            return
    if item["review_resume"]:
        item.update(history_state="interrupted", history_note="可继续上次的重试或 AI 检查")
        return
    if not has_checkpoint and task is None:
        item["import_only"] = not item["output_exists"]
        item.update(
            history_state="incomplete" if item["import_only"] else "review",
            history_note="已导入，尚未翻译" if item["import_only"] else "已有译文，可继续检查",
        )
        return
    if not item["output_exists"] and item.get("total", 0) > 0 and item["completed"] == item["total"]:
        item.update(history_state="interrupted", history_note="可从完整断点恢复译文",
                    can_rebuild=has_checkpoint and not item["trashed_at"],
                    recoverable=has_checkpoint and item.get("model") != "imported")
        return
    if item.get("model") == "imported" and not item["output_exists"]:
        item.update(history_state="damaged", history_note="缺少已导入的译文副本，保留了原始导入文件")
        return
    if item.get("interruption"):
        item.update(history_state="interrupted", status="interrupted", history_note=item["interruption"])
    elif task and task.status in {"error", "stopped", "cancelled", "interrupted"}:
        item.update(history_state="interrupted", status=task.status, history_note="上次翻译已停止")
    elif not item.get("total") or item.get("completed", 0) < item["total"]:
        item.update(history_state="incomplete", history_note="仍有条目未翻译")
    else:
        item.update(status="completed", history_state="review" if item.get("review_queue_size") else "completed")
        return
    item["recoverable"] = has_checkpoint and item.get("model") not in {"imported", "incremental"}
    if item.get("model") == "incremental":
        item.update(import_only=True, history_note="已继承旧译，可继续翻译剩余条目")


def active_batch_paths(batches: Mapping[str, Any]) -> set[str]:
    return {
        path_key(path)
        for batch in list(batches.values()) if batch.status in TRANSLATION_ACTIVE_STATUSES
        for path in getattr(batch, "file_paths", []) if path
    }


def list_projects(
    upload_dir: str | Path | None, tasks: Mapping[str, Any], ai_tasks: Mapping[str, Any],
    batches: Mapping[str, Any],
) -> dict[str, list[dict]]:
    markers = _markers()
    records = {**markers, **_working_copies(upload_dir)}
    known = {Path(checkpoint.get_checkpoint_path(row["file_path"])): key for key, row in records.items()}
    for path in Path(checkpoint.CHECKPOINT_DIR).glob("*.json"):
        if path.name.endswith((".glossary.json", ".ai-review.json")):
            continue
        journal = Path(str(path) + ".journal.jsonl")
        try:
            if _is_link(journal):
                raise ValueError("Unexpected journal link")
            summary = _checkpoint_summary(path, _stamp(path), _stamp(journal))
            key = path_key(summary["file_path"])
            prior = records.get(key, {})
            if prior.get("checkpoint_path") and str(prior.get("updated_at")) >= str(summary.get("updated_at")):
                continue
            records[key] = dict(summary)
        except _INVALID:
            if path in known:
                records[known[path]]["damaged"] = True
    latest = {}
    for task in list(tasks.values()):
        source = getattr(task, "file_path", "")
        if not _source_path(source):
            continue
        key = path_key(source)
        if key in latest and latest[key].status in TRANSLATION_ACTIVE_STATUSES:
            continue
        latest[key] = task
        records.setdefault(key, {"file_path": source})
    reviews = {
        path_key(task.file_path) for task in list(ai_tasks.values())
        if task.status in AI_REVIEW_ACTIVE_STATUSES and getattr(task, "file_path", "")
    }
    active_batches = active_batch_paths(batches)
    result = {"sessions": [], "trashed": []}
    for key, item in records.items():
        config = item.pop("_connection", {})
        item["connection_changed"] = bool(config) and connection_changed(str(item.get("model") or ""), config)
        task = latest.get(key)
        if task and (task.status in TRANSLATION_ACTIVE_STATUSES or not item.get("checkpoint_path")):
            progress = getattr(task, "progress", None) or {}
            item.update(
                task_id=getattr(task, "task_id", ""), model=getattr(task, "model", ""),
                completed=int(progress.get("current") or 0), total=int(progress.get("total") or 0),
                updated_at=getattr(task, "finished_at", None) or getattr(task, "started_at", None),
            )
        for count in ("completed", "total", "review_queue_size", "review_required", "translated_needs_review"):
            item.setdefault(count, 0)
        item["trashed_at"] = markers.get(key, {}).get("trashed_at", "")
        item["removal_interrupted"] = bool(markers.get(key, {}).get("removal_id"))
        item.update(can_purge=False, can_view_output=False, can_rebuild=False, can_relink=False)
        try:
            item.update(session_project_info(item["file_path"]))
            _classify(item, task, key in reviews, key in active_batches)
        except (HTTPException, *_INVALID):
            item.update(history_state="damaged", status="incomplete", history_note="项目读取异常，请检查文件")
        if upload_dir and Path(item["file_path"]).parent.parent == Path(upload_dir).resolve():
            item["size_bytes"] = sum(
                stamp[2] for path in _project_artifacts(item["file_path"])
                if not _is_link(path) and (stamp := _stamp(path)) is not None
            )
            if not item["trashed_at"] and item["history_state"] not in {"active", "missing", "damaged", "conflict"}:
                try:
                    copies = temporary_copies(item["file_path"], upload_dir)
                    item["temporary_bytes"] = sum(copy.stat().st_size for copy in copies)
                except (HTTPException, OSError):
                    item["temporary_bytes"] = 0
        if (item["history_state"] != "active" and
                (item["trashed_at"] or item.get("damaged") or item["can_rebuild"] or item["history_state"] == "missing")):
            try:
                if item["removal_interrupted"]:
                    _validate_removal_root(Path(item["file_path"]), upload_dir)
                else:
                    require_internal_files(item["file_path"], upload_dir)
                item["can_purge"] = bool(upload_dir)
                if not upload_dir:
                    item.update(can_view_output=False, can_rebuild=False)
                elif item["history_state"] == "missing" and not item["trashed_at"]:
                    metadata = load_session_metadata(item["file_path"])
                    item["can_relink"] = bool(re.fullmatch(
                        r"[0-9a-fA-F]{64}", str(metadata.get("original_import_sha256", "")),
                    ))
            except (HTTPException, OSError, ValueError):
                item.update(can_view_output=False, can_rebuild=False, can_purge=False)
        result["trashed" if item["trashed_at"] else "sessions"].append(item)
    result["sessions"].sort(key=lambda row: str(row.get("updated_at") or row.get("created_at") or ""), reverse=True)
    result["trashed"].sort(key=lambda row: str(row["trashed_at"]), reverse=True)
    return result


def require_project(
    file_path: str, upload_dir: str | Path | None, tasks: Mapping[str, Any], *,
    ai_tasks: Mapping[str, Any] | None = None, allow_trashed: bool = False,
) -> str:
    """Resolve client paths to known projects before any destructive operation."""
    if not _source_path(file_path):
        raise HTTPException(400, "请从项目历史中选择有效的工作文件")
    source = Path(file_path)
    if _is_link(source) or source.resolve() != source:
        raise HTTPException(400, "工作文件路径异常，已保留文件")
    marker = _marker(file_path)
    if marker.exists() and not allow_trashed:
        raise HTTPException(409, "项目位于最近删除中，请先恢复")
    for task in (*list(tasks.values()), *list((ai_tasks or {}).values())):
        registered = str(getattr(task, "file_path", ""))
        if registered and path_key(registered) == path_key(file_path):
            return registered

    if upload_dir:
        root = Path(upload_dir).resolve()
        if source.parent.parent == root:
            metadata = load_session_metadata(file_path)
            if not metadata and os.name == "nt":
                # Historical clients sometimes submitted the very same file
                # with a different Windows casing. Keep the recorded spelling
                # used by the checkpoint hash once the identity is verified.
                try:
                    recorded = _read_json(source.parent / SESSION_METADATA_FILENAME)
                    working_path = recorded.get("working_path")
                    if _source_path(working_path) and path_key(working_path) == path_key(source):
                        metadata = recorded
                except _INVALID:
                    pass
            if metadata.get("session_id") == source.parent.name and metadata.get("working_path"):
                return str(metadata["working_path"])
            # Pre-metadata versions wrote only a ManualTransFile pair to a
            # dedicated session directory. Arbitrary JSON files are not uploads.
            if (source.name.lower() == "manualtransfile.json" and source.is_file()
                    and Path(translated_path(file_path)).is_file()
                    and not (source.parent / SESSION_METADATA_FILENAME).exists()):
                return file_path

    cp = Path(checkpoint.get_checkpoint_path(file_path))
    if cp.is_file():
        try:
            data = _checkpoint_summary(cp, _stamp(cp), _stamp(Path(str(cp) + ".journal.jsonl")))
            if path_key(data["file_path"]) == path_key(file_path):
                return data["file_path"]
        except _INVALID:
            pass
    if marker.exists() and allow_trashed and path_key(file_path) in _markers():
        return file_path
    raise HTTPException(404, "未找到对应的历史项目，文件已保留")


def _project_artifacts(file_path: str) -> tuple[Path, ...]:
    from translation.review import review_report_path

    source = Path(file_path)
    return (
        source, Path(translated_path(file_path)), Path(review_report_path(file_path)),
        source.parent / SESSION_METADATA_FILENAME, Path(checkpoint.get_checkpoint_path(file_path)),
        Path(checkpoint.get_glossary_path(file_path)), Path(checkpoint.get_checkpoint_journal_path(file_path)),
        Path(ai_review_store_path(file_path)),
    )


def temporary_copies(file_path: str, upload_dir: str | Path | None) -> list[Path]:
    """Only abandoned, byte-identical staging files are disposable.

    A different temporary version can be the only copy of an interrupted
    write. Retain it, all journals, user files and unexpected filenames.
    """
    if not upload_dir:
        return []
    from translation.review import review_report_path

    source = Path(file_path)
    if source.parent.parent != Path(upload_dir).resolve() or not load_session_metadata(file_path):
        return []
    require_internal_files(file_path, upload_dir)
    names = (
        (r"\.tmp_translation_[a-z_0-9]{8}\.json", Path(translated_path(file_path))),
        (r"\.review-[a-z_0-9]{8}\.tmp", Path(review_report_path(file_path))),
        (re.escape(SESSION_METADATA_FILENAME) + r"\.[0-9a-f]{32}\.tmp", source.parent / SESSION_METADATA_FILENAME),
    )
    copies = []
    for temp in source.parent.iterdir():
        target = next((p for pattern, p in names if re.fullmatch(pattern, temp.name)), None)
        if not target or not target.is_file() or temp == source or _is_link(temp) or not temp.is_file():
            continue
        if temp.stat().st_nlink != 1 or temp.stat().st_size != target.stat().st_size:
            continue
        if temp.read_bytes() == target.read_bytes():
            copies.append(temp)
    return copies


def _validate_removal_root(source: Path, upload_dir: str | Path | None) -> None:
    if (not upload_dir or source.parent.parent != Path(upload_dir).resolve() or source.resolve() != source
            or source.name.casefold() == SESSION_METADATA_FILENAME or _is_link(source.parent)
            or _is_link(Path(checkpoint.CHECKPOINT_DIR))):
        raise HTTPException(400, "仅可操作程序管理的工作副本")


def require_internal_files(file_path: str, upload_dir: str | Path | None) -> tuple[Path, ...]:
    """Protect original game files, unrelated uploads and links from cleanup."""
    source = Path(file_path)
    if upload_dir:
        _validate_removal_root(source, upload_dir)
    meta = source.parent / SESSION_METADATA_FILENAME
    if meta.exists() and upload_dir:
        data = load_session_metadata(file_path)
        original = data.get("original_path")
        if (not data or data.get("session_id") != source.parent.name
                or not data.get("working_path")
                or path_key(data["working_path"]) != path_key(file_path)
                or (original and path_key(original) == path_key(file_path))):
            raise HTTPException(409, "项目记录与文件不匹配，已保留原文件")
    if upload_dir and not meta.exists() and source.name.casefold() != "manualtransfile.json":
        raise HTTPException(409, "缺少工作副本标识，已保留文件")

    targets = _project_artifacts(file_path)
    for path in targets:
        if _is_link(path) or (path.exists() and not path.is_file()):
            raise HTTPException(409, "项目文件路径异常，已保留文件")
    return targets


def _staging_path(original: Path, removal_id: str) -> Path:
    digest = hashlib.sha256(path_key(original).encode("utf-8")).hexdigest()[:24]
    return original.with_name(f".{removal_id}-{digest}.removing")


def restore_interrupted_purge(file_path: str, upload_dir: str | Path | None) -> None:
    """Recover files staged before a process exit. Never take target paths from the marker."""
    if not upload_dir or not is_trashed(file_path):
        return
    marker = _marker(file_path)
    payload = _read_json(marker)
    token = payload.get("removal_id")
    if not token:
        return
    _validate_removal_root(Path(file_path), upload_dir)
    if not isinstance(token, str) or not re.fullmatch("[a-f0-9]{32}", token):
        raise HTTPException(409, "删除记录异常，已保留项目文件")
    targets = set(_project_artifacts(file_path))
    for alias in payload.get("aliases", []):
        if os.name == "nt" and _source_path(alias) and path_key(alias) == path_key(file_path):
            targets.update(_project_artifacts(alias))
    moves = []
    for target in targets:
        staged = _staging_path(target, token)
        if not staged.exists():
            continue
        if _is_link(staged) or not staged.is_file() or os.path.lexists(target):
            raise HTTPException(409, "恢复位置已被占用，暂存文件已保留")
        moves.append((staged, target))
    for staged, target in moves:
        os.rename(staged, target)
    payload.pop("removal_id", None)
    payload.pop("aliases", None)
    _write_marker(marker, payload)


def purge_history_files(
    file_path: str, upload_dir: str | Path | None, *, purge_working_source: bool,
) -> dict[str, Any]:
    """Stage only the named project artifacts. Roll back if any file is in use."""
    restore_interrupted_purge(file_path, upload_dir)
    targets = require_internal_files(file_path, upload_dir)
    source = Path(file_path)
    remove_source = bool(upload_dir and purge_working_source)
    files = [path for path in targets if path != source or remove_source]
    aliases = []
    if os.name == "nt":
        # Older checkpoint IDs retained path casing. Delete only such aliases
        # whose embedded path AND checkpoint hash identify this exact project.
        cp = Path(checkpoint.get_checkpoint_path(file_path))
        for other in cp.parent.glob(cp.stem[:-12] + "?" * 12 + ".json"):
            if other == cp or _is_link(other):
                continue
            journal = Path(str(other) + ".journal.jsonl")
            if _is_link(journal):
                continue
            try:
                summary = _checkpoint_summary(other, _stamp(other), _stamp(journal))
            except _INVALID:
                continue
            alias = summary["file_path"]
            if path_key(alias) == path_key(file_path):
                aliases.append(alias)
                for path in (other, journal, Path(checkpoint.get_glossary_path(alias)), Path(ai_review_store_path(alias))):
                    if path.is_file() and not _is_link(path):
                        files.append(path)
    if not upload_dir:
        # CLI projects can point directly to a source in the game directory.
        files = [path for path in files if path.name != SESSION_METADATA_FILENAME]
    marker = _marker(file_path) if is_trashed(file_path) else None
    token = uuid.uuid4().hex
    staged: dict[Path, Path] = {}
    skipped = []
    try:
        if marker and upload_dir:
            _write_marker(marker, {**_read_json(marker), "removal_id": token, "aliases": aliases})
        for path in files:
            if not path.exists():
                skipped.append(str(path))
                continue
            if not os.access(path, os.W_OK):
                raise PermissionError("read-only project file")
            temporary = _staging_path(path, token)
            if os.path.lexists(temporary):
                raise FileExistsError("Staging path is occupied")
            os.replace(path, temporary)
            staged[path] = temporary
        # Leave session metadata until last, including during interrupted cleanup.
        for path, temporary in sorted(staged.items(), key=lambda pair: pair[0].name == SESSION_METADATA_FILENAME):
            temporary.unlink()
        if marker:
            marker.unlink()
    except OSError as exc:
        # No unlink happens until every path has been reserved. In particular
        # a Windows sharing violation in the last file leaves the project intact.
        for original, temporary in reversed(staged.items()):
            if temporary.exists() and not original.exists():
                os.replace(temporary, original)
        if marker and upload_dir:
            restore_interrupted_purge(file_path, upload_dir)
        raise HTTPException(409, "清理未完成，请关闭占用项目文件的程序后重试") from exc

    store._CONTEXT_CACHE.pop(checkpoint.get_checkpoint_path(file_path), None)
    removed_dir = False
    if remove_source:
        try:
            source.parent.rmdir()  # Never recursively delete unrelated user files.
            removed_dir = True
        except OSError:
            pass
    return {
        "ok": True, "deleted": [str(path) for path in staged], "skipped": skipped,
        "removed_working_source": source in staged, "removed_session_dir": removed_dir,
    }
