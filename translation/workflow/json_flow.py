from __future__ import annotations

from typing import Any, Callable, TYPE_CHECKING

import translation.checkpoint as checkpoint
from translation.analysis import build_mtool_composition_plan, build_mtool_neighbor_context_plan
from translation.batching.interruption import check_service, interrupted
from translation.checkpoint.live import current_rows
from translation.input import load_json_items
from translation.output import TranslationWriter
from translation.terminology.name_preflight import run_name_preflight
from translation.workflow.glossary_finalize import finalize_glossary_evidence
from translation.workflow.resume import plan_rows, resume_context


if TYPE_CHECKING:
    from translation.workflow.pipeline import TranslationPipeline


ProgressCallback = Callable[[dict[str, Any]], None]


def translate_json_workflow(
    pipeline: TranslationPipeline,
    file_path: str,
    output_path: str | None,
    progress_callback: ProgressCallback | None,
) -> list[tuple[Any, Any]]:
    items = load_json_items(file_path)
    # The parser returns immutable string pairs. Each translated row replaces
    # a pair in this list, so copying the full object graph adds no isolation.
    live = current_rows()
    if live is not None:
        live.initialize(items)
        translated_items = live
    else:
        translated_items = list(items)
    mtool = pipeline._is_mtool_json(items)
    total_targets = (
        len(items)
        if mtool
        else sum(1 for key, value in items if pipeline._json_source_text(key, value, mtool).strip())
    )
    batch_cfg = pipeline._batch_translation_config()
    pipeline._mtool_composition_plan = None
    pipeline._mtool_neighbor_context_plan = None
    if (
        mtool
        and not pipeline._uses_custom_translate_cell()
        and batch_cfg.get("enabled", True)
        and batch_cfg.get("mtool_composition_enabled", True)
    ):
        pipeline._mtool_composition_plan = build_mtool_composition_plan(
            items,
            context_max_chars=int(batch_cfg.get("mtool_context_max_chars", 1200)),
            context_max_per_item=int(batch_cfg.get("mtool_context_max_per_item", 2)),
        )
    if (
        mtool
        and not pipeline._uses_custom_translate_cell()
        and batch_cfg.get("mtool_neighbor_context_enabled", True)
    ):
        existing_context_indexes = (
            pipeline._mtool_composition_plan.contexts_by_child
            if pipeline._mtool_composition_plan is not None
            else ()
        )
        pipeline._mtool_neighbor_context_plan = build_mtool_neighbor_context_plan(
            items,
            excluded_child_indexes=existing_context_indexes,
            radius=int(batch_cfg.get("mtool_neighbor_context_radius", 2)),
            context_max_chars=int(batch_cfg.get("mtool_neighbor_context_max_chars", 120)),
            min_dialogue_items=int(
                batch_cfg.get("mtool_neighbor_context_min_dialogue_items", 3)
            ),
        )
    pipeline._resume_context = resume_context(pipeline, batch_cfg)
    initialized = checkpoint.init_checkpoint(
        file_path,
        total=total_targets,
        task_id=pipeline.task_id,
        model=pipeline.model,
        prompt_style=pipeline.prompt_style,
        translate_columns=[1],
        file_type="json",
        **pipeline._resume_context,
        share_model_configuration=True,
        prepare_run=lambda data: plan_rows(pipeline, translated_items, data, batch_cfg, preview=False),
    )
    # The initialized snapshot already includes the replayed progress journal.
    # MTool stores one translated value at column 0 for each source key.
    completed = {
        (idx, 0): entry for idx in range(len(items))
        if isinstance(entry := initialized["entries"].get(f"{idx}_0"), dict)
    } if initialized["entries"] else {}
    del initialized
    # Name verification may itself be billable. Limit it to the outstanding
    # text after reuse has been decided and checkpointed.
    if mtool and not pipeline._uses_custom_translate_cell():
        sources = [
            key for idx, (key, _value) in enumerate(items)
            if (idx, 0) not in completed or completed[idx, 0].get("pending_retranslation")
        ]
        seeded = pipeline.glossary.preseed_from_sources(sources) if sources else 0
        confirmed_names = []
        if sources and batch_cfg.get("name_preflight_enabled", True) and batch_cfg.get("api_model_routing_enabled"):
            verifier_model = next((
                str(model) for model in (
                    batch_cfg.get("api_fast_model"),
                    batch_cfg.get("api_quality_model"),
                )
                if model and str(model) != pipeline.model
            ), "")
            confirmed_names = run_name_preflight(
                sources=sources,
                glossary=pipeline.glossary,
                primary_model=pipeline.model,
                verifier_model=verifier_model,
                call_model=pipeline._batch_translate_call,
            )
        if seeded or confirmed_names:
            pipeline.glossary.save()
        if confirmed_names:
            # New names apply to pending text. Do not invalidate the rows
            # explicitly reused by the run that just confirmed them.
            version = pipeline.glossary.version()
            checkpoint.set_glossary_version(file_path, version, update_entries=True)
            pipeline._resume_context["glossary_version"] = version
            for entry in completed.values():
                if not entry.get("glossary_pending_sources"):
                    entry["glossary_version"] = version
    freeze_glossary = bool(batch_cfg.get("glossary_freeze_during_translation", True))
    if freeze_glossary:
        pipeline.glossary.freeze()
    pipeline._check_control_flags()
    check_service()
    target_path = output_path or pipeline._default_output_path(file_path)
    api_parallel = pipeline._uses_api_parallel_batches(batch_cfg)
    pipeline._writer = TranslationWriter(
        "json",
        translated_items,
        target_path,
        json_every=max(5, min(1000, len(items) // 100)),
        periodic_enabled=(
            not api_parallel
            or bool(batch_cfg.get("api_live_output_snapshots_enabled", False))
        ),
    )
    pipeline._writer.start()
    processed_targets = 0

    if mtool and not pipeline._uses_custom_translate_cell() and batch_cfg.get("enabled", True):
        try:
            return pipeline._translate_json_batched(
                file_path,
                translated_items,
                mtool,
                completed,
                target_path,
                total_targets,
                progress_callback,
            )
        finally:
            if freeze_glossary and pipeline.glossary.frozen:
                pipeline.glossary.thaw()

    try:
        for idx, (key, value) in enumerate(translated_items):
            pipeline._check_control_flags()
            source_text = pipeline._json_source_text(key, value, mtool)
            cp_entry = completed.get((idx, 0))
            manual = checkpoint.manual_review_matches(cp_entry, source_text)
            if not manual and not source_text.strip():
                if mtool:
                    translated_items[idx] = (key, source_text)
                    pipeline._save_or_buffer_progress(
                        file_path,
                        None,
                        row=idx,
                        col=0,
                        original=source_text,
                        translated=source_text,
                        status="preserved",
                        issues=[],
                        json_key=str(key),
                        mtool=mtool,
                        entry_classification="empty",
                    )
                    processed_targets += 1
                    pipeline._writer.mark_dirty()
                    pipeline._emit_progress(
                        progress_callback,
                        file_path,
                        idx,
                        0,
                        "preserved",
                        processed_targets,
                        total_targets,
                    )
                else:
                    pipeline._emit_progress(
                        progress_callback,
                        file_path,
                        idx,
                        0,
                        "skipped_empty",
                        processed_targets,
                        total_targets,
                    )
                continue

            if manual or pipeline._is_resumable_checkpoint_entry(cp_entry, source_text):
                translated = cp_entry.get("translated", source_text)
                deterministic = "" if manual or cp_entry.get("adopted_translation") else pipeline._deterministic_translation(source_text)
                if (
                    not pipeline._uses_custom_translate_cell()
                    and deterministic
                    and (deterministic != translated or cp_entry.get("issues"))
                ):
                    translated = deterministic
                    pipeline._save_or_buffer_progress(
                        file_path,
                        None,
                        row=idx,
                        col=0,
                        original=source_text,
                        translated=translated,
                        status=pipeline._status_for_output(source_text, translated),
                        issues=[],
                        json_key=str(key),
                        mtool=mtool,
                    )
                translated_items[idx] = (key, translated)
                processed_targets += 1
                pipeline._writer.mark_dirty()
                pipeline._emit_progress(
                    progress_callback,
                    file_path,
                    idx,
                    0,
                    "resumed",
                    processed_targets,
                    total_targets,
                    original_text=source_text,
                    translated_text=translated,
                )
                continue

            pipeline._emit_progress(
                progress_callback,
                file_path,
                idx,
                0,
                "translating",
                processed_targets,
                total_targets,
                original_text=source_text,
            )
            if pipeline._uses_custom_translate_cell():
                translated = pipeline.translate_cell(source_text, idx, 0)
                status = pipeline._status_for_output(source_text, translated)
                issues: list[dict[str, Any]] = []
            else:
                translated, status, issues = pipeline._translate_cell_with_meta(
                    source_text,
                    idx,
                    0,
                    file_path,
                    preserve_source_layout=mtool,
                )
            translated_items[idx] = (key, translated)
            pipeline._save_or_buffer_progress(
                file_path,
                None,
                row=idx,
                col=0,
                original=source_text,
                translated=translated,
                status=status,
                issues=issues,
                json_key=str(key),
                mtool=mtool,
            )
            confirmed_terms = pipeline.glossary.auto_extract(source_text, translated)
            if confirmed_terms:
                pipeline._apply_confirmed_terms_to_outputs(file_path, confirmed_terms)
                pipeline.glossary.save()
            pipeline._writer.mark_dirty()

            processed_targets += 1
            pipeline._emit_progress(
                progress_callback,
                file_path,
                idx,
                0,
                pipeline._progress_status(status),
                processed_targets,
                total_targets,
                original_text=source_text,
                translated_text=translated,
            )
    finally:
        try:
            if freeze_glossary:
                pipeline.glossary.thaw()
            if not interrupted() and not pipeline._cancel_event.is_set():
                finalize_glossary_evidence(pipeline, file_path, {}, translated_items)
            checkpoint.set_glossary_version(
                file_path, pipeline.glossary.version(), update_entries=True,
                token_usage=pipeline._update_token_usage(),
            )
        finally:
            if pipeline._writer:
                pipeline._writer.stop()

    pipeline._writer.ensure_published()
    return translated_items


__all__ = ["translate_json_workflow"]
