from __future__ import annotations

import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping, MutableMapping

from app.services.files import translated_path
from app.services.model_status import public_model_statuses
from app.services.models import available_models
from app.services.review import load_review_context, matching_review_rows
from app.services.review_delivery import check_delivery, is_device_model, project_model, review_delivery
from app.services.runtime_profiles import QUALITY_FAST_MODEL, QUALITY_PRIMARY_MODEL, canonical_model_id
from app.services.task_coordinator import TaskCoordinator, default_task_coordinator
from translation import checkpoint
from translation.classification import has_explicit_adult_content
from translation.review.ai import (
    AI_REVIEW_ACTIVE_STATUSES,
    AIReviewCancelled,
    AIReviewModels,
    begin_ai_review_session,
    build_deterministic_reclassification_records,
    estimate_review_usage,
    get_ai_review_session,
    load_ai_review_store,
    rollback_ai_review_session,
    retry_model_items,
    run_ai_review,
    update_ai_review_session_status,
)
from translation.usage import UsageTracker, use_tracker
from translation.review.retry import LOCAL_REPAIR_MODEL
from translation.review.sample import sample_rows
from translation.review.examples import ExampleIndex, related_translation_examples as _related_translation_examples
from translation.terminology import Glossary
from translation.models.transport import OperationCancelled, RequestCancellation, cancellation_scope, connection_scope
from translation.models.router import connection_changed


TranslateFunc = Callable[[str, str, str, dict[str, Any] | None], str]


