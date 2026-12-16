"""Recover an interrupted materialization and keep previous translations accessible.

The checkpoint owns finished rows. An output is a materialized view; rows with
no durable entry can still be exported as partial results, never as completed
work. All writes here are made while an operation owns the project.
"""
from __future__ import annotations

import hashlib
import os
import shutil
from functools import lru_cache
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from app.services.files import (
    load_session_metadata, save_mtool_upload, save_session_metadata,
    session_metadata_path, session_project_info, translated_path,
)
from translation import checkpoint
from translation.input import load_json_items
from translation.output import TranslationWriter

Items = list[tuple[str, str]]


def project_revision(path: str) -> str:
    digest = hashlib.sha256()
    for name in (path, translated_path(path), checkpoint.get_checkpoint_path(path),
                 checkpoint.get_checkpoint_journal_path(path), checkpoint.get_glossary_path(path),
                 session_metadata_path(path)):
        try:
            stat = os.stat(name)
            stamp = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
        except FileNotFoundError:
            stamp = None
        digest.update(str((name, stamp)).encode("utf-8"))
    return digest.hexdigest()


def _read(path: str) -> dict[str, Any]:
    try:
        data = checkpoint.load_checkpoint(path, share_model_configuration=True)
        if not isinstance(data.get("entries"), dict):
            raise ValueError("Invalid checkpoint entries")
        return data
    except (OSError, TypeError, ValueError, KeyError, AttributeError) as exc:
        raise HTTPException(409, "断点异常，请先从项目历史取回译文") from exc


def _differences(data: dict, values: Items):
    for index, (source, value) in enumerate(values):
        entry = data["entries"].get(f"{index}_0")
        if not entry:
            continue
        if (not isinstance(entry, dict) or entry.get("original") != source
                or not isinstance(entry.get("translated"), str)
                or entry.get("row", index) != index or entry.get("col", 0) != 0):
            raise HTTPException(409, "断点与工作副本的原文不一致，已保留现有文件")
        if entry["translated"] != value:
            yield {"row": index, "source": source, "checkpoint": entry["translated"], "output": value}


def require_consistent_output(path: str, values: Items) -> None:
    if next(_differences(_read(path), values), None):
        raise HTTPException(409, "译文与断点有差异，请在项目历史中先比较两个版本")


def _read_pair(path: str) -> tuple[dict, Items]:
    output = load_json_items(translated_path(path))
    if [k for k, _ in output] != [k for k, _ in load_json_items(path)]:
        raise HTTPException(409, "译文顺序或原文已变化，请先取回译文")
    return _read(path), output


@lru_cache(maxsize=256)
def _conflict_count(path: str, revision: str) -> int:
    data = _read(path)
    if not data["entries"]:
        return 0
    return sum(1 for _ in _differences(data, load_json_items(translated_path(path))))


def conflict_count(path: str) -> int:
    if not Path(translated_path(path)).is_file():
        return 0
    return _conflict_count(path, project_revision(path))


def compare_output(path: str, offset: int = 0) -> dict:
    revision = project_revision(path)
    data, output = _read_pair(path)
    rows = list(_differences(data, output))
    return {"revision": revision, "total": len(rows), "offset": offset, "rows": rows[offset:offset + 25]}


