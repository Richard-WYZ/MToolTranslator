"""Bounded recovery for primary jobs in the event-driven batch workflow."""
from __future__ import annotations

from dataclasses import replace
from typing import Callable

from translation.batching import BatchJob, BatchResult, BatchTranslationError, reindex_candidates
from translation.batching.execution import Candidate, Payload, partition_partial_batch, recovery_groups
from translation.quality.status import HARD_REVIEW_ISSUE_TYPES


_REPAIRABLE = HARD_REVIEW_ISSUE_TYPES | {
    "symbol_preservation", "numeric_preservation", "line_break_preservation",
}
_ISOLATE_CONTEXT = {
    "context_contamination", "duplicated_clause", "line_break_preservation",
    "symbol_preservation", "numeric_preservation", "runtime_token_preservation",
}


def split_partial_response(
    job: BatchJob, result: BatchResult, *, single_model: bool,
) -> tuple[BatchJob, BatchResult, list[BatchJob]]:
    """Finish aligned rows now and put only missing JSON IDs back on the queue."""
    error = result.error
    if not isinstance(error, BatchTranslationError):
        return job, result, []
    if single_model and job.protocol == "line":
        # A missing line can shift all subsequent IDs. Retry the whole group
        # once via JSON, on the same bounded queue as ordinary recovery.
        accepted, pending = [], job.candidates
    elif job.protocol == "json":
        accepted, pending = partition_partial_batch(job.candidates, error)
    else:
        return job, result, []
    if not accepted and (
        not single_model
        or any(item.get("_prior_attempts") for item in pending)
    ):
        return job, result, []

    groups = recovery_groups(pending, len(job.candidates)) if job.protocol == "json" else [pending]
    followups = [
        replace(
            job, batch_id=f"{job.batch_id}_missing_{part}", priority=0, protocol="json",
            retry_limit=0 if single_model else job.retry_limit,
            candidates=reindex_candidates([
                dict(item, _prior_attempts=item.get("_prior_attempts", 0) + result.attempts)
                for item in group
            ]),
        )
        for part, group in enumerate(groups) if group
    ]
    return (
        replace(job, candidates=accepted),
        replace(result, translations=error.partial_results, error=None),
        followups,
    )


def invalid_response_payloads(job: BatchJob, error: BatchTranslationError) -> dict[int, Payload]:
    """Preserve the source when a smaller batch is still entirely unaligned."""
    return {
        candidate["idx"]: (
            candidate["source"], "review_required",
            [{"type": "api_batch_response_error", "message": str(error)}],
        )
        for candidate in job.candidates
    }


def _repairable_issues(payload: Payload) -> set[str]:
    return {item["type"] for item in payload[2] if item.get("type") in _REPAIRABLE}


def defer_single_model_repairs(
    candidates: list[Candidate], payloads: dict[int, Payload],
    buffer: list[Candidate], attempts: int,
) -> list[Candidate]:
    """Coalesce failures from several batches instead of one request per row."""
    accepted: list[Candidate] = []
    for candidate in candidates:
        payload = payloads[candidate["idx"]]
        issues = _repairable_issues(payload)
        if not issues or any(str(issue.get("type", "")).startswith("api_") for issue in payload[2]):
            accepted.append(candidate)
            continue
        repair = dict(
            candidate,
            quality_retry={"previous": "", "issues": sorted(issues)},
            _first_pass=payload,
            _prior_attempts=candidate.get("_prior_attempts", 0) + attempts,
        )
        if issues & _ISOLATE_CONTEXT:
            repair.pop("contexts", None)
        buffer.append(repair)
    return accepted


def finish_single_model_repair(
    job: BatchJob, result: BatchResult, finish: Callable[[Candidate, str], Payload],
) -> dict[int, Payload]:
    """One attempt only. Keep the original evidence if a repair fails."""
    raw = result.translations
    if isinstance(result.error, BatchTranslationError):
        accepted, _pending = partition_partial_batch(job.candidates, result.error)
        raw = {item["i"]: result.error.partial_results[item["i"]] for item in accepted}

    outputs = {}
    for candidate in job.candidates:
        previous = candidate["_first_pass"]
        output = previous
        if candidate["i"] in raw:
            repaired = finish(candidate, raw[candidate["i"]])
            if repaired[1] != "review_required" and not _repairable_issues(repaired):
                output = repaired
        outputs[candidate["idx"]] = output
    return outputs
