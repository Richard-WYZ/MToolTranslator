"""Bounded dispatch for independent AI review and verification batches."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
from time import monotonic
from typing import Callable

from translation.batching.interruption import service_error
from translation.models.transport import OperationCancelled
from translation.usage import BudgetExceeded


class ReviewStopped(RuntimeError):
    """A service or user stop must never trigger a fallback model."""


def raise_if_stopped(exc: Exception) -> None:
    if isinstance(exc, (BudgetExceeded, ReviewStopped, OperationCancelled)):
        raise exc
    interruption = service_error(exc, exhausted=True)
    if interruption:
        raise ReviewStopped(str(interruption)) from exc


def run_stage(
    batches: list[list[dict]], *, process: Callable, on_failure: Callable,
    check_cancelled: Callable, progress: Callable, previous: dict | None = None,
    save: Callable | None = None, local: bool = False,
) -> dict:
    """Only in-flight calls can finish after a stop. Retain their results."""
    results = dict(previous or {})
    queued = iter(batches)
    workers = 1 if local else min(4, max(1, len(batches)))
    in_flight = {}
    last_saved = monotonic()
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ai-review") as pool:
        try:
            while True:
                check_cancelled()
                while len(in_flight) < workers and (batch := next(queued, None)):
                    in_flight[pool.submit(copy_context().run, process, batch)] = batch
                if not in_flight:
                    break
                future = next(as_completed(in_flight))
                batch = in_flight.pop(future)
                try:
                    results.update(future.result())
                except Exception as exc:
                    raise_if_stopped(exc)
                    results.update(on_failure(batch))
                progress(len(results))
                if save and monotonic() - last_saved >= 5:
                    save(results)
                    last_saved = monotonic()
        except Exception:
            for future in in_flight:
                if not future.cancel() and future.exception() is None:
                    results.update(future.result())
            if save:
                save(results)
            raise
    return results