class AIReviewTask:
    def __init__(
        self,
        *,
        task_id: str,
        file_path: str,
        items: list[dict[str, Any]],
        models: AIReviewModels,
        auto_apply: bool = True,
        auto_retry: bool = True,
        quick_retry: bool = False,
        translator: TranslateFunc | None = None,
        reclassification_records: list[dict[str, Any]] | None = None,
        budget: dict | None = None,
    ):
        self.task_id = task_id
        self.file_path = os.path.abspath(file_path)
        self.items = list(items)
        self.models = models
        self.auto_apply = bool(auto_apply)
        self.auto_retry = bool(auto_retry)
        self.quick_retry = quick_retry
        self.translator = translator
        self.reclassification_records = [dict(record) for record in reclassification_records or []]
        self.status = "idle"
        self.phase = "preparing"
        self.current = 0
        reclassified_rows = {int(record["row"]) for record in self.reclassification_records}
        self.total = len(self.reclassification_records) + sum(
            int(item.get("row", -1)) not in reclassified_rows for item in items
        )
        self.percentage = 0.0
        self.error = ""
        self.counts = {
            "fixed": 0,
            "confirmed": 0,
            "reclassified": 0,
            "unresolved": 0,
            "conflict": 0,
            "applied": 0,
        }
        self.token_usage: dict[str, Any] = {}
        self._usage_tracker = UsageTracker(budget=budget)
        self.sampled = any(item.get("sample_reasons") for item in self.items)
        self.started_at = 0.0
        self.finished_at = 0.0
        self.updated_at = 0.0
        self._cancel_event = threading.Event()
        self._cancellation = RequestCancellation()
        self._thread: threading.Thread | None = None
        self._lock = threading.RLock()
        self._persisted_phase = ""
        self.retry_rounds = 0
        self.no_progress_rounds = 0
        self.rolled_back = False

    def start(self) -> None:
        with self._lock:
            if self.status in AI_REVIEW_ACTIVE_STATUSES and self._thread:
                return
            self.status = "preparing"
            self.phase = "preparing"
            self.started_at = time.time()
            self.updated_at = self.started_at
            begin_ai_review_session(
                task_id=self.task_id,
                file_path=self.file_path,
                models=self.models,
                items=self.items,
                auto_apply=self.auto_apply,
                auto_retry=self.auto_retry,
                quick_retry=self.quick_retry,
                reclassification_records=self.reclassification_records,
            )
            self._persisted_phase = "preparing"
            self._thread = threading.Thread(target=self._run, daemon=True, name=f"ai-review-{self.task_id}")
            self._thread.start()

    def cancel(self) -> None:
        with self._lock:
            if self.status in {"preparing", "reviewing", "verifying"}:
                self._cancel_event.set()
                self._cancellation.cancel()
                self.status = "stopping"
                self.phase = "stopping"
                self.updated_at = time.time()

    def progress(self) -> dict[str, Any]:
        with self._lock:
            live_usage = self._usage_tracker.snapshot()
            now = self.finished_at or time.time()
            elapsed = max(0.0, now - self.started_at) if self.started_at else 0.0
            rate = self.current / elapsed if elapsed > 0 else 0.0
            remaining = max(0, self.total - self.current)
            return {
                "task_id": self.task_id,
                "file_path": self.file_path,
                "status": self.status,
                "phase": self.phase,
                "current": self.current,
                "total": self.total,
                "percentage": self.percentage,
                "elapsed_seconds": round(elapsed, 1),
                "eta_seconds": round(remaining / rate, 1) if rate > 0 and self.status in AI_REVIEW_ACTIVE_STATUSES else None,
                "models": self.models.as_dict(),
                "counts": dict(self.counts),
                "auto_retry": self.auto_retry,
                "quick_retry": self.quick_retry,
                "sampled": self.sampled,
                "retry_rounds": self.retry_rounds,
                "no_progress_rounds": self.no_progress_rounds,
                "token_usage": dict(self.token_usage or live_usage),
                "error": self.error,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "updated_at": self.updated_at,
                "can_resume": self.status in {"cancelled", "error"} and bool(self.items),
                "rolled_back": self.rolled_back,
                "can_rollback": self.status == "completed" and not self.rolled_back and int(self.counts.get("applied", 0)) > 0,
            }

    def _update(self, payload: dict[str, Any]) -> None:
        persist_status = ""
        with self._lock:
            if self._cancel_event.is_set() and payload.get("status") in {"applying", "finalizing"}:
                raise AIReviewCancelled()
            self.status = str(payload.get("status") or self.status)
            self.phase = str(payload.get("phase") or self.phase)
            self.current = max(0, int(payload.get("current", self.current) or 0))
            self.total = max(0, int(payload.get("total", self.total) or 0))
            self.percentage = min(99.9, (self.current / self.total * 100.0) if self.total else 0.0)
            self.updated_at = time.time()
            self.retry_rounds = max(0, int(payload.get("retry_rounds", self.retry_rounds) or 0))
            self.no_progress_rounds = max(0, int(payload.get("no_progress_rounds", self.no_progress_rounds) or 0))
            if self._cancel_event.is_set():
                self.status = self.phase = "stopping"
            if self.phase != self._persisted_phase:
                self._persisted_phase = self.phase
                persist_status = self.phase
        if persist_status:
            update_ai_review_session_status(self.file_path, self.task_id, persist_status)

    def _run(self) -> None:
        # Keep both usage accounting and provider sessions local to this task.
        # ``run_ai_review`` fans out to worker threads; its copied context then
        # carries the same tracker and transport scope into each model call.
        with use_tracker(self._usage_tracker), connection_scope():
            self._run_scoped()

    def _run_scoped(self) -> None:
        status, error = "completed", ""
        try:
            with cancellation_scope(self._cancellation):
                result = run_ai_review(
                    task_id=self.task_id,
                    file_path=self.file_path,
                    items=self.items,
                    models=self.models,
                    output_path=translated_path(self.file_path),
                    progress=self._update,
                    cancelled=self._cancel_event.is_set,
                    translator=self.translator,
                    auto_apply=self.auto_apply,
                    auto_retry=self.auto_retry,
                    quick_retry=self.quick_retry,
                    reclassification_records=self.reclassification_records,
                )
            from app.services.review import invalidate_review_cache

            invalidate_review_cache(self.file_path)
            with self._lock:
                self.counts = dict(result.get("counts", self.counts))
                self.retry_rounds = int(result.get("retry_rounds", self.retry_rounds) or 0)
                self.no_progress_rounds = int(result.get("no_progress_rounds", self.no_progress_rounds) or 0)
                self.total = int(result.get("total", self.total) or 0)
                self.current = self.total
                self.percentage = 100.0
        except (AIReviewCancelled, OperationCancelled):
            status = "cancelled"
        except Exception as exc:
            status, error = "error", str(exc)
        # Publish a terminal task only after its last disk write. A fast resume
        # or undo can then never lose its own session change to this thread.
        usage = self._usage_tracker.snapshot()
        try:
            update_ai_review_session_status(
                self.file_path, self.task_id, status, error=error, token_usage=usage,
            )
        except OSError:
            if status != "completed":
                error = (error + " 进度保存失败，请检查磁盘空间。").strip()
                status = "error"
        finally:
            with self._lock:
                self.status = self.phase = status
                self.error = error
                self.finished_at = self.updated_at = time.time()
                self.token_usage = usage


