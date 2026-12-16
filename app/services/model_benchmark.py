from __future__ import annotations

import threading
import time
import uuid
from functools import partial
from typing import Any, MutableMapping

from fastapi import HTTPException

from app.services.model_operations import OperationCancelled, cancel_operation, operation_commit, operation_scope
from app.services.model_diagnostics import analyze_error, diagnose_test
from app.services.settings import ACTIVE_TASK_STATES, public_settings, set_default_model_setting
from translation.benchmark.runner import BenchmarkCancelled, run_benchmark as run_samples
from translation.benchmark.suite import cases_for_mode
from translation.benchmark.store import apply_strategy, load_benchmark, save_benchmark
from translation.config import disabled_models
from translation.models.router import configured_non_text_outputs
from translation.usage import BudgetExceeded, normalize_budget


BENCHMARK_ACTIVE_STATES = {"starting", "running", "stopping"}
run_benchmark = partial(run_samples, error_classifier=analyze_error)


class ModelBenchmarkTask:
    def __init__(self, provider: str, models: list[str], mode: str, *, task_id: str | None = None,
                 budget: dict[str, Any] | None = None):
        self.budget = normalize_budget(budget)
        self.task_id = task_id or uuid.uuid4().hex
        self.provider = provider
        self.models = list(models)
        self.mode = mode
        self.status = "idle"
        self.completed = 0
        self.skipped = 0
        cases, repetitions = cases_for_mode(mode)
        self.total = len(cases) * repetitions * len(models)
        self.current_model = ""
        self.current_case = ""
        self.error = ""
        self.result: dict[str, Any] | None = None
        self.started_at = 0.0
        self.finished_at = 0.0
        self.updated_at = 0.0
        self._cancel_event = threading.Event()
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        with self._lock:
            self.status = "starting"
            self.started_at = self.updated_at = time.time()
            self._thread = threading.Thread(target=self._run, daemon=True, name=f"model-benchmark-{self.task_id}")
            self._thread.start()

    def cancel(self) -> None:
        with self._lock:
            if self.status not in {"starting", "running"}:
                return
            self.status = "stopping"
            self.updated_at = time.time()
            self._cancel_event.set()
        cancel_operation(self.task_id)

    def progress(self) -> dict[str, Any]:
        with self._lock:
            elapsed = max(0.0, (self.finished_at or time.time()) - self.started_at) if self.started_at else 0.0
            return {
                "task_id": self.task_id,
                "status": self.status,
                "provider": self.provider,
                "models": list(self.models),
                "mode": self.mode,
                "completed": self.completed,
                "skipped": self.skipped,
                "total": self.total,
                "percentage": round((self.completed + self.skipped) / self.total * 100.0, 1) if self.total else 0.0,
                "current_model": self.current_model,
                "current_case": self.current_case,
                "elapsed_seconds": round(elapsed, 1),
                "error": self.error,
                "result": self.result,
            }

    def _update(self, progress: dict[str, Any]) -> None:
        with self._lock:
            if self._cancel_event.is_set():
                raise BenchmarkCancelled()
            self.status = "running"
            self.completed = int(progress.get("completed") or 0)
            self.skipped = int(progress.get("skipped") or 0)
            self.total = int(progress.get("total") or 0)
            self.current_model = str(progress.get("model") or "")
            self.current_case = str(progress.get("case_id") or "")
            self.updated_at = time.time()

    def _run(self) -> None:
        try:
            with operation_scope(self.task_id):
                with self._lock:
                    if self._cancel_event.is_set():
                        raise BenchmarkCancelled()
                    self.status = "running"
                result = run_benchmark(
                    self.provider,
                    self.models,
                    self.mode,
                    cancel_event=self._cancel_event,
                    progress_callback=self._update,
                    **({"budget": self.budget} if self.budget else {}),
                )
                # Only a complete run can replace the last saved recommendation.
                # A stop accepted during the last request also wins this check.
                with self._lock, operation_commit(terminal=True):
                    if self._cancel_event.is_set():
                        raise BenchmarkCancelled()
                    if not save_benchmark(result):
                        raise OSError("Unable to persist benchmark result")
                    self.result = result
                    self.status = "completed"
                    self.completed = self.total - self.skipped
        except BudgetExceeded as exc:
            with self._lock:
                self.status = "cancelled" if self._cancel_event.is_set() else "error"
                self.error = str(exc) if self.status == "error" else ""
        except (BenchmarkCancelled, OperationCancelled):
            with self._lock:
                self.status = "cancelled"
        except Exception as exc:
            with self._lock:
                self.status = "cancelled" if self._cancel_event.is_set() else "error"
                if self.status == "error":
                    self.error = "评测结果保存失败，请检查目录权限和磁盘空间" if isinstance(exc, OSError) else "评测执行失败，请检查连接后重试"
        finally:
            with self._lock:
                self.finished_at = self.updated_at = time.time()


_LOCK = threading.RLock()
_TASK: ModelBenchmarkTask | None = None


