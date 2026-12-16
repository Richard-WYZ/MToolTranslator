"""Serialize committed edits with in-flight translations for the same project."""

from __future__ import annotations

import os
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator, TYPE_CHECKING

if TYPE_CHECKING:
    from translation.batching.interruption import TranslationInterrupted


# Output replacement and publishing a checkpoint edit have to agree on ordering.
# Reentrant because committing a review edit also invokes a writer callback.
COMMIT_LOCK = threading.RLock()
_ACTIVE: dict[str, LiveRows] = {}
_CURRENT: ContextVar[LiveRows | None] = ContextVar("active_translation", default=None)


class LiveRows(list[tuple[Any, Any]]):
    """The writer's working rows, with an overlay of hand edits made during this run.

    Only edits made after the worker began need a fence. Earlier edits are
    restored by the regular checkpoint/manual-review path. Every assignment
    (including delayed composition and glossary updates) goes through here.
    """

    def __init__(self, key: str) -> None:
        super().__init__()
        self.key = key
        self.edits: dict[int, dict[str, Any]] = {}
        self.previous: dict[int, str] = {}
        self.interruption: TranslationInterrupted | None = None

    def initialize(self, items: list[tuple[Any, Any]]) -> None:
        with COMMIT_LOCK:
            self.extend(items)
            for entry in self.edits.values():
                self.accept_edit(entry)

    def __setitem__(self, row: int, pair: tuple[Any, Any]) -> None:
        with COMMIT_LOCK:
            if row not in self.edits:
                super().__setitem__(row, pair)

    def accept_edit(self, entry: dict[str, Any]) -> None:
        row = int(entry["row"])
        self.edits[row] = entry
        if 0 <= row < len(self) and self[row][0] == entry["original"]:
            super().__setitem__(row, (entry["original"], entry["translated"]))

    def protect(self, record: dict[str, Any]) -> dict[str, Any] | None:
        """Recheck at journal time as the worker can buffer many completed batches."""
        row = int(record["row"])
        if row in self.edits:
            return None
        if (record.get("status") != "review_required" or row not in self.previous
                or record.get("retained_previous")):
            return record
        # A failed retranslation must never replace a usable translation with
        # empty text, the source, or broken placeholders.
        previous = self.previous[row]
        self[row] = (self[row][0], previous)
        issues = list(record.get("issues") or [])
        issues.append({"type": "retranslation_failed", "message": "新译文未通过检查，已保留上次译文"})
        return {**record, "translated": previous, "issues": issues, "retained_previous": True}


def active_rows(file_path: str) -> LiveRows | None:
    return _ACTIVE.get(os.path.normcase(os.path.abspath(file_path)))


def current_rows() -> LiveRows | None:
    return _CURRENT.get()


@contextmanager
def live_translation(file_path: str) -> Iterator[LiveRows]:
    """Cover both direct pipeline users and the application's final audit stage."""
    key = os.path.normcase(os.path.abspath(file_path))
    current = current_rows()
    if current is not None and current.key == key:
        yield current
        return
    rows = LiveRows(key)
    with COMMIT_LOCK:
        if key in _ACTIVE:
            raise RuntimeError("项目已在翻译中，请等待当前任务结束")
        _ACTIVE[key] = rows
    token = _CURRENT.set(rows)
    try:
        yield rows
    finally:
        _CURRENT.reset(token)
        with COMMIT_LOCK:
            _ACTIVE.pop(key, None)
        rows.edits.clear()
        rows.previous.clear()