def build_ai_review_items(
    file_path: str,
    *,
    scope: str,
    rows: list[int] | None = None,
    filter_name: str = "issues",
    query: str = "",
    search_scope: str = "both",
    quick_retry: bool = False,
) -> list[dict[str, Any]]:
    ctx = load_review_context(file_path)
    requested_rows: list[int]
    sample: dict[int, list[str]] = {}
    if scope == "sample":
        sample = sample_rows(
            (row, ctx["source_texts"][row]) for row in ctx["rows_by_filter"]["translated"]
            if not ctx["columns_by_row"][row][0].get("manual_action")
            and not (ctx["columns_by_row"][row][0].get("ai_review") or {}).get("sampled")
            and ctx["columns_by_row"][row][0].get("entry_classification") != "composed_multiline"
        )
        requested_rows = list(sample)
    elif scope == "required":
        requested_rows = list(matching_review_rows(ctx, "required"))
    elif scope == "all":
        requested_rows = list(matching_review_rows(ctx, "issues"))
    elif scope == "filter":
        if filter_name not in ctx["rows_by_filter"]:
            raise ValueError("筛选条件已失效，请重新选择")
        requested_rows = list(matching_review_rows(ctx, filter_name, query, search_scope))
    elif scope == "selected":
        requested_rows = list(dict.fromkeys(int(row) for row in rows or []))
    else:
        raise ValueError(f"Unsupported AI review scope: {scope}")

    items: list[dict[str, Any]] = []
    examples = None
    for row in requested_rows:
        if row < 0 or row >= ctx["total_rows"]:
            raise ValueError(f"AI review row out of range: {row}")
        columns = ctx["columns_by_row"][row]
        if not columns:
            continue
        column = columns[0]
        if scope != "sample" and column.get("status") not in {"review_required", "translated_needs_review"}:
            continue
        if column.get("derived_review"):
            continue
        source = str(column.get("original", ""))
        if checkpoint.manual_review_matches(ctx["cp_entries"].get(f"{row}_0"), source):
            continue
        if quick_retry and scope != "selected" and column["status"] != "review_required":
            continue
        issues = list(column.get("violations", []) or [])
        if not issues and column.get("review_reasons"):
            issues = [
                {"type": str(reason), "message": str(reason)}
                for reason in column.get("review_reasons", [])
            ]
        neighbors = []
        for neighbor_row in (() if quick_retry else range(max(0, row - 2), min(ctx["total_rows"], row + 3))):
            if neighbor_row == row:
                continue
            neighbors.append({
                "row": neighbor_row,
                "position": "before" if neighbor_row < row else "after",
                "original": ctx["source_texts"][neighbor_row],
                "translated": ctx["translated_texts"][neighbor_row],
            })
        if not quick_retry and examples is None and len(requested_rows) > 1:
            examples = ExampleIndex(ctx["source_texts"], ctx["translated_texts"])
        related = [] if quick_retry else _related_translation_examples(
            row,
            source,
            ctx["source_texts"],
            ctx["translated_texts"], index=examples,
        )
        items.append({
            "row": row,
            "sample_reasons": sample.get(row, []),
            "source": source,
            "current": str(column.get("translated", "")),
            "status": str(column.get("status", "translated_needs_review")),
            "issues": issues,
            "issue_types": sorted({str(issue.get("type", "")) for issue in issues if isinstance(issue, dict)}),
            "neighbors": neighbors,
            "related": related,
            "entry_classification": str(column.get("entry_classification", "")),
            "model_identifier": str(column.get("model_identifier", "")),
            "sensitive": has_explicit_adult_content(source) or any(
                has_explicit_adult_content(str(neighbor.get("original", "")))
                for neighbor in neighbors + related
            ),
        })
    return items


