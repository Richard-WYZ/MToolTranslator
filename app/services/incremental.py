"""Explicit, offline inheritance between two MTool projects.

Search uses compact fingerprints only for suggestions. An actual import always
compares the complete source strings, including line endings and game syntax.
"""
from __future__ import annotations

import hashlib
import json
import os
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from app.services import history
from app.services.existing_translations import _audit_record, _publish_copy
from app.services.files import (
    load_session_metadata, save_session_metadata, session_project_info, translated_path,
)
from app.services.versions import Items, _differences, _read_pair, project_revision
from translation import checkpoint
from translation.input import load_json_items
from translation.terminology.store import read_glossary


@lru_cache(maxsize=64)
def _key_sets(path: str, stamp: history.Stamp) -> tuple[frozenset[int], frozenset[int]]:
    # Python's randomized hashes are process-local. A collision can at most
    # suggest a comparison. Never use them for transfer or project identity.
    keys = [k for k, _ in load_json_items(path) if k.strip()]
    return frozenset(map(hash, keys)), frozenset(hash(k) for k in keys if len(k.strip()) >= 6)


def suggestions(root: str | Path, path: str) -> list[dict]:
    keys, distinctive = _key_sets(path, history._stamp(Path(path)))
    matches = []
    if not keys:
        return matches
    for item in history._working_copies(root).values():
        other = item["file_path"]
        if history.path_key(other) == history.path_key(path) or history.is_trashed(other):
            continue
        try:
            if not Path(translated_path(other)).is_file():
                continue
            history.require_internal_files(other, root)
            old, _ = _key_sets(other, history._stamp(Path(other)))
            shared = len(keys & old)
            if not shared:
                continue
            info = session_project_info(other)
            # Common menu choices alone should not auto-suggest a game.
            similarity = shared / max(len(old), len(keys))
            has_dialogue = not distinctive.isdisjoint(old)
            matches.append({
                "file_path": other, "name": info["project_display_name"],
                "label": info["version_label"], "created_at": info["created_at"],
                "matching": shared, "total": len(old),
                "likely": (similarity >= .5 and has_dialogue and (shared >= 8 or shared == len(keys) == len(old))),
            })
        except (HTTPException, OSError, ValueError, AttributeError, TypeError):
            continue
    matches.sort(key=lambda item: (item["likely"], item["matching"], item["created_at"]), reverse=True)
    return matches


