from __future__ import annotations

from typing import Any, Callable, TYPE_CHECKING

import translation.checkpoint as checkpoint
from translation.batching.interruption import check_service, interrupted
from translation.batching import apply_batch_translation_results, default_batch_options
from translation.workflow.parallel_progress import finalize_parallel_run


if TYPE_CHECKING:
    from translation.workflow.pipeline import TranslationPipeline


ProgressCallback = Callable[[dict[str, Any]], None]


def translate_json_batched_workflow(
    pipeline: TranslationPipeline,
    file_path: str,
    translated_items: list[tuple[Any, Any]],
    mtool: bool,
    completed: dict[tuple[int, int], dict[str, Any]],
    target_path: str,
    total_targets: int,
    progress_callback: ProgressCallback | None,
) -> list[tuple[Any, Any]]:
    processed_targets = 0
    deferred_confirmed_terms: dict[tuple[str, str], dict[str, Any]] = {}
    batch_cfg = pipeline._batch_translation_config()
    batch_size = max(1, int(batch_cfg.get("json_batch_size", 40)))
    max_batch_chars = max(500, int(batch_cfg.get("max_batch_chars", 12000)))
    batch_options = default_batch_options(batch_cfg)
    configured_protocol = str(batch_cfg.get("protocol", "json")).lower()
    batch_protocol = pipeline._resolve_batch_protocol(
        configured_protocol,
        translated_items,
        mtool,
        completed,
    )
    if pipeline._uses_api_parallel_batches(batch_cfg):
        return pipeline._translate_json_batched_parallel(
            file_path,
            translated_items,
            mtool,
            completed,
            target_path,
            total_targets,
            progress_callback,
            batch_size,
            max_batch_chars,
            batch_options,
            configured_protocol,
            batch_protocol,
            batch_cfg,
        )

    collection_records: list[dict[str, Any]] = []
    progress_records: list[dict[str, Any]] = []
    try:
        idx = 0
        while idx < len(translated_items):
            pipeline._check_control_flags()
            candidates, next_idx, processed_targets = pipeline._collect_json_batch_window(
                translated_items,
                idx,
                mtool,
                completed,
                batch_size,
                max_batch_chars,
                file_path,
                total_targets,
                processed_targets,
                progress_callback,
                progress_records=collection_records,
            )
            # Local translation used to rewrite the entire checkpoint for
            # every deterministic row, even between two model requests.
            if collection_records:
                checkpoint.save_progress_many(file_path, collection_records)
                collection_records.clear()
            if not candidates:
                idx = next_idx
                continue
            for candidate in candidates:
                pipeline._emit_progress(
                    progress_callback,
                    file_path,
                    candidate["idx"],
                    0,
                    "translating",
                    processed_targets,
                    total_targets,
                    original_text=candidate["source"],
                )

            translated_payloads = pipeline._translate_json_candidates(
                candidates,
                file_path,
                batch_options,
                pipeline._resolve_candidate_batch_protocol(configured_protocol, batch_protocol, candidates),
            )

            if interrupted():
                candidates = [item for item in candidates if item["idx"] in translated_payloads]
            processed_targets, glossary_changed = apply_batch_translation_results(
                candidates=candidates,
                translated_payloads=translated_payloads,
                translated_items=translated_items,
                processed_targets=processed_targets,
                total_targets=total_targets,
                progress_callback=progress_callback,
                file_path=file_path,
                mtool=mtool,
                progress_records=progress_records,
                glossary=pipeline.glossary,
                mark_dirty=pipeline._writer.mark_dirty,
                emit_progress=pipeline._emit_progress,
                progress_status=pipeline._progress_status,
                apply_confirmed_terms_to_outputs=lambda _file_path, terms: deferred_confirmed_terms.update({
                    (str(term.get("source", "")), str(term.get("target", ""))): term
                    for term in terms
                }),
            )

            checkpoint.save_progress_many(file_path, progress_records)
            progress_records.clear()
            check_service()
            if glossary_changed:
                pipeline.glossary.save()
            idx = next_idx
    finally:
        finalize_parallel_run(
            pipeline, file_path=file_path, translated_items=translated_items,
            processed_targets=processed_targets, total_targets=total_targets,
            progress_callback=progress_callback, collection_records=collection_records,
            result_records=progress_records, deferred_confirmed_terms=deferred_confirmed_terms,
        )

    pipeline._writer.ensure_published()
    return translated_items


__all__ = ["translate_json_batched_workflow"]