def build_reclassification_records(file_path: str, *, rows: list[int] | None = None) -> list[dict[str, Any]]:
    ctx = load_review_context(file_path)
    glossary = Glossary(file_path=checkpoint.get_glossary_path(file_path))
    return build_deterministic_reclassification_records(
        ctx["source_texts"], ctx["translated_texts"], ctx["cp_entries"],
        glossary=glossary, rows=rows,
    )


def _scoped_reclassification_records(
    file_path: str, *, scope: str, rows: list[int] | None,
    filter_name: str, query: str, search_scope: str,
) -> list[dict[str, Any]]:
    ctx = load_review_context(file_path)
    if scope == "selected":
        allowed = list(dict.fromkeys(rows or []))
    elif scope == "filter":
        allowed = list(matching_review_rows(ctx, filter_name, query, search_scope))
    else:
        allowed = list(matching_review_rows(ctx, "required" if scope == "required" else "issues"))
    return build_reclassification_records(file_path, rows=allowed)


def _review_plan(
    *, file_path: str, scope: str, rows: list[int] | None, filter_name: str,
    review_model: str | None, verifier_model: str | None, sensitive_model: str | None,
    query: str = "", search_scope: str = "both", quick_retry: bool = False,
) -> tuple[list[dict], list[dict], list[dict], AIReviewModels, dict]:
    if not Path(translated_path(file_path)).is_file():
        raise FileNotFoundError("译文尚未生成，请先完成翻译或导入")
    ctx = load_review_context(file_path)
    items = build_ai_review_items(
        file_path, scope=scope, rows=rows, filter_name=filter_name,
        query=query, search_scope=search_scope, quick_retry=quick_retry,
    )
    records = [] if quick_retry or scope == "sample" else _scoped_reclassification_records(
        file_path, scope=scope, rows=rows, filter_name=filter_name, query=query, search_scope=search_scope,
    )
    corrected = {int(record["row"]) for record in records}
    model_items = [item for item in items if item["row"] not in corrected]
    if quick_retry:
        models = _retry_models(review_model)
        model_items = [] if models.review == LOCAL_REPAIR_MODEL else retry_model_items(file_path, model_items)
        if not model_items:
            models = _retry_models(LOCAL_REPAIR_MODEL)
    elif model_items:
        models = resolve_ai_review_models(
            review_model=review_model, verifier_model=verifier_model, sensitive_model=sensitive_model,
            needs_sensitive=any(item.get("sensitive") for item in model_items),
            original_model=project_model(ctx),
        )
    else:
        models = AIReviewModels(*(["deterministic:classification"] * 4))
    if model_items and not quick_retry and all(item["sensitive"] for item in model_items):
        models = AIReviewModels(models.sensitive, models.sensitive_verifier, models.sensitive, models.sensitive_verifier)
    if ctx["signature"] != load_review_context(file_path)["signature"]:
        raise RuntimeError("准备期间项目已更新，请重新选择")
    delivery = review_delivery(file_path, ctx, model_items, models.as_dict(), quick_retry)
    return items, records, model_items, models, delivery


