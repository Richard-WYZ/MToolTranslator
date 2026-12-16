from __future__ import annotations

import os
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any, MutableMapping
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Response

from app.schemas import CleanupRequest, HistoryProjectNameRequest, RecoveryResumeRequest
from app.schemas.requests import ReconcileRequest, VersionRequest
from app.services import history
from app.services.files import (
    require_mtool_json_file,
    session_metadata_path,
    translated_path,
    translation_output_state,
    update_session_project_name,
)
from app.services.translation_task_service import saved_execution_profile, start_translation_task
from app.services.translation_tasks import BatchTranslationManager, TranslationTask
from app.services.task_coordinator import (
    AI_REVIEW_ACTIVE_STATUSES as _ACTIVE_AI_REVIEW_STATUSES,
    TRANSLATION_ACTIVE_STATUSES as _ACTIVE_TRANSLATION_STATUSES,
    TaskCoordinator, default_task_coordinator,
)
from common.files import is_path_inside
from translation import checkpoint
from translation.config import default_model
from translation.models.router import connection_changed


_HISTORY_CLEANUP_LOCK = threading.RLock()
_path_key = history.path_key


def _tasks_for_file(tasks: MutableMapping[str, TranslationTask], file_path: str) -> list[TranslationTask]:
    target = _path_key(file_path)
    return [task for task in tasks.values() if _path_key(task.file_path) == target]


def _wait_for_task_stop(task: Any, timeout: float = 5.0) -> bool:
    waiter = getattr(task, "wait_for_stop", None)
    if callable(waiter):
        return bool(waiter(timeout=timeout))
    thread = getattr(task, "_thread", None)
    if thread is not None:
        thread.join(timeout=max(0.0, timeout))
        if thread.is_alive():
            return False
    runtime = getattr(task, "runtime", None)
    writer_stopped = getattr(runtime, "writer_stopped", None)
    return bool(writer_stopped()) if callable(writer_stopped) else True


def _cleanup_task_for_request(
    req: CleanupRequest,
    tasks: MutableMapping[str, TranslationTask],
) -> TranslationTask | None:
    matching = _tasks_for_file(tasks, req.file_path)
    selected = tasks.get(req.task_id) if req.task_id else None
    if selected is not None and _path_key(selected.file_path) != _path_key(req.file_path):
        raise HTTPException(status_code=409, detail="Task does not belong to the requested file")
    if selected is not None and selected not in matching:
        matching.append(selected)
    return selected or (matching[-1] if matching else None)


def cleanup_translation_state(
    req: CleanupRequest,
    *,
    tasks: MutableMapping[str, TranslationTask],
    ai_review_tasks: MutableMapping[str, Any] | None = None,
    coordinator: TaskCoordinator | None = None,
):
    coordinator = coordinator or default_task_coordinator()
    if req.fast:
        try:
            reservation = coordinator.cleanup_reservation(req.file_path)
            reservation.__enter__()
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        try:
            if ai_review_tasks and coordinator.active_review(ai_review_tasks, req.file_path):
                raise HTTPException(status_code=409, detail="Stop AI review before cleaning translation state")
            task = _cleanup_task_for_request(req, tasks)
            if task and task.status in ("starting", "running", "paused", "stopping", "finalizing"):
                task.cancel()
                task.has_unexported_result = False
            return {"ok": True, "scheduled": False, "deleted": [], "skipped": [], "cancelled": bool(task)}
        finally:
            reservation.__exit__(None, None, None)

    try:
        reservation = coordinator.cleanup_reservation(req.file_path)
        reservation.__enter__()
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    try:
        return _cleanup_translation_state_unreserved(
            req,
            tasks=tasks,
            ai_review_tasks=ai_review_tasks,
            coordinator=coordinator,
        )
    finally:
        reservation.__exit__(None, None, None)


