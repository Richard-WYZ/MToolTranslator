"""Single-use cancellation IDs shared by model setup, tests and benchmarks."""

from __future__ import annotations

import re
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from typing import Iterator

from fastapi import HTTPException

from translation.models.transport import (
    OperationCancelled, RequestCancellation, cancellation_scope, check_cancelled, operation_commit,
)

ID_PATTERN = r"^[0-9a-fA-F]{32}$"
_RECENT_LIMIT = 2048
_RECENT_TTL = 300.0
_lock = threading.Lock()
_active: dict[str, RequestCancellation] = {}
_recent: OrderedDict[str, tuple[float, bool]] = OrderedDict()


def _validated_id(operation_id: str) -> str:
    if not isinstance(operation_id, str) or not re.fullmatch(ID_PATTERN, operation_id):
        raise ValueError("操作编号无效")
    return operation_id.lower()


def _expire() -> None:
    now = time.monotonic()
    while _recent and (next(iter(_recent.values()))[0] <= now or len(_recent) >= _RECENT_LIMIT):
        _recent.popitem(last=False)


def cancel_operation(operation_id: str) -> bool:
    """A cancel can arrive before its request. Reserve that ID until late traffic drains."""
    key = _validated_id(operation_id)
    with _lock:
        _expire()
        if key in _recent:
            return _recent[key][1]
        operation = _active.get(key)
        if operation is None:
            _recent[key] = (time.monotonic() + _RECENT_TTL, True)
            return True
    # A local commit may still be finishing. Never block an unrelated test's cancellation.
    return operation.cancel()


@contextmanager
def operation_scope(operation_id: str | None) -> Iterator[None]:
    """Optional to preserve ordinary translation and legacy clients."""
    if operation_id is None:
        yield
        return
    key = _validated_id(operation_id)
    operation = RequestCancellation()
    with _lock:
        _expire()
        if key in _active or key in _recent:
            raise OperationCancelled("操作已停止或编号已使用")
        _active[key] = operation
    cancelled = False
    try:
        with cancellation_scope(operation):
            try:
                yield
            except Exception:
                # A client adapter may wrap the transport cancellation.
                operation.check()
                raise
    except OperationCancelled:
        cancelled = True
        raise
    finally:
        with _lock:
            _active.pop(key, None)
            _expire()
            _recent[key] = (time.monotonic() + _RECENT_TTL, cancelled)


@contextmanager
def foreground_operation(operation_id: str | None) -> Iterator[None]:
    """Map a cancellation at the request boundary, never to model failure."""
    try:
        if operation_id is not None:
            _validated_id(operation_id)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    try:
        with operation_scope(operation_id):
            yield
    except OperationCancelled as exc:
        raise HTTPException(409, "操作已停止") from exc


__all__ = [
    "ID_PATTERN", "OperationCancelled", "cancel_operation", "check_cancelled",
    "foreground_operation", "operation_commit", "operation_scope",
]