def ai_review_preflight(
    *, file_path: str, scope: str, rows: list[int] | None, filter_name: str,
    review_model: str | None, verifier_model: str | None, sensitive_model: str | None,
    query: str = "", search_scope: str = "both", quick_retry: bool = False,
) -> dict[str, Any]:
    items, reclassification_records, model_items, models, delivery = _review_plan(
        file_path=file_path, scope=scope, rows=rows, filter_name=filter_name,
        review_model=review_model, verifier_model=verifier_model, sensitive_model=sensitive_model,
        query=query, search_scope=search_scope, quick_retry=quick_retry,
    )
    estimate = estimate_review_usage(model_items, quick_retry=quick_retry)
    return {
        **delivery,
        "ok": bool(items or reclassification_records),
        "scope": scope,
        "counts": {
            "total": len(items) if quick_retry else len(model_items) + len(reclassification_records),
            "requested": len(items),
            "model_entries": len(model_items),
            "system_corrections": len(reclassification_records),
            "local_only": bool(quick_retry and not model_items),
            "required": sum(item.get("status") == "review_required" for item in items),
            "advisory": sum(item.get("status") == "translated_needs_review" for item in items),
            "sensitive": sum(bool(item.get("sensitive")) for item in model_items),
        },
        "models": models.as_dict(),
        **estimate,
    }


def resolve_ai_review_models(
    *,
    review_model: str | None,
    verifier_model: str | None,
    sensitive_model: str | None,
    needs_sensitive: bool,
    original_model: str | None = None,
) -> AIReviewModels:
    enabled = {
        canonical_model_id(str(item.get("name") or ""))
        for item in available_models()
        if item.get("enabled", True) and str(item.get("name") or "")
    }
    statuses = public_model_statuses()
    basic = [model for model in enabled if _tested_available(statuses, model, "basic")]
    adult = [model for model in basic if _tested_available(statuses, model, "adult")]
    if not basic:
        raise ValueError("请在设置中测试一个已启用的模型，或直接使用快速重试")

    if original_model is not None:
        # The desktop keeps review on the original model, including the
        # verification pass. Additional paid models require an explicit opt-in.
        automatic = not review_model or review_model == "auto"
        if automatic and original_model and is_device_model(original_model):
            basic = [m for m in basic if is_device_model(m)]
            if not basic:
                raise ValueError("项目使用本机模型，请先测试本机模型或在检查选项中明确选择其他服务")
        preferred = original_model or next((m for m in sorted(basic) if is_device_model(m)), "")
        review = _resolve_requested_model(review_model, basic, preferred=preferred, label="review")
        all_basic = [m for m in enabled if _tested_available(statuses, m, "basic")]
        verifier = _resolve_requested_model(verifier_model, all_basic, preferred=review, label="verifier")
        sensitive = review  # Do not select an unused third model.
        if needs_sensitive:
            if sensitive_model in (None, "", "auto"):
                candidates = [m for m in adult if is_device_model(m)] if is_device_model(review) else adult
                if not candidates:
                    raise ValueError("请先测试项目模型的成人内容兼容性，或在检查选项中明确选择已测试的模型")
                sensitive = _choose_model(candidates, preferred=review)
            else:
                sensitive = _resolve_requested_model(sensitive_model, adult, preferred=review, label="sensitive review")
        return AIReviewModels(review, verifier, sensitive, verifier if needs_sensitive and verifier in adult else sensitive)

    review = _resolve_requested_model(review_model, basic, preferred=QUALITY_PRIMARY_MODEL, label="review")
    verifier = _resolve_requested_model(
        verifier_model,
        basic,
        preferred=QUALITY_FAST_MODEL if review == QUALITY_PRIMARY_MODEL else QUALITY_PRIMARY_MODEL,
        label="verifier",
        avoid=review,
    )
    if needs_sensitive and not adult:
        raise ValueError("请先在模型选项中测试成人内容兼容性，或直接使用快速重试")
    sensitive = _resolve_requested_model(
        sensitive_model,
        adult or [review],
        preferred=QUALITY_FAST_MODEL,
        label="sensitive review",
    )
    sensitive_verifier = _choose_model(
        adult or [sensitive],
        preferred=verifier if verifier in adult else QUALITY_FAST_MODEL,
        avoid=sensitive,
    )
    return AIReviewModels(review, verifier, sensitive, sensitive_verifier)


