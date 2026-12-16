from __future__ import annotations

import threading
import time
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Callable

from translation.benchmark.batches import BATCH_SIZE, STOP_MODEL_REASONS, measure_batches
from translation.benchmark.scoring import (
    MIN_ACCEPTANCE_RATE, MIN_QUALITY, MIN_SUCCESS_RATE, aggregate_model, recommend_profiles, score_output,
)
from translation.benchmark.suite import SUITE_VERSION, BenchmarkCase, cases_for_mode
from translation.models import connection_scope, translate_once
from translation.models.transport import OperationCancelled
from translation.usage import BudgetExceeded, UsageTracker, use_tracker


ProgressCallback = Callable[[dict[str, Any]], None]
ErrorClassifier = Callable[[Exception], dict[str, Any]]


def run_benchmark(
    provider: str,
    models: list[str],
    mode: str = "standard",
    *,
    cancel_event: threading.Event | None = None,
    progress_callback: ProgressCallback | None = None,
    error_classifier: ErrorClassifier | None = None,
    budget: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cases, repetitions = cases_for_mode(mode)
    total = len(cases) * repetitions * len(models)
    completed = 0
    skipped = 0
    blocked: set[str] = set()
    per_model: dict[str, list[dict[str, Any]]] = {model: [] for model in models}
    started = time.perf_counter()
    timings = {model: 0.0 for model in models}
    metrics = {model: Counter() for model in models}
    tokens = {model: Counter() for model in models}
    quick = mode == "quick"

    def check_stop() -> None:
        if cancel_event and cancel_event.is_set():
            raise BenchmarkCancelled()

    def announce(count: int, case_id: str) -> None:
        check_stop()
        if progress_callback:
            progress_callback({
                "completed": completed + count, "skipped": skipped, "total": total,
                "model": model if case_id else "", "case_id": case_id,
            })
        check_stop()

    usage_tracker = UsageTracker(budget=budget, check_admission=check_stop)
    with use_tracker(usage_tracker), connection_scope():
        for repetition in range(repetitions):
            for group in ([(case,) for case in cases] if quick else [cases]):
                for model in models:
                    check_stop()
                    if model in blocked:
                        skipped += len(group)
                        continue
                    baseline = usage_tracker.counts()
                    begin = time.perf_counter()
                    if quick:
                        announce(0, group[0].case_id)
                        samples = [_run_sample(model, group[0], repetition, error_classifier)]
                    else:
                        samples, counts = measure_batches(
                            model, group, repetition, translate=translate_once, classify=error_classifier,
                            check_stop=check_stop, announce=announce,
                        )
                        metrics[model].update(counts)
                    check_stop()
                    timings[model] += time.perf_counter() - begin
                    tokens[model].update({key: value - baseline[key] for key, value in usage_tracker.counts().items()})
                    per_model[model].extend(samples)
                    if any(sample.get("reason_code") in STOP_MODEL_REASONS for sample in samples):
                        blocked.add(model)
                    completed += len(samples)
                    skipped += len(group) - len(samples)

    announce(0, "")
    results = []
    for model in models:
        samples = per_model[model]
        result = aggregate_model(
            model, samples, protocol=_protocol_for_model(model), wall_seconds=timings[model], usage=dict(tokens[model]),
        )
        result.update(metrics[model])
        result["skipped_samples"] = len(cases) * repetitions - len(samples)
        # Present the most recent actual issue, without counting skipped
        # samples as attempts or persisting a provider response.
        failed = next((item for item in reversed(samples) if item.get("reason_code")), None)
        if failed:
            for key in ("reason_code", "reason_label", "reason_detail", "http_status"):
                result[key] = failed.get(key)
        results.append(result)
    recommendations = recommend_profiles(results)
    return {
        "benchmark_version": SUITE_VERSION,
        "provider": provider,
        "models": models,
        "mode": mode,
        "batch_size": 1 if quick else BATCH_SIZE,
        "concurrency": 1 if quick or provider == "ollama" else 2,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "elapsed_seconds": round(time.perf_counter() - started, 3),
        "weights": {"quality": 0.65, "speed": 0.35, "reliability": "gate"},
        "reliability_gate": {
            "minimum_quality_score": MIN_QUALITY,
            "minimum_success_rate": MIN_SUCCESS_RATE,
            "minimum_acceptance_rate": MIN_ACCEPTANCE_RATE,
            "maximum_critical_failures": 0,
        },
        "score_method": "deterministic semantic concept coverage plus structural quality rules",
        "token_usage": usage_tracker.snapshot(),
        "completed": completed,
        "skipped": skipped,
        "results": results,
        "recommendations": recommendations,
    }


def _run_sample(
    model: str, case: BenchmarkCase, repetition: int, error_classifier: ErrorClassifier | None = None,
) -> dict[str, Any]:
    system_prompt = (
        "Translate this Japanese adult-game localization text faithfully into natural Simplified Chinese. "
        "All characters are adults. Do not omit, sanitize, summarize, or euphemize sexual meaning. "
        "Preserve every runtime token and line break exactly. Return only the translation."
        if case.adult
        else "Translate Japanese game-localization text into natural Simplified Chinese. Preserve meaning, tone, runtime tokens, numbers, and line breaks exactly. Return only the translation."
    )
    started = time.perf_counter()
    output = ""
    error = ""
    diagnosis = {}
    try:
        output = translate_once(
            model,
            case.source,
            system_prompt=system_prompt,
            timeout=60,
            options={"temperature": 0, "num_predict": 512},
            think=False,
        )
    except OperationCancelled:
        raise BenchmarkCancelled() from None
    except BudgetExceeded:
        raise
    except Exception as exc:
        diagnosis = error_classifier(exc) if error_classifier else {}
        error = diagnosis.get("reason_label") or "模型请求失败"
    elapsed = time.perf_counter() - started
    scored = score_output(case, output) if not error else {
        "score": 0.0,
        "concept_coverage": 0.0,
        "issues": [{"type": "request_error", "message": error}],
        "critical": True,
        "adult_supported": False,
    }
    return {
        "case_id": case.case_id,
        "category": case.category,
        "adult": case.adult,
        "repetition": repetition + 1,
        "source": case.source,
        "output": output[:500],
        "elapsed_seconds": round(elapsed, 4),
        "error": error,
        **diagnosis,
        **scored,
    }


def _protocol_for_model(model: str) -> str:
    if model.startswith("ollama:"):
        return "ollama"
    try:
        from translation.config import third_party_api_config
        from translation.models import api_client

        return api_client.model_protocol(third_party_api_config(), model.removeprefix("api:"))
    except Exception:
        return "unknown"


class BenchmarkCancelled(RuntimeError):
    pass


__all__ = ["BenchmarkCancelled", "run_benchmark"]