def benchmark_status() -> dict[str, Any]:
    with _LOCK:
        task = _TASK
    payload = task.progress() if task else {"status": "idle", "error": ""}
    if payload["status"] in BENCHMARK_ACTIVE_STATES:
        return payload
    stored = load_benchmark()
    result = stored.get("result")
    if isinstance(result, dict):
        # Early versions stored raw provider errors in sample data. Keep the
        # original report on disk and send only safe aggregates to the UI.
        rows = []
        for sample in result.get("results") or []:
            row = {k: v for k, v in sample.items() if k not in {"sample_results", "errors"}}
            if sample.get("errors") and not row.get("reason_code"):
                row.update(diagnose_test({"status": "error", "error_summary": sample["errors"][-1]}))
            rows.append(row)
        result = {**result, "results": rows} if "results" in result else result
    return {
        **payload,
        "result": result,
        "applied": stored.get("applied"),
    }


def benchmark_active() -> bool:
    with _LOCK:
        return bool(_TASK and _TASK.status in BENCHMARK_ACTIVE_STATES)


def start_benchmark(
    provider: str,
    models: list[str],
    mode: str,
    tasks: MutableMapping[str, Any],
    *,
    task_id: str | None = None,
    budget: dict[str, Any] | None = None,
) -> dict[str, Any]:
    global _TASK
    if any(getattr(task, "status", "") in ACTIVE_TASK_STATES for task in tasks.values()):
        raise HTTPException(status_code=409, detail="Stop active translation or review tasks before benchmarking")
    selected = list(dict.fromkeys(_canonical_model(provider, model) for model in models if str(model).strip()))
    if not selected:
        raise HTTPException(status_code=400, detail="Select at least one enabled model")
    _validate_enabled_models(provider, selected)
    with _LOCK:
        if _TASK and _TASK.status in BENCHMARK_ACTIVE_STATES:
            raise HTTPException(status_code=409, detail="A model benchmark is already active")
        try:
            task = ModelBenchmarkTask(provider, selected, mode, task_id=task_id, budget=budget)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        task.start()
        _TASK = task
        return _TASK.progress()


def cancel_benchmark(task_id: str | None = None) -> dict[str, Any]:
    with _LOCK:
        task = _TASK
    if task_id and (not task or task.task_id != task_id):
        # A queued start request may not have reached this process yet.
        cancel_operation(task_id)
        return {"task_id": task_id, "status": "cancelled", "completed": 0, "total": 0}
    if task_id and task and task.status not in BENCHMARK_ACTIVE_STATES:
        return task.progress()
    if not task or task.status not in BENCHMARK_ACTIVE_STATES:
        raise HTTPException(status_code=409, detail="No active model benchmark")
    task.cancel()
    return task.progress()


def apply_benchmark_strategy(strategy: str, tasks: MutableMapping[str, Any]) -> dict[str, Any]:
    with _LOCK:
        if _TASK and _TASK.status in BENCHMARK_ACTIVE_STATES:
            raise HTTPException(status_code=409, detail="Wait for the benchmark to finish")
    if any(getattr(task, "status", "") in ACTIVE_TASK_STATES for task in tasks.values()):
        raise HTTPException(status_code=409, detail="Stop active translation or review tasks before applying a benchmark")
    stored = load_benchmark().get("result")
    recommendations = stored.get("recommendations") if isinstance(stored, dict) else {}
    profile = (recommendations or {}).get("profiles", {}).get(strategy)
    if not isinstance(stored, dict) or stored.get("stale") or not isinstance(profile, dict):
        raise HTTPException(status_code=409, detail="Benchmark result is missing, stale, or has no such strategy")
    if (recommendations or {}).get("auto_applicable") is False:
        raise HTTPException(status_code=409, detail="No model passed the reliability gate")
    # A model may have been disabled since the last benchmark was run.
    provider = str(stored.get("provider") or "api")
    if provider != public_settings().get("provider", provider):
        raise HTTPException(status_code=409, detail="当前使用的服务已切换，请切回评测时的服务再应用")
    _validate_enabled_models(provider, list({str(value) for value in profile.values() if value}))
    settings = set_default_model_setting(str(profile["primary_model"]), tasks)
    try:
        apply_strategy(strategy)
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"ok": True, "strategy": strategy, "profile": profile, "settings": settings}


def _canonical_model(provider: str, model: str) -> str:
    rendered = str(model).strip()
    if ":" in rendered and not rendered.startswith(f"{provider}:"):
        raise HTTPException(status_code=400, detail=f"Model does not belong to {provider}: {rendered}")
    return rendered if rendered.startswith(f"{provider}:") else f"{provider}:{rendered}"


def _validate_enabled_models(provider: str, models: list[str]) -> None:
    settings = public_settings()
    disabled = set(disabled_models(provider))
    if provider == "api":
        api = settings.get("api") or {}
        configured = set(str(model) for model in api.get("models") or [])
        non_text = set(api.get("non_text_outputs") or {}) | set(configured_non_text_outputs(inspect_local=True))
        if any(model.removeprefix("api:") in non_text for model in models):
            raise HTTPException(400, "评测列表包含仅提供非文本输出的模型，请刷新目录后重选")
        invalid = [model for model in models if model.split(":", 1)[-1] not in configured]
    else:
        invalid = []
    invalid.extend(model for model in models if model.split(":", 1)[-1] in disabled)
    if invalid:
        raise HTTPException(status_code=400, detail=f"Models are not enabled in settings: {', '.join(sorted(set(invalid)))}")


__all__ = [
    "ModelBenchmarkTask",
    "apply_benchmark_strategy",
    "benchmark_active",
    "benchmark_status",
    "cancel_benchmark",
    "start_benchmark",
]