def _retry_models(model: str | None) -> AIReviewModels:
    if model == LOCAL_REPAIR_MODEL:
        return AIReviewModels(model, "", model, "")
    selected = canonical_model_id(model)
    enabled = {
        canonical_model_id(item.get("name")) for item in available_models()
        if item.get("enabled", True)
    }
    if not selected or selected not in enabled:
        raise ValueError("请先选择已启用的重试模型，或在设置中刷新模型目录")
    # No implicit switch to a different provider or a second, paid verifier.
    return AIReviewModels(selected, "", selected, "")


def start_ai_review_task(
    registry: MutableMapping[str, AIReviewTask],
    *,
    file_path: str,
    scope: str,
    rows: list[int] | None,
    filter_name: str,
    review_model: str | None,
    verifier_model: str | None,
    sensitive_model: str | None,
    auto_apply: bool,
    auto_retry: bool = True,
    translator: TranslateFunc | None = None,
    translation_tasks: Mapping[str, Any] | None = None,
    coordinator: TaskCoordinator | None = None,
    query: str = "",
    search_scope: str = "both",
    quick_retry: bool = False,
    delivery_id: str | None = None,
    allow_extra: bool = False,
    require_delivery: bool = False,
    budget: dict | None = None,
) -> AIReviewTask:
    items, reclassification_records, _, models, delivery = _review_plan(
        file_path=file_path, scope=scope, rows=rows, filter_name=filter_name,
        review_model=review_model, verifier_model=verifier_model, sensitive_model=sensitive_model,
        query=query, search_scope=search_scope, quick_retry=quick_retry,
    )
    if require_delivery:
        check_delivery(delivery, delivery_id=delivery_id, allow_extra=allow_extra)
    if not items and not reclassification_records:
        raise ValueError("所选范围里没有可重试的条目，已跳过人工编辑" if quick_retry else "当前范围没有待检查的条目")
    if scope == "sample":
        auto_apply = auto_retry = False
    task = AIReviewTask(
        task_id=uuid.uuid4().hex[:12],
        file_path=file_path,
        items=items,
        models=models,
        auto_apply=auto_apply,
        auto_retry=auto_retry,
        quick_retry=quick_retry,
        translator=translator,
        reclassification_records=reclassification_records,
        budget=budget,
    )
    return _start_registered(task, registry, translation_tasks, coordinator)


def _start_registered(
    task: AIReviewTask, registry: MutableMapping[str, AIReviewTask],
    translation_tasks: Mapping[str, Any] | None, coordinator: TaskCoordinator | None,
) -> AIReviewTask:
    coordinator = coordinator or default_task_coordinator()
    with coordinator.admission(
        file_path=task.file_path, translation_tasks=translation_tasks, ai_review_tasks=registry, kind="ai_review",
    ):
        previous = registry.get(task.task_id)
        task.status = "preparing"
        registry[task.task_id] = task
    try:
        task.start()
    except Exception as exc:
        # A failed session write must never leave the project locked as active.
        with coordinator.file_operation(task.file_path):
            if registry.get(task.task_id) is task:
                if previous is None:
                    registry.pop(task.task_id, None)
                else:
                    registry[task.task_id] = previous
        raise RuntimeError("复核任务启动失败，请检查项目文件与可用磁盘空间") from exc
    return task


def active_ai_review_for_file(
    registry: Mapping[str, AIReviewTask],
    file_path: str,
) -> AIReviewTask | None:
    absolute = os.path.normcase(os.path.abspath(file_path))
    matches = [
        task for task in registry.values()
        if os.path.normcase(os.path.abspath(task.file_path)) == absolute
        and task.status in AI_REVIEW_ACTIVE_STATUSES | {"stopping"}
    ]
    return max(matches, key=lambda task: task.started_at, default=None)


def latest_ai_review_for_file(
    registry: Mapping[str, AIReviewTask],
    file_path: str,
) -> AIReviewTask | None:
    absolute = os.path.normcase(os.path.abspath(file_path))
    matches = [
        task for task in registry.values()
        if os.path.normcase(os.path.abspath(task.file_path)) == absolute
    ]
    return max(matches, key=lambda task: task.started_at, default=None)


