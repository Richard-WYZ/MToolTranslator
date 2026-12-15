"""Turn a translated MTool upload into a reviewable local project."""

from __future__ import annotations

import os
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

from fastapi import HTTPException

import translation.checkpoint as checkpoint
from app.services.files import has_existing_translation, load_session_metadata, translated_path
from translation.classification import deterministic_translation
from translation.input import is_mtool_items, load_json_items
from translation.output import write_json_items
from translation.quality import status_for_output
from translation.review.final_audit import audit_translation


def _audit_record(source: str, value: str) -> dict[str, Any]:
    preserved = not source.strip() or (value == source and deterministic_translation(source) == source)
    issues = [] if preserved else audit_translation(source, value)
    return {
        "original": source, "translated": value,
        "status": "preserved" if preserved else status_for_output(source, value, issues),
        "issues": issues, "batch_id": "imported",
        "final_artifact_issue_types": sorted({issue["type"] for issue in issues}),
    }


def _publish_copy(target: Path, items: list[tuple[str, str]]) -> None:
    # Serialize the exact values that were checked, even if the upload changes.
    with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".tmp", delete=False) as handle:
        staged = Path(handle.name)
    try:
        write_json_items(items, str(staged))
        if os.name == "nt":
            os.rename(staged, target)
        else:
            os.link(staged, target)
    finally:
        staged.unlink(missing_ok=True)


def import_for_review(upload_dir: str | Path, session_id: str, file_path: str) -> dict[str, Any]:
    source = Path(file_path).resolve()
    if (
        source.parent.parent != Path(upload_dir).resolve() or source.parent.name != session_id
        or source.suffix.lower() != ".json" or not source.is_file()
    ):
        raise HTTPException(status_code=400, detail="请先导入要检查的 MTool 文件")
    metadata = load_session_metadata(source)
    if metadata.get("session_id") != session_id or metadata.get("working_path") != str(source):
        raise HTTPException(status_code=409, detail="项目与文件不匹配，请重新导入")
    dest = Path(translated_path(str(source)))
    if dest.exists() or Path(checkpoint.get_checkpoint_path(str(source))).exists():
        raise FileExistsError("此项目已有进度，请直接打开原文与译文")
    items = load_json_items(str(source))
    if not is_mtool_items(items) or not any(has_existing_translation(*pair) for pair in items):
        raise HTTPException(status_code=400, detail="文件中没有可检查的已有译文")
    records = [_audit_record(key, value) for key, value in items]
    checkpoint.initialize_import(str(source), records, write_output=lambda: _publish_copy(dest, items))
    counts = Counter(record["status"] for record in records)
    return {
        "total": len(records), "translated": counts["translated"], "preserved": counts["preserved"],
        "review_required": counts["review_required"],
        "translated_needs_review": counts["translated_needs_review"],
    }
