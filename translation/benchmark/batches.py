"""Bounded production-protocol benchmark using synthetic sources only."""
from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
from typing import Any

from translation.batching import (
    BatchTranslationError,
    default_batch_options,
    finish_batch_translation,
    prepare_model_candidate,
    reindex_candidates,
    translate_candidate_batch_raw,
)
from translation.batching.execution import partition_partial_batch, recovery_groups
from translation.benchmark.scoring import CRITICAL_ISSUES, score_output
from translation.benchmark.suite import BenchmarkCase
from translation.config import batch_translation_config, think_setting
from translation.models.transport import OperationCancelled
from translation.pollution import translation_pollution_issues
from translation.protection.restore import restore_protected_translation
from translation.quality import status_for_output
from translation.terminology import Glossary
from translation.usage import BudgetExceeded


BATCH_SIZE = 20
STOP_MODEL_REASONS = {"quota_exhausted", "authentication", "region_restricted", "model_not_found"}
Candidate = dict[str, Any]
Sample = dict[str, Any]


def _appears_cut_off(response: str) -> bool:
    """Only infer likely truncation when the JSON text stops mid-value or container."""
    text = response.strip().removeprefix('```json').removeprefix('```').removesuffix('```').strip()
    if not text.startswith(("[", "{")):
        return False
    try:
        json.loads(text)
    except json.JSONDecodeError as exc:
        return exc.pos >= len(text) - 1 or exc.msg.startswith("Unterminated string")
    return False


def _score_row(candidate: Candidate, case: BenchmarkCase, raw: str, glossary: Glossary) -> Sample:
    def restore(source, prepared, protected, translated, symbols, terms, runtime, hits):
        return restore_protected_translation(
            glossary=glossary, original_text=source, prepared_text=prepared, protected_text=protected,
            translated=translated, symbol_tokens=symbols, term_tokens=terms, runtime_tokens=runtime, term_hits=hits,
        )

    output, _, findings = finish_batch_translation(
        candidate, raw, glossary=glossary, restore_func=restore,
        pollution_issues_func=translation_pollution_issues, status_for_output_func=status_for_output,
    )
    return {"output": output[:500], "error": "", **score_output(case, output, extra_issues=findings)}


def _measure(
    model: str, group: list[Candidate], cases: Sequence[BenchmarkCase], translate: Callable[..., str],
    classify: Callable[[Exception], dict[str, Any]] | None, check_stop: Callable[[], None],
) -> tuple[dict[int, Sample], bool, bool]:
    check_stop()
    cfg = batch_translation_config()
    cut_off = malformed = False

    def send(name, text, prompt, options):
        nonlocal cut_off
        check_stop()
        response = translate(
            name, text, system_prompt=prompt, options=options, think=think_setting(),
            timeout=cfg.get("timeout", 180), response_format=cfg.get("response_format"),
        )
        cut_off = _appears_cut_off(response)
        return response

    group = reindex_candidates(group)
    diagnosis = {}
    try:
        raw = translate_candidate_batch_raw(
            model, group, translator=send, options=default_batch_options(cfg),
        )
    except BatchTranslationError as exc:
        malformed = True
        accepted, _ = partition_partial_batch(group, exc)
        raw = {entry["i"]: exc.partial_results[entry["i"]] for entry in accepted}
    except (OperationCancelled, BudgetExceeded):
        raise
    except Exception as exc:
        check_stop()
        # Use the same redacted diagnosis as the model availability test.
        diagnosis = classify(exc) if classify else {}
        raw = {}

    check_stop()
    glossary = Glossary.in_memory()
    rows: dict[int, Sample] = {}
    for candidate in group:
        idx = candidate["idx"]
        if candidate["i"] in raw:
            rows[idx] = _score_row(candidate, cases[idx], raw[candidate["i"]], glossary)
        else:
            message = "返回缺行或格式错误" if malformed else diagnosis.get("reason_label") or "模型请求失败"
            rows[idx] = {
                "output": "", "score": 0.0, "critical": True, "adult_supported": False, "error": message,
                "issues": [{"type": "batch_response_error" if malformed else "request_error", "message": message}],
                **diagnosis,
            }
    return rows, malformed, cut_off


def measure_batches(
    model: str, cases: Sequence[BenchmarkCase], repetition: int, *, translate: Callable[..., str],
    classify: Callable[[Exception], dict[str, Any]] | None,
    check_stop: Callable[[], None], announce: Callable[[int, str], None],
) -> tuple[list[Sample], dict[str, int]]:
    """Run two model-bound batches. Retry only missing or hard-failed rows once."""
    candidates = [
        dict(prepare_model_candidate(batch_i=i, idx=i, source=case.source), preserve_source_layout=True)
        for i, case in enumerate(cases)
    ]
    groups = [candidates[i:i+BATCH_SIZE] for i in range(0, len(candidates), BATCH_SIZE)]
    workers = 1 if model.startswith("ollama:") else 2
    counts = {"initial_batches": 0, "retry_batches": 0, "truncated_batches": 0, "malformed_batches": 0}
    rows: dict[int, Sample] = {}
    blocked = False

    def request(group: list[Candidate]):
        return _measure(model, group, cases, translate, classify, check_stop)

    def dispatch(jobs: list[list[Candidate]]) -> Iterator[tuple[dict[int, Sample], bool, bool]]:
        # Keep models isolated: only this model's two batches may overlap.
        for index in range(0, len(jobs), workers):
            check_stop()
            if blocked:
                break
            wave = jobs[index:index + workers]
            if len(wave) == 1:
                yield request(wave[0])
                continue
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="model-benchmark") as pool:
                futures = [pool.submit(copy_context().run, request, group) for group in wave]
                for future in as_completed(futures):
                    yield future.result()

    retries: list[list[Candidate]] = []
    finished = 0
    for retry, jobs in ((False, groups), (True, retries)):
        if not jobs or blocked:
            break
        announce(finished, "batch_retry" if retry else "batch")
        for measured, malformed, cut_off in dispatch(jobs):
            counts["retry_batches" if retry else "initial_batches"] += 1
            counts["malformed_batches"] += int(malformed)
            counts["truncated_batches"] += int(cut_off)
            pending = []
            for idx, sample in measured.items():
                if sample.get("reason_code") in STOP_MODEL_REASONS:
                    blocked = True
                if retry:
                    sample["retried"] = True
                    sample["first_pass"] = False
                else:
                    sample["first_pass"] = bool(sample.get("accepted"))
                    # Gold concepts exist only for scoring. A retry should be
                    # triggered by production checks, not by the answer key.
                    repairable = any(
                        issue["type"] in CRITICAL_ISSUES and issue["type"] != "missing_critical_meaning"
                        for issue in sample["issues"]
                    )
                    if (malformed and sample["error"]) or (not sample["error"] and repairable):
                        item = candidates[idx]
                        if not sample["error"]:
                            item = dict(item, quality_retry={
                                "previous": "", "issues": [
                                    issue["type"] for issue in sample["issues"]
                                    if issue["type"] != "missing_critical_meaning"
                                ],
                            })
                        pending.append(item)
                rows[idx] = sample
            if pending:
                retries.extend(recovery_groups(pending, len(measured)))
            # A queued repair is still in progress. Keep 100% for settled work.
            finished += len(measured) - len(pending)
            announce(finished, "batch_retry" if retry else "batch")

    return [
        {
            "case_id": cases[idx].case_id, "category": cases[idx].category, "adult": cases[idx].adult,
            "source": cases[idx].source, "repetition": repetition + 1, **rows[idx],
        }
        for idx in sorted(rows)
    ], counts