def persisted_ai_review_progress(file_path: str) -> dict[str, Any] | None:
    store = load_ai_review_store(file_path)
    sessions = [session for session in store.get("sessions", []) if isinstance(session, dict)]
    if not sessions:
        return None
    session = sessions[-1]
    request = session.get("request", {}) or {}
    items = request.get("items", []) or []
    records = session.get("records", []) or []
    counts = {
        "fixed": 0,
        "confirmed": 0,
        "reclassified": 0,
        "unresolved": 0,
        "conflict": 0,
        "applied": int(session.get("applied", 0) or 0),
    }
    for record in records:
        if not isinstance(record, dict):
            continue
        result = str(record.get("result", "unresolved"))
        if result in counts and result != "applied":
            counts[result] += 1
    stored_status = str(session.get("status", ""))
    interrupted = stored_status in AI_REVIEW_ACTIVE_STATUSES | {"stopping"}
    status = "interrupted" if interrupted else "completed" if stored_status == "candidate_ready" else stored_status or "idle"
    total = max(len(items), len(records))
    current = total if status == "completed" else min(total, len((session.get("work") or {}).get("primary", {})))
    if session.get("rolled_back_at"):
        counts["applied"] = max(0, counts["applied"] - int(session.get("rollback_restored") or 0))
    counts["local"] = sum(
        1 for record in records if record.get("applied") and record.get("review_model") == LOCAL_REPAIR_MODEL
    )
    return {
        "task_id": str(session.get("task_id", "")),
        "file_path": os.path.abspath(file_path),
        "status": status,
        "phase": status,
        "current": current,
        "total": total,
        "percentage": (current / total * 100.0) if total else 0.0,
        "elapsed_seconds": 0.0,
        "eta_seconds": None,
        "models": dict(session.get("models", {}) or {}),
        "counts": counts,
        "token_usage": dict(session.get("token_usage", {}) or {}),
        "error": str(session.get("error", "")),
        "started_at": session.get("started_at", ""),
        "finished_at": session.get("finished_at", ""),
        "updated_at": session.get("updated_at", ""),
        "can_resume": (interrupted or status in {"cancelled", "error"}) and bool(items),
        "rolled_back": bool(session.get("rolled_back_at")),
        "can_rollback": counts["applied"] > 0 and not session.get("rolled_back_at"),
        "auto_retry": bool(request.get("auto_retry", True)),
        "quick_retry": bool(request.get("quick_retry")),
        "sampled": bool(request.get("sampled")) or any(item.get("sample_reasons") for item in items),
        "retry_rounds": int((session.get("retry") or {}).get("rounds", 0) or 0),
        "no_progress_rounds": int((session.get("retry") or {}).get("no_progress_rounds", 0) or 0),
    }


def resume_ai_review_task(
    registry: MutableMapping[str, AIReviewTask],
    *,
    file_path: str,
    task_id: str,
    translator: TranslateFunc | None = None,
    translation_tasks: Mapping[str, Any] | None = None,
    coordinator: TaskCoordinator | None = None,
    budget: dict | None = None,
) -> AIReviewTask:
    session = get_ai_review_session(file_path, task_id)
    if not session:
        raise ValueError(f"AI review session not found: {task_id}")
    if session.get("status") in {"completed", "candidate_ready"} or session.get("rolled_back_at"):
        raise ValueError("任务已结束，请从当前列表选择要重试的条目")
    request = session.get("request", {}) or {}
    items = request.get("items", []) or []
    model_data = session.get("models", {}) or {}
    if not items or not model_data:
        raise ValueError("AI review session does not contain a resumable request snapshot")
    quick_retry = bool(request.get("quick_retry"))
    saved_connections = request.get("connections") or {}
    if any(connection_changed(model, saved_connections.get(model, {})) for model in model_data.values() if model):
        raise ValueError("连接已切换。请恢复原服务后继续，或从当前列表选择新模型重试。")
    ctx = load_review_context(file_path)
    items = [item for item in items if _retry_snapshot_matches(item, ctx)]
    if not items:
        raise ValueError("待检查条目已发生变化，请从当前列表重新选择")
    if quick_retry:
        _retry_models(model_data.get("review"))
    elif translator is None:
        for model in set(model_data.values()):
            if model and not model.startswith("deterministic:"):
                _retry_models(model)
    task = AIReviewTask(
        task_id=task_id,
        file_path=file_path,
        items=list(items),
        models=AIReviewModels(
            str(model_data.get("review", "")),
            str(model_data.get("verifier", "")),
            str(model_data.get("sensitive", "")),
            str(model_data.get("sensitive_verifier", "")),
        ),
        auto_apply=bool(request.get("auto_apply", True)),
        auto_retry=bool(request.get("auto_retry", True)),
        quick_retry=quick_retry,
        translator=translator,
        reclassification_records=[] if quick_retry else list(request.get("reclassification_records") or []),
        budget=budget,
    )
    return _start_registered(task, registry, translation_tasks, coordinator)