def _cleanup_translation_state_unreserved(
    req: CleanupRequest,
    *,
    tasks: MutableMapping[str, TranslationTask],
    ai_review_tasks: MutableMapping[str, Any] | None,
    coordinator: TaskCoordinator,
):
    task = _cleanup_task_for_request(req, tasks)
    if ai_review_tasks and coordinator.active_review(ai_review_tasks, req.file_path):
        raise HTTPException(status_code=409, detail="Stop AI review before cleaning translation state")
    deleted: list[str] = []
    skipped: list[str] = []

    matching_tasks = _tasks_for_file(tasks, req.file_path)
    if task is not None and task not in matching_tasks:
        matching_tasks.append(task)
    for candidate in matching_tasks:
        if candidate.status in ("starting", "running", "paused", "stopping", "finalizing"):
            candidate.cancel()
        if not _wait_for_task_stop(candidate, timeout=5):
            raise HTTPException(
                status_code=409,
                detail="Translation task is still stopping; temporary files were preserved",
            )
    output_path = translated_path(req.file_path)
    if os.path.exists(output_path):
        os.remove(output_path)
        deleted.append(output_path)
    else:
        skipped.append(output_path)
    from translation.review import review_report_path

    report_path = review_report_path(req.file_path, output_path)
    if os.path.exists(report_path):
        os.remove(report_path)
        deleted.append(report_path)
    else:
        skipped.append(report_path)
    deleted.extend(checkpoint.clear_checkpoint(req.file_path, include_glossary=True))
    from translation.review.ai import ai_review_store_path

    ai_review_path = ai_review_store_path(req.file_path)
    if os.path.exists(ai_review_path):
        os.remove(ai_review_path)
        deleted.append(ai_review_path)
    metadata_path = str(session_metadata_path(req.file_path))
    if os.path.exists(metadata_path):
        os.remove(metadata_path)
        deleted.append(metadata_path)
    if task:
        task.has_unexported_result = False
        task.status = "cancelled"
    return {"ok": True, "deleted": deleted, "skipped": skipped}


def _delete_history_session_unlocked(
    file_path: str,
    *,
    tasks: MutableMapping[str, TranslationTask],
    ai_review_tasks: MutableMapping[str, Any] | None = None,
    upload_dir: str | Path | None = None,
    purge_working_source: bool = False,
    coordinator: TaskCoordinator | None = None,
) -> dict[str, Any]:
    coordinator = coordinator or default_task_coordinator()
    try:
        reservation = coordinator.cleanup_reservation(file_path)
        reservation.__enter__()
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    try:
        return _delete_history_session_reserved(
            file_path,
            tasks=tasks,
            ai_review_tasks=ai_review_tasks,
            upload_dir=upload_dir,
            purge_working_source=purge_working_source,
        )
    finally:
        reservation.__exit__(None, None, None)


def _delete_history_session_reserved(
    file_path: str,
    *,
    tasks: MutableMapping[str, TranslationTask],
    ai_review_tasks: MutableMapping[str, Any] | None = None,
    upload_dir: str | Path | None = None,
    purge_working_source: bool = False,
) -> dict[str, Any]:
    absolute_path = _path_key(file_path)
    matching_tasks = [
        (task_id, task)
        for task_id, task in tasks.items()
        if _path_key(task.file_path) == absolute_path
    ]
    if any(task.status in _ACTIVE_TRANSLATION_STATUSES for _task_id, task in matching_tasks):
        raise HTTPException(status_code=409, detail="Stop the translation task before deleting its history")

    matching_ai_tasks = [
        (task_id, task)
        for task_id, task in (ai_review_tasks or {}).items()
        if _path_key(str(getattr(task, "file_path", ""))) == absolute_path
    ]
    if any(
        task.status in _ACTIVE_AI_REVIEW_STATUSES
        for _task_id, task in matching_ai_tasks
    ):
        raise HTTPException(status_code=409, detail="Stop AI review before deleting its history")

    if any(not _wait_for_task_stop(task, timeout=0) for _, task in matching_tasks + matching_ai_tasks):
        raise HTTPException(409, "任务仍在写盘，请稍后再操作")
    result = history.purge_history_files(file_path, upload_dir, purge_working_source=purge_working_source)
    for task_id, _task in matching_tasks:
        tasks.pop(task_id, None)
    for task_id, _task in matching_ai_tasks:
        (ai_review_tasks or {}).pop(task_id, None)

    from app.services.review import invalidate_review_cache

    invalidate_review_cache(file_path)

    return {
        **result,
        "removed_tasks": len(matching_tasks),
        "removed_ai_review_tasks": len(matching_ai_tasks),
    }


