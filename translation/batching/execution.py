from __future__ import annotations

from typing import Any, Callable

from translation.batching.interruption import check_service, interrupt
from translation.batching.payloads import (
    BatchTranslationError,
    translate_batch,
    translate_line_batch,
    translate_parent_batch,
)
from translation.batching.candidates import candidate_template_key, reindex_candidates


RawBatchTranslator = Callable[[str, list[dict[str, Any]], Callable[..., str], dict[str, Any]], dict[int, str]]
Candidate = dict[str, Any]
Payload = tuple[str, str, list[dict[str, Any]]]


def translate_candidate_batch_raw(
    model: str,
    candidates: list[dict[str, Any]],
    *,
    translator: Callable[..., str],
    options: dict[str, Any],
    protocol: str = "json",
) -> dict[int, str]:
    """Translate a prepared candidate batch using the selected response protocol."""
    if protocol == "line":
        batch_translator: RawBatchTranslator = translate_line_batch
    elif protocol == "parent_json":
        batch_translator = translate_parent_batch
    else:
        batch_translator = translate_batch
    representatives: list[dict[str, Any]] = []
    representative_by_key: dict[tuple[Any, ...], int] = {}
    original_to_representative: dict[int, int] = {}
    for candidate in candidates:
        key = candidate_template_key(candidate)
        representative_i = representative_by_key.get(key)
        if representative_i is None:
            representative_i = len(representatives)
            representative_by_key[key] = representative_i
            representatives.append(dict(candidate, i=representative_i))
        original_to_representative[int(candidate["i"])] = representative_i

    try:
        representative_results = batch_translator(
            model,
            representatives,
            translator=translator,
            options=options,
        )
    except BatchTranslationError as exc:
        expanded_partial = {
            original_i: exc.partial_results[representative_i]
            for original_i, representative_i in original_to_representative.items()
            if representative_i in exc.partial_results
        }
        expanded_retry = {
            original_i
            for original_i, representative_i in original_to_representative.items()
            if representative_i in exc.retry_indexes
        }
        raise BatchTranslationError(
            str(exc),
            partial_results=expanded_partial,
            retry_indexes=expanded_retry,
        ) from exc
    return {
        original_i: representative_results[representative_i]
        for original_i, representative_i in original_to_representative.items()
    }


def partition_partial_batch(
    candidates: list[Candidate], error: BatchTranslationError,
) -> tuple[list[Candidate], list[Candidate]]:
    """Keep only unambiguous, nonempty results. Never drop an unreported ID."""
    accepted, pending = [], []
    for candidate in candidates:
        index = candidate["i"]
        translated = error.partial_results.get(index)
        if index not in error.retry_indexes and isinstance(translated, str) and translated.strip():
            accepted.append(candidate)
        else:
            pending.append(candidate)
    return accepted, pending


def recovery_groups(pending: list[Candidate], original_count: int) -> list[list[Candidate]]:
    """Shrink large truncated tails, avoiding repeated near-full resends."""
    if len(pending) > 1 and len(pending) > original_count // 2:
        mid = len(pending) // 2
        return [pending[:mid], pending[mid:]]
    return [pending] if pending else []


def transport_failure_payloads(
    candidates: list[Candidate], error: Exception,
) -> dict[int, Payload]:
    issue_type = (
        "api_quota_exhausted"
        if getattr(error, "quota_exhausted", False)
        else "api_batch_transport_error"
    )
    return {
        candidate["idx"]: (
            candidate["source"], "review_required",
            [{"type": issue_type, "message": str(error)}],
        )
        for candidate in candidates
    }


def translate_candidates_with_split(
    candidates: list[Candidate],
    *,
    batch_options: dict[str, Any],
    batch_protocol: str,
    model: str | None,
    translate_raw: Callable[[list[Candidate], dict[str, Any], str, str | None], dict[int, str]],
    finish_candidate: Callable[[Candidate, str], Payload],
    fallback_candidate: Callable[[Candidate, Exception], dict[int, Payload]],
    check_stop: Callable[[], None] | None = None,
) -> dict[int, Payload]:
    """Keep aligned JSON results and subdivide only unresolved records."""
    translated: dict[int, Payload] = {}
    pending = [candidates] if candidates else []
    while pending:
        if check_stop:
            check_stop()
        batch = reindex_candidates(pending.pop())
        try:
            raw = translate_raw(batch, batch_options, batch_protocol, model)
        except Exception as exc:
            if interrupt(exc, exhausted=True):
                # Preserve the unambiguous prefix of an earlier partial reply.
                # The sequential workflow journals it before raising the stop.
                if translated:
                    return translated
                check_service()
            if isinstance(exc, BatchTranslationError) and exc.partial_results:
                accepted, unresolved = partition_partial_batch(batch, exc)
                if accepted:
                    for candidate in accepted:
                        translated[candidate["idx"]] = finish_candidate(
                            candidate, exc.partial_results[candidate["i"]],
                        )
                    pending.extend(reversed(recovery_groups(unresolved, len(batch))))
                    continue
            # Reducing the batch cannot restore a lost connection, account
            # quota or invalid credentials. Do not multiply physical requests.
            if isinstance(exc, OSError) or isinstance(exc.__cause__, OSError) or hasattr(exc, "retryable"):
                translated.update(transport_failure_payloads(batch, exc))
                continue
            if len(batch) == 1:
                translated.update(fallback_candidate(batch[0], exc))
            else:
                mid = len(batch) // 2
                pending.extend((batch[mid:], batch[:mid]))
            continue
        for candidate in batch:
            translated[candidate["idx"]] = finish_candidate(candidate, raw[candidate["i"]])
    return translated


__all__ = ["translate_candidate_batch_raw", "translate_candidates_with_split"]