def _retry_snapshot_matches(item: dict[str, Any], ctx: dict[str, Any]) -> bool:
    row = int(item["row"])
    if not 0 <= row < ctx["total_rows"]:
        return False
    columns = ctx["columns_by_row"][row]
    if not columns:
        return False
    column = columns[0]
    return (
        column.get("status") in ({"translated"} if item.get("sample_reasons") else {"review_required", "translated_needs_review"})
        and not column.get("derived_review")
        and item["source"] == column.get("original")
        and item["current"] == column.get("translated")
        and not checkpoint.manual_review_matches(ctx["cp_entries"].get(f"{row}_0"), item["source"])
    )


def rollback_ai_review_task(task: AIReviewTask) -> dict[str, Any]:
    if task.status != "completed":
        raise RuntimeError("Only a completed AI review task can be rolled back")
    result = rollback_ai_review_session(task.file_path, task.task_id, translated_path(task.file_path))
    from app.services.review import invalidate_review_cache

    invalidate_review_cache(task.file_path)
    task.rolled_back = True
    if result.get("restored"):
        task.counts["applied"] = max(0, int(task.counts.get("applied", 0)) - int(result["restored"]))
    return result


def translation_task_is_active(tasks: Mapping[str, Any], file_path: str) -> bool:
    absolute = os.path.normcase(os.path.abspath(file_path))
    return any(
        os.path.normcase(os.path.abspath(str(getattr(task, "file_path", "")))) == absolute
        and str(getattr(task, "status", "")) in {"starting", "running", "paused", "stopping", "finalizing"}
        for task in tasks.values()
    )


def _tested_available(statuses: dict[str, Any], model: str, kind: str) -> bool:
    record = (statuses.get(model) or {}).get(kind) or {}
    return record.get("status") == "available" and not record.get("stale", False)


def _resolve_requested_model(
    requested: str | None,
    eligible: list[str],
    *,
    preferred: str,
    label: str,
    avoid: str = "",
) -> str:
    value = str(requested or "").strip()
    if value and value != "auto":
        canonical = canonical_model_id(value)
        if canonical not in eligible:
            raise ValueError(f"Selected {label} model is not enabled and currently tested: {canonical}")
        return canonical
    return _choose_model(eligible, preferred=preferred, avoid=avoid)


def _choose_model(eligible: list[str], *, preferred: str, avoid: str = "") -> str:
    if preferred in eligible and preferred != avoid:
        return preferred
    different = sorted(model for model in eligible if model != avoid)
    if different:
        return different[0]
    return sorted(eligible)[0]


__all__ = [
    "AIReviewTask",
    "active_ai_review_for_file",
    "ai_review_preflight",
    "build_ai_review_items",
    "build_reclassification_records",
    "latest_ai_review_for_file",
    "persisted_ai_review_progress",
    "resume_ai_review_task",
    "resolve_ai_review_models",
    "rollback_ai_review_task",
    "start_ai_review_task",
    "translation_task_is_active",
]