def delete_history_session(
    file_path: str,
    *,
    tasks: MutableMapping[str, TranslationTask],
    ai_review_tasks: MutableMapping[str, Any] | None = None,
    upload_dir: str | Path | None = None,
    purge_working_source: bool = False,
) -> dict[str, Any]:
    with _HISTORY_CLEANUP_LOCK:
        file_path = history.require_project(file_path, upload_dir, tasks, ai_tasks=ai_review_tasks, allow_trashed=True)
        result = _delete_history_session_unlocked(
            file_path,
            tasks=tasks,
            ai_review_tasks=ai_review_tasks,
            upload_dir=upload_dir,
            purge_working_source=purge_working_source,
        )
        return result


def create_router(
    *,
    tasks: MutableMapping[str, TranslationTask],
    batches: MutableMapping[str, BatchTranslationManager],
    ai_review_tasks: MutableMapping[str, Any] | None = None,
    upload_dir: str | Path | None = None,
) -> APIRouter:
    @asynccontextmanager
    async def lifespan(_app):
        try:
            yield
        finally:
            cancel_all_translation_activity()
            deadline = time.monotonic() + 8
            for task in (*list(tasks.values()), *list((ai_review_tasks or {}).values()), *list(batches.values())):
                if getattr(task, "_thread", None) and task._thread.is_alive():
                    _wait_for_task_stop(task, timeout=max(0, deadline - time.monotonic()))

    router = APIRouter(lifespan=lifespan)

    def cancel_all_translation_activity() -> int:
        cancelled = 0
        for registry, active in (
            (batches, _ACTIVE_TRANSLATION_STATUSES), (tasks, _ACTIVE_TRANSLATION_STATUSES),
            (ai_review_tasks or {}, _ACTIVE_AI_REVIEW_STATUSES),
        ):
            for task in list(registry.values()):
                cancel = getattr(task, "cancel", None)
                if task.status not in active or task.status == "stopping" or not callable(cancel):
                    continue
                cancel()
                cancelled += 1
        return cancelled

    def ensure_batch_idle(file_path: str) -> None:
        if _path_key(file_path) in history.active_batch_paths(batches):
            raise HTTPException(409, "批量翻译正在处理此项目，请等任务结束")

    def ensure_writers_idle(file_path: str) -> None:
        for task in _tasks_for_file(tasks, file_path) + _tasks_for_file(ai_review_tasks or {}, file_path):
            if (task.status in _ACTIVE_TRANSLATION_STATUSES | _ACTIVE_AI_REVIEW_STATUSES
                    or not _wait_for_task_stop(task, timeout=0)):
                raise HTTPException(409, "任务正在运行或写入，请稍后再操作")

    @contextmanager
    def idle_project(path: str, *, allow_trashed: bool = False):
        with _HISTORY_CLEANUP_LOCK:
            try:
                file_path = history.require_project(
                    path, upload_dir, tasks, ai_tasks=ai_review_tasks, allow_trashed=allow_trashed,
                )
                with default_task_coordinator().cleanup_reservation(file_path):
                    ensure_batch_idle(file_path)
                    ensure_writers_idle(file_path)
                    yield file_path
            except RuntimeError as exc:
                raise HTTPException(409, "项目正在保存，请稍后再操作") from exc
            except OSError as exc:
                raise HTTPException(500, "无法更新项目历史，请检查目录权限和可用空间") from exc

    def change_trash(req: HistoryProjectNameRequest, trashed: bool):
        with idle_project(req.file_path, allow_trashed=True) as file_path:
            if not trashed:
                history.restore_interrupted_purge(file_path, upload_dir)
            history.set_trashed(file_path, trashed)
        return {"ok": True, "file_path": file_path, "trashed": trashed}

    @router.post("/api/desktop/shutdown")
    def shutdown_desktop():
        """Signal cancellation now. The desktop owner drains the server after the window closes."""
        cancelled = cancel_all_translation_activity()
        return {"ok": True, "cancelled": cancelled}

    @router.get("/api/recovery/sessions")
    def get_recovery_sessions():
        sessions = history.list_projects(upload_dir, tasks, ai_review_tasks or {}, batches)["sessions"]
        return {"sessions": [row for row in sessions if row.get("recoverable")]}

    @router.get("/api/history/sessions")
    def get_history_sessions():
        return history.list_projects(upload_dir, tasks, ai_review_tasks or {}, batches)

    @router.post("/api/history/session/trash")
    def trash_history_project(req: HistoryProjectNameRequest):
        return change_trash(req, True)

    @router.get("/api/history/differences")
    def compare_versions(file_path: str, offset: int = Query(0, ge=0)):
        from app.services.versions import compare_output
        with idle_project(file_path) as path:
            history.require_internal_files(path, upload_dir)
            return compare_output(path, offset)

    @router.get("/api/history/matches")
    def suggest_previous_versions(file_path: str):
        from app.services.incremental import suggestions
        path = history.require_project(file_path, upload_dir, tasks)
        history.require_internal_files(path, upload_dir)
        return {"matches": suggestions(upload_dir, path) if upload_dir else []}

    def inherit_version(req: VersionRequest, *, apply: bool):
        from app.services.incremental import compare_or_inherit
        if not upload_dir:
            raise HTTPException(400, "请从项目历史选择程序管理的版本")
        try:
            with idle_project(req.file_path) as path, idle_project(req.previous_path) as previous:
                for project in (path, previous):
                    history.require_internal_files(project, upload_dir)
                return compare_or_inherit(path, previous, apply=apply, revision=req.revision)
        except (ValueError, TypeError, KeyError) as exc:
            raise HTTPException(409, "无法完整读取旧项目，请检查原文、译文和术语表") from exc

    @router.post("/api/history/compare")
    def compare_projects(req: VersionRequest):
        return inherit_version(req, apply=False)

    @router.post("/api/history/inherit")
    def inherit_project(req: VersionRequest):
        return inherit_version(req, apply=True)

    @router.post("/api/history/reconcile")
    def reconcile_versions(req: ReconcileRequest):
        from app.services.review import _project_lock
        from app.services.versions import reconcile_output
        if not upload_dir:
            raise HTTPException(400, "只能恢复程序管理的项目")
        with idle_project(req.file_path) as path, _project_lock(path):
            history.require_internal_files(path, upload_dir)
            return reconcile_output(path, req.choice, req.revision)

    @router.post("/api/history/session/restore")
    def restore_history_project(req: HistoryProjectNameRequest):
        return change_trash(req, False)

    @router.post("/api/history/session/clean-temporary")
    def clean_temporary(req: HistoryProjectNameRequest):
        with idle_project(req.file_path) as path:
            total = 0
            for copy in history.temporary_copies(path, upload_dir):
                size = copy.stat().st_size
                copy.unlink()
                total += size
            return {"ok": True, "freed": total}

    @router.put("/api/history/session/name")
    def rename_history_project(req: HistoryProjectNameRequest):
        if upload_dir and not is_path_inside(req.file_path, upload_dir):
            raise HTTPException(status_code=400, detail="Only internal translation sessions can be renamed")
        with _HISTORY_CLEANUP_LOCK:
            file_path = history.require_project(req.file_path, upload_dir, tasks)
            history.require_internal_files(file_path, upload_dir)
            return {"ok": True, **update_session_project_name(file_path, req.project_name)}

    @router.get("/api/desktop/exit-state")
    def get_desktop_exit_state():
        states: list[dict[str, Any]] = []
        for task in tasks.values():
            if task.status in _ACTIVE_TRANSLATION_STATUSES:
                states.append({
                    "task_id": task.task_id,
                    "file_path": task.file_path,
                    "status": task.status,
                    "kind": "translation",
                })
        for batch_id, batch in batches.items():
            if batch.status in _ACTIVE_TRANSLATION_STATUSES:
                states.append({"task_id": batch_id, "status": batch.status, "kind": "batch"})
        for task in (ai_review_tasks or {}).values():
            if task.status in _ACTIVE_AI_REVIEW_STATUSES:
                states.append({
                    "task_id": task.task_id,
                    "file_path": task.file_path,
                    "status": task.status,
                    "kind": "ai_review",
                })
        return {"requires_confirmation": bool(states), "states": states}

    @router.get("/api/history/session/backup")
    def backup_history(file_path: str = Query(...)):
        with idle_project(file_path) as source:
            data = history.backup_bytes(source, upload_dir)
        return Response(content=data, media_type="application/json", headers={
            "Content-Disposition": "attachment; filename*=UTF-8''" + quote(Path(source).name),
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
        })

    @router.post("/api/history/session/rebuild")
    def rebuild_history(req: HistoryProjectNameRequest):
        with idle_project(req.file_path) as source:
            history.rebuild_output(source, upload_dir)
        return {"ok": True, "file_path": source}

    @router.delete("/api/history/session")
    def delete_history(file_path: str = Query(...), trashed_only: bool = False):
        with _HISTORY_CLEANUP_LOCK:
            if trashed_only and not history.is_trashed(file_path):
                raise HTTPException(409, "项目已恢复或记录已变化，请刷新历史")
            ensure_batch_idle(file_path)
            return delete_history_session(
                file_path,
                tasks=tasks,
                ai_review_tasks=ai_review_tasks,
                upload_dir=upload_dir,
                purge_working_source=True,
            )

    @router.post("/api/history/clear")
    def clear_history():
        candidates = history.list_projects(upload_dir, tasks, ai_review_tasks or {}, batches)["sessions"]
        deleted_paths: list[str] = []
        skipped: list[dict[str, str]] = []
        failed: list[dict[str, str]] = []
        with _HISTORY_CLEANUP_LOCK:
            for item in candidates:
                file_path = item["file_path"]
                if item.get("import_only"):
                    continue
                try:
                    if history.is_trashed(file_path):
                        continue
                    ensure_batch_idle(file_path)
                    delete_history_session(
                        file_path,
                        tasks=tasks,
                        ai_review_tasks=ai_review_tasks,
                        upload_dir=upload_dir,
                        purge_working_source=True,
                    )
                    deleted_paths.append(file_path)
                except HTTPException as exc:
                    if exc.status_code == 409:
                        skipped.append({"file_path": file_path, "reason": str(exc.detail)})
                    else:
                        failed.append({"file_path": file_path, "reason": str(exc.detail)})
                except Exception as exc:
                    failed.append({"file_path": file_path, "reason": str(exc)})
        return {
            "ok": not failed,
            "deleted": len(deleted_paths),
            "skipped": len(skipped),
            "failed": len(failed),
            "deleted_paths": deleted_paths,
            "skipped_items": skipped,
            "failed_items": failed,
        }

    @router.post("/api/recovery/resume")
    def resume_recovery_session(req: RecoveryResumeRequest):
        with _HISTORY_CLEANUP_LOCK:
            return resume_known_project(req)

    def resume_known_project(req: RecoveryResumeRequest):
        req.file_path = history.require_project(req.file_path, upload_dir, tasks)
        ensure_batch_idle(req.file_path)
        if not os.path.isfile(req.file_path):
            raise HTTPException(409, "工作副本已丢失，断点已保留")
        if not Path(checkpoint.get_checkpoint_path(req.file_path)).is_file():
            raise HTTPException(404, "尚未生成断点，请打开项目开始翻译")
        try:
            cp = checkpoint.load_checkpoint(req.file_path, share_model_configuration=True)
        except (ValueError, TypeError, OSError, AttributeError, KeyError) as exc:
            raise HTTPException(409, "断点读取失败，项目文件已保留") from exc
        if not cp.get("entries") and not cp.get("stats", {}).get("total"):
            raise HTTPException(409, "断点没有可恢复的进度，请打开项目重新检查")
        if cp.get("model") == "incremental":
            raise HTTPException(409, "已继承旧译，请从翻译页选择本次使用的模型")
        if cp.get("model") == "imported":
            raise HTTPException(409, "这是已有译文的复核项目，请在原文与译文中继续")
        require_mtool_json_file(req.file_path)
        if ai_review_tasks:
            from app.services.ai_review_tasks import active_ai_review_for_file
            if active_ai_review_for_file(ai_review_tasks, req.file_path):
                raise HTTPException(status_code=409, detail="Cannot resume translation while AI review is active")
        model = req.model or cp.get("model") or default_model()
        if not req.model and connection_changed(model, cp.get("model_configuration") or {}):
            raise HTTPException(409, "连接已切换。请恢复原服务，或在翻译任务中明确选择新模型后继续。")
        profile_name = req.execution_profile
        profile_options = dict(req.profile_options or {})
        if not profile_name:
            profile_name, profile_options = saved_execution_profile(cp, model)
        return start_translation_task(
            tasks,
            file_path=req.file_path,
            model=model,
            provider=None,
            prompt_style=req.prompt_style or cp.get("prompt_style") or "professional",
            translate_columns=[1],
            execution_profile=profile_name,
            profile_options=profile_options,
            resume_mode="remaining" if req.resume_mode == "auto" and not cp.get("resume_schema") else req.resume_mode,
            budget=req.budget,
            ai_review_tasks=ai_review_tasks,
        )

    @router.get("/api/translation/dirty-state")
    def get_translation_dirty_state(file_path: str | None = Query(None)):
        states = []
        for task in tasks.values():
            if file_path and os.path.abspath(task.file_path) != os.path.abspath(file_path):
                continue
            output_path = translated_path(task.file_path)
            output_state = translation_output_state(task.file_path)
            dirty = (
                task.status in ("running", "paused", "stopping", "finalizing")
                or task.has_unexported_result
                or output_state["dirty"]
            )
            if dirty:
                states.append({
                    "task_id": task.task_id,
                    "file_path": task.file_path,
                    "status": task.status,
                    "translated_path": output_path,
                    "has_unexported_result": task.has_unexported_result or os.path.exists(output_path),
                })
        for task in (ai_review_tasks or {}).values():
            if file_path and os.path.abspath(task.file_path) != os.path.abspath(file_path):
                continue
            if task.status in {"preparing", "reviewing", "verifying", "applying", "finalizing", "stopping"}:
                states.append({
                    "task_id": task.task_id,
                    "file_path": task.file_path,
                    "status": task.status,
                    "kind": "ai_review",
                    "has_unexported_result": True,
                })
        return {"dirty": bool(states), "states": states}

    @router.post("/api/translation/cleanup")
    def cleanup_translation(req: CleanupRequest):
        req.file_path = history.require_project(req.file_path, upload_dir, tasks)
        ensure_batch_idle(req.file_path)
        history.require_internal_files(req.file_path, upload_dir)
        if ai_review_tasks:
            from app.services.ai_review_tasks import active_ai_review_for_file
            active = active_ai_review_for_file(ai_review_tasks, req.file_path)
            if active:
                raise HTTPException(status_code=409, detail="Stop AI review before cleaning translation state")
        return cleanup_translation_state(req, tasks=tasks, ai_review_tasks=ai_review_tasks)

    return router


__all__ = ["cleanup_translation_state", "create_router", "delete_history_session"]
