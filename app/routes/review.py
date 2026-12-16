from __future__ import annotations

from bisect import bisect_left
from typing import Any, Mapping, MutableMapping

from fastapi import APIRouter, Body, HTTPException, Query
from app.schemas import ReviewBatchSaveRequest, ReviewSaveRequest
from app.services.review import (
    build_review_row,
    load_review_context,
    matching_review_rows,
    review_totals,
    save_review_edits,
)
from app.services.translation_tasks import TranslationTask


def create_router(
    *,
    tasks: MutableMapping[str, TranslationTask],
    ai_review_tasks: Mapping[str, Any] | None = None,
) -> APIRouter:
    router = APIRouter()

    @router.get("/api/review/list")
    def get_review_list(
        file_path: str = Query(...),
        offset: int = Query(0),
        limit: int = Query(20),
        filter: str = Query("all"),
        query: str = Query(""),
        scope: str = Query("both"),
    ):
        return _review_page(file_path, offset, limit, filter, query, scope)

    @router.post("/api/review/list")
    def get_selection_page(
        rows: list[int] = Body(...),
        file_path: str = Query(...),
        offset: int = Query(0),
        limit: int = Query(20),
        filter: str = Query("all"),
        query: str = Query(""),
        scope: str = Query("both"),
        selected_only: bool = Query(False),
    ):
        return _review_page(file_path, offset, limit, filter, query, scope, rows, selected_only)

    def _review_page(file_path, offset, limit, filter, query, scope, rows=None, selected_only=False):
        ctx = load_review_context(file_path)
        if ctx["total_rows"] == 0:
            raise HTTPException(status_code=404, detail="File has no data")
        limit = max(1, min(int(limit), 100))
        matched_rows = matching_review_rows(ctx, filter, query, scope)
        selection = {}
        if rows is not None:
            valid = sorted(set(rows).intersection(ctx["rows_by_filter"]["issues"]))
            selection = {"valid_selection": valid, "outside_selection": sorted(set(valid).difference(matched_rows))}
            if selected_only:
                matched_rows = valid
        offset = max(0, int(offset))
        if offset >= len(matched_rows):
            offset = (max(0, len(matched_rows) - 1) // limit) * limit
        page_rows = matched_rows[offset: offset + limit]
        return {
            "file_type": ctx["file_type"],
            "header": ctx["header"],
            "total_rows": ctx["total_rows"],
            "filter": filter,
            "query": query,
            "scope": scope,
            "offset": offset,
            "limit": limit,
            "matched_total": len(matched_rows),
            "retry_total": 0 if selected_only else len(ctx["retryable_rows"].intersection(matched_rows)),
            **selection,
            **review_totals(ctx),
            "items": [build_review_row(ctx, row) for row in page_rows],
        }

    @router.get("/api/review/jump")
    def jump_review_row(
        file_path: str = Query(...),
        row: int = Query(...),
        limit: int = Query(20),
        filter: str = Query("all"),
        query: str = Query(""),
        scope: str = Query("both"),
    ):
        ctx = load_review_context(file_path)
        if row < 0 or row >= ctx["total_rows"]:
            raise HTTPException(status_code=400, detail=f"请输入 1 到 {ctx['total_rows']} 之间的行号")
        limit = max(1, min(int(limit), 100))
        matched_rows = matching_review_rows(ctx, filter, query, scope)
        index = bisect_left(matched_rows, row)
        if index == len(matched_rows) or matched_rows[index] != row:
            all_rows = ctx["rows_by_filter"]["all"]
            position = bisect_left(all_rows, row)
            return {
                "found": False,
                "row": row,
                "filter": filter,
                "all_offset": (position // limit) * limit if position < len(all_rows) and all_rows[position] == row else None,
                "matched_total": len(matched_rows),
                "message": "这条记录在当前筛选范围外",
            }
        return {
            "found": True,
            "row": row,
            "filter": filter,
            "matched_total": len(matched_rows),
            "offset": (index // limit) * limit,
            "index": index,
        }

    @router.get("/api/review")
    def get_review_data(file_path: str = Query(...), row: int = Query(0)):
        ctx = load_review_context(file_path)
        if ctx["total_rows"] == 0:
            raise HTTPException(status_code=404, detail="File has no data")
        return build_review_row(ctx, row)

    @router.post("/api/review/save")
    def save_review_edit(req: ReviewSaveRequest):
        return save_review_edits(
            req.file_path,
            [{
                "row": req.row, "text": req.text, "action": req.action,
                "expected_original": req.expected_original, "expected_translation": req.expected_translation,
            }],
            tasks=tasks, ai_review_tasks=ai_review_tasks,
        )

    @router.post("/api/review/batch-save")
    def batch_save_review(req: ReviewBatchSaveRequest):
        return save_review_edits(
            req.file_path, req.edits, tasks=tasks, ai_review_tasks=ai_review_tasks, remember_batch=True,
        )

    @router.post("/api/review/batch-undo")
    def undo_batch_review(file_path: str = Body(...), batch_id: str = Body(..., min_length=1)):
        return save_review_edits(
            file_path, [], tasks=tasks, ai_review_tasks=ai_review_tasks, undo_id=batch_id,
        )

    @router.get("/api/review/stats")
    def get_review_stats(file_path: str = Query(...)):
        return dict(load_review_context(file_path)["stats"])

    return router


__all__ = ["create_router"]