def _archive(path: str, data: dict, output: Items, label: str, *, imported: bool = False) -> str:
    """Create an independent history version, with no linked overwrite target."""
    from app.services.existing_translations import _audit_record, _publish_copy

    source = Path(path)
    info = session_project_info(path)
    result = save_mtool_upload(source.parent.parent, source.name, source.read_bytes())
    new = result["saved_path"]
    glossary = Path(checkpoint.get_glossary_path(path))
    copied = Path(checkpoint.get_glossary_path(new))
    dest = Path(translated_path(new))
    try:
        metadata = load_session_metadata(new)
        metadata.update(family_id=info["family_id"], parent_session=info["session_id"],
                        project_name=info["project_display_name"], version_label=label)
        save_session_metadata(new, metadata)
        if glossary.is_file():
            with glossary.open("rb") as inp, copied.open("xb") as out:
                shutil.copyfileobj(inp, out)
        if imported:
            checkpoint.initialize_import(new, [_audit_record(k, t) for k, t in output],
                                         write_output=lambda: _publish_copy(dest, output))
        else:
            _publish_copy(dest, output)
            checkpoint.save_checkpoint(new, dict(data, task_id="", created_at=metadata["created_at"]))
        return new
    except BaseException:
        # Only this freshly allocated upload can own these exact paths.
        for artifact in (copied, dest, Path(checkpoint.get_checkpoint_path(new)),
                         session_metadata_path(new), Path(new)):
            artifact.unlink(missing_ok=True)
        Path(new).parent.rmdir()
        raise


def prepare_run(path: str, mode: str, model: str) -> None:
    """Snapshot an existing version before replacing any automatic translations."""
    meta = load_session_metadata(path)
    if not meta or not Path(translated_path(path)).is_file():
        return
    from app.services.history import is_trashed, require_internal_files

    require_internal_files(path, Path(path).parent.parent)
    data, output = _read_pair(path)
    if next(_differences(data, output), None):
        raise HTTPException(409, "译文与断点有差异，请先在项目历史中比较版本")
    entries = data["entries"]
    if not entries or mode == "remaining":
        return
    old_model = data.get("model")
    if mode != "retranslate" and old_model == model and data["stats"]["completed"] < len(output):
        return
    if not any(text.strip() and text != key for key, text in output):
        return
    # An interrupted retry or an unchanged re-check needs no duplicate snapshot.
    signature = hashlib.sha256(Path(translated_path(path)).read_bytes()).hexdigest()
    if meta.get("archived_output") == signature:
        saved = meta.get("archive_session", "")
        if saved and Path(saved).name == saved:
            older = Path(path).parent.parent / saved / Path(path).name
            if (older.is_file() and not is_trashed(str(older)) and Path(translated_path(str(older))).is_file()
                    and load_session_metadata(older).get("parent_session") == meta.get("session_id")):
                return
    archive = _archive(path, data, output, "重译前")
    meta.update(archived_output=signature, archive_session=Path(archive).parent.name)
    save_session_metadata(path, meta)


def reconcile_output(path: str, choice: str, revision: str) -> dict:
    """Preserve the other version before resolving an explicitly reviewed difference."""
    from app.services.review import invalidate_review_cache

    if choice not in {"checkpoint", "output"} or revision != project_revision(path):
        raise HTTPException(409, "项目已更新，请重新比较译文")
    data, output = _read_pair(path)
    changes = list(_differences(data, output))
    if not changes:
        return {"ok": True, "resolved": 0}
    canonical = output.copy()
    for row in changes:
        canonical[row["row"]] = row["source"], row["checkpoint"]
    if choice == "checkpoint":
        other = _archive(path, data, output, "恢复前的文件", imported=True)
    else:
        if any(change["source"].strip() and not change["output"].strip() for change in changes):
            raise HTTPException(409, "文件版本包含空译文，请先使用断点，另一个版本会保存在历史中")
        other = _archive(path, data, canonical, "恢复前的断点")
    if revision != project_revision(path):
        raise HTTPException(409, "项目已更新，已保留两个版本，请重新比较")
    if choice == "checkpoint":
        TranslationWriter("json", canonical, translated_path(path), periodic_enabled=False).flush()
    else:
        # File changes are drafts until the user validates them. Recompose any
        # dependent parent rows through the same path used by the editor.
        from app.services.review import _apply_edits

        _apply_edits(path, [
            {"row": c["row"], "col": 0, "action": "draft", "text": c["output"],
             "expected_original": c["source"]}
            for c in changes
        ], None)
    invalidate_review_cache(path)
    return {"ok": True, "resolved": len(changes), "archived_path": other}