def _references(new: Items, old: Items) -> dict[str, list[str]]:
    """Suggest a single replacement only between unchanged neighboring anchors."""
    positions = {key: index for index, (key, _) in enumerate(old)}
    present = {key for key, _ in new}
    references = {}
    if len(new) < 2:
        return references
    for i, (key, _) in enumerate(new):
        if key in positions or not 4 <= len(key) <= 512:
            continue
        before = positions.get(new[i - 1][0]) if i else -1
        after = positions.get(new[i + 1][0]) if i + 1 < len(new) else len(old)
        if before is None or after is None or after != before + 2:
            continue
        previous, translation = old[before + 1]
        if (previous in present or not translation.strip() or previous == translation
                or len(previous) > 512 or abs(len(previous) - len(key)) > len(key) // 2):
            continue
        if SequenceMatcher(None, previous, key, autojunk=False).ratio() >= .65:
            references[str(i)] = [previous, translation]
    return references


def _revision(path: str, previous: str) -> str:
    return hashlib.sha256((project_revision(path) + project_revision(previous)).encode()).hexdigest()


def _records(new: Items, old: Items, prior: dict) -> tuple[list[dict], dict, dict]:
    by_source = {key: (idx, text) for idx, (key, text) in enumerate(old)}
    counts = dict(reused=0, manual=0, existing=0, pending=0, added=0, changed=0, removed=0, conflicts=0)
    references = _references(new, old)
    counts["changed"] = len(references)
    counts["removed"] = len(by_source.keys() - {key for key, _ in new}) - counts["changed"]
    records = []
    for row, (source, value) in enumerate(new):
        idx, previous = by_source.get(source, (-1, ""))
        entry = prior.get(f"{idx}_0", {})
        manual = checkpoint.manual_review_matches(entry, source)
        if idx < 0 and str(row) not in references:
            counts["added"] += 1
        # A translation supplied in the new file wins over a different
        # historical value. Retain both for an explicit review.
        if value.strip() and value != source and not (value == previous and manual):
            result = _audit_record(source, value)
            counts["existing"] += 1
            conflict = previous.strip() and previous != value and (previous != source or manual)
            if conflict:
                references[str(row)] = [source, previous]
                counts["conflicts"] += 1
            if conflict or result["status"] == "review_required":
                result["manual_review"] = {"action": "draft", "source": source, "translation": value}
                result["status"] = "translated_needs_review"
        elif manual:
            result = _audit_record(source, previous)
            result.update(status=entry["status"], issues=entry.get("issues", []),
                          manual_review=entry["manual_review"])
            counts["manual"] += 1
            counts["reused"] += 1
        else:
            can_reuse = (
                idx >= 0 and previous.strip() and not entry.get("pending_retranslation")
                and entry.get("status") != "review_required"
                and (previous != source or entry.get("status") == "preserved")
            )
            result = _audit_record(source, previous) if can_reuse else {}
            if result and result["status"] != "review_required":
                counts["reused"] += 1
                result["model_identifier"] = entry.get("model_identifier", "")
            else:
                counts["pending"] += 1
                result = {"original": source, "translated": value, "status": "review_required",
                          "issues": [], "pending_retranslation": True}
        records.append({**result, "batch_id": "incremental", "row": row, "col": 0})
    return records, references, counts


def compare_or_inherit(path: str, previous: str, *, apply: bool, revision: str = "") -> dict[str, Any]:
    if history.path_key(previous) == history.path_key(path):
        raise HTTPException(400, "请选择另一个项目作为旧版本")
    meta = load_session_metadata(path)
    if not meta or meta.get("session_id") != Path(path).parent.name:
        raise HTTPException(409, "请先导入新版本的原文")
    dest = Path(translated_path(path))
    term_path = Path(checkpoint.get_glossary_path(path))
    if any(os.path.lexists(f) for f in (dest, checkpoint.get_checkpoint_path(path),
                                         checkpoint.get_checkpoint_journal_path(path), term_path)):
        raise HTTPException(409, "当前项目已有进度或术语，请重新导入新文件后继承")
    current = _revision(path, previous)
    if apply and current != revision:
        raise HTTPException(409, "项目内容已更新，请重新比较版本")
    data, old = _read_pair(previous)
    if next(_differences(data, old), None):
        raise HTTPException(409, "旧版本译文与断点有差异，请先在项目历史中比较版本")
    new = load_json_items(path)
    if not set(dict(new)).intersection(dict(old)):
        raise HTTPException(400, "两个版本没有完全相同的原文，请选择同一游戏的版本")
    records, references, counts = _records(new, old, data["entries"])
    terms, _ = read_glossary(checkpoint.get_glossary_path(previous)) or ({}, {})
    info = session_project_info(previous)
    result = {
        "revision": current, "previous_path": previous, "name": info["project_display_name"],
        "total": len(new), "terms": len(terms), **counts,
    }
    if not apply:
        return result
    if _revision(path, previous) != current:
        raise HTTPException(409, "项目已更新，请重新比较版本")
    output = [(r["original"], r["translated"]) for r in records]
    created: list[Path] = []

    def publish() -> None:
        try:
            if terms:
                with term_path.open("x", encoding="utf-8") as stream:
                    created.append(term_path)
                    json.dump({"version": 2, "terms": terms, "candidates": {}}, stream, ensure_ascii=False)
            _publish_copy(dest, output)
            created.append(dest)
            save_session_metadata(path, {
                **meta, "family_id": info["family_id"], "parent_session": info["session_id"],
                "project_name": meta.get("project_name") or info["project_display_name"],
                "version_label": "增量版本", "inheritance": counts,
            })
        except BaseException:
            for artifact in created:
                artifact.unlink(missing_ok=True)
            raise

    checkpoint.initialize_import(path, records, write_output=publish, model="incremental", previous_rows=references)
    return {**result, "ok": True}
