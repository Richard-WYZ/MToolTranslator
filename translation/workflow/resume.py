from __future__ import annotations

from collections import Counter
from typing import Any, TYPE_CHECKING

import translation.checkpoint as checkpoint
from translation.analysis import (
    COMPOSITION_VERSION,
    NEIGHBOR_CONTEXT_VERSION,
    build_mtool_composition_plan,
)
from translation.batching import (
    build_batch_system_prompt,
    build_line_batch_system_prompt,
    build_parent_batch_system_prompt,
)
from translation.classification import (
    CLASSIFICATION_VERSION,
    SENSITIVITY_CLASSIFIER_VERSION,
    looks_like_short_label,
)
from translation.config import (
    system_prompts,
    think_setting,
)
from translation.input import load_json_items
from translation.models import model_configuration
from translation.protection import (
    PROTECTED_RESTORATION_VERSION,
    SYMBOL_PROTECTION_VERSION,
)
from translation.quality import QUALITY_RULES_VERSION, quality_prompt_rules
from translation.quality.retry import RETRY_POLICY_VERSION
from translation.terminology.candidate_policy import CANDIDATE_POLICY_VERSION
from translation.terminology.name_preflight import NAME_PREFLIGHT_VERSION
from translation.checkpoint.context import SCHEDULING_KEYS, same_translation_settings
from translation.checkpoint.live import LiveRows
from translation.workflow.translation_adapter import fallback_models_for_pipeline


if TYPE_CHECKING:
    from translation.workflow.pipeline import TranslationPipeline


def resume_context(pipeline: TranslationPipeline, batch_cfg: dict[str, Any]) -> dict[str, Any]:
    resume_model_configuration = checkpoint.build_resume_model_configuration(
        model_configuration(pipeline.model),
        batch_cfg,
        think=think_setting(),
        fallback_models=fallback_models_for_pipeline(pipeline),
    )
    prompt_version = checkpoint.build_prompt_version({
        "prompt_style": pipeline.prompt_style,
        "active_system_prompt": pipeline.system_prompt,
        "configured_system_prompts": system_prompts(),
        "batch_json_prompt": build_batch_system_prompt(
            compact=bool(batch_cfg.get("compact_json_protocol", False))
        ),
        "batch_json_context_prompt": build_batch_system_prompt(
            compact=bool(batch_cfg.get("compact_json_protocol", False)),
            include_context=True,
        ),
        "batch_json_review_prompt": build_batch_system_prompt(
            compact=bool(batch_cfg.get("compact_json_protocol", False)),
            include_review=True,
            include_context=True,
        ),
        "batch_line_prompt": build_line_batch_system_prompt(),
        "batch_parent_prompt": build_parent_batch_system_prompt(),
        "quality_rules": quality_prompt_rules(),
        "quality_rules_version": QUALITY_RULES_VERSION,
        "retry_policy_version": RETRY_POLICY_VERSION,
        "classification_version": CLASSIFICATION_VERSION,
        "candidate_policy_version": CANDIDATE_POLICY_VERSION,
        "name_preflight_version": NAME_PREFLIGHT_VERSION,
        "sensitivity_classifier_version": SENSITIVITY_CLASSIFIER_VERSION,
        "protected_restoration_version": PROTECTED_RESTORATION_VERSION,
        "symbol_protection_version": SYMBOL_PROTECTION_VERSION,
        "mtool_composition_version": COMPOSITION_VERSION,
        "mtool_neighbor_context_version": NEIGHBOR_CONTEXT_VERSION,
    })
    return {
        "translation_direction": "ja-Hans",
        "prompt_version": prompt_version,
        "glossary_version": pipeline.glossary.version(),
        "model_configuration": resume_model_configuration,
    }


def _usable(entry: dict[str, Any]) -> bool:
    return bool(
        (entry.get("status") in {"translated", "translated_needs_review", "preserved"}
         or entry.get("retained_previous"))
        and str(entry.get("translated", "")).strip()
    )


def _reuse(
    entry: dict[str, Any], source: str, mode: str, context: dict[str, Any], matches: dict[int, bool],
) -> bool:
    if not entry or entry.get("pending_retranslation") or mode == "retranslate":
        return False
    if any(
        issue.get("type") in {"api_quota_exhausted", "api_batch_transport_error"}
        for issue in entry.get("issues", []) if isinstance(issue, dict)
    ):
        # Earlier builds counted rows skipped on quota exhaustion as complete.
        return False
    if mode == "remaining":
        return _usable(entry) and not entry.get("retained_previous")
    previous = entry.get("model_configuration")
    if previous is not context["model_configuration"]:
        # The checkpoint loader interns the root configuration. Compare its
        # potentially large protocol maps once even if the result is negative.
        signature = id(previous)
        if signature not in matches:
            matches[signature] = same_translation_settings(previous, context["model_configuration"])
        if not matches[signature]:
            return False
        context = {**context, "model_configuration": previous}
    return checkpoint.is_resumable_entry(entry, source=source, **context)


def plan_rows(
    pipeline: TranslationPipeline, items: list[tuple[str, str]], data: dict[str, Any],
    batch_cfg: dict[str, Any], *, preview: bool, analysis: dict[str, Any] | None = None,
) -> dict[str, int]:
    """Make the exact reuse decision in both the UI estimate and the worker.

    A previous translation is usable for display even when it needs updating.
    Mark that work durably before the first request, so cancellation and
    restarting cannot turn old successes into progress for a new run.
    """
    classes: Counter[str] = Counter()
    matches: dict[int, bool] = {}
    mode = batch_cfg.get("resume_mode", "auto")
    if mode not in {"auto", "remaining", "retranslate"}:
        raise ValueError("未知续译方式")
    context = pipeline._resume_context
    entries = data["entries"]
    plan = pipeline._mtool_composition_plan
    counts = dict(total=len(items), reusable=0, manual=0, local=0, model_bound=0, retranslate=0)
    if not preview:
        data["resume_schema"] = 1
        data["scheduling"] = {key: batch_cfg[key] for key in SCHEDULING_KEYS if key in batch_cfg}
        for key in list(entries):
            index = str(key).removesuffix("_0")
            if (not isinstance(entries[key], dict) or not index.isdecimal() or len(index) > 12
                    or int(index) >= len(items) or key != f"{int(index)}_0"):
                del entries[key]

    for row, (source, _value) in enumerate(items):
        key = f"{row}_0"
        entry = entries.get(key) or {}
        if entry and (entry.get("original") != source or not isinstance(entry.get("translated"), str)):
            if not preview:
                entries.pop(key, None)
            entry = {}
        manual = checkpoint.manual_review_matches(entry, source)
        composed = plan is not None and plan.is_composed_parent(row)
        if (composed and entry.get("status") == "preserved"
                and entry.get("entry_classification") != "composed_multiline"):
            # The composer deliberately leaves independent preserved text
            # alone. Let the collector account for it on this run as well.
            if not preview:
                plan.entries.pop(row, None)
            composed = False
        reuse = manual or _reuse(entry, source, mode, context, matches)
        # Preserve independent, explicitly inherited translations. Generated
        # parents still follow their children when individual rows change.
        inherited = bool(
            reuse and not manual and (mode == "remaining" or entry.get("adopted_translation"))
            and entry.get("entry_classification") != "composed_multiline"
        )
        if inherited and composed and not preview:
            plan.entries.pop(row, None)
        if reuse and (manual or inherited or not composed):
            counts["reusable"] += 1
            counts["manual"] += int(manual)
            if analysis is not None and source.strip():
                classes["reusable"] += 1
            if not preview:
                entry.pop("pending_retranslation", None)
                if inherited:
                    entry.update(context, adopted_translation=True)
        else:
            if preview:
                if not source.strip() or composed or pipeline._deterministic_translation(source):
                    counts["local"] += 1
                    if analysis is not None and source.strip():
                        classes["composed" if composed else "deterministic"] += 1
                else:
                    counts["model_bound"] += 1
                    if analysis is not None:
                        group = "short" if looks_like_short_label(source) else "medium" if len(source) <= 120 else "long"
                        classes[group + "_model"] += 1
                    counts["retranslate"] += int(_usable(entry))
            elif entry:
                # Keep the original model identifier, but avoid repeating a
                # stale provider catalog on every pending entry.
                entry.update(pending_retranslation=True, model_configuration=context["model_configuration"])
                entry.pop("adopted_translation", None)
        if not preview and entry:
            items[row] = (source, entry["translated"])
            if isinstance(items, LiveRows) and _usable(entry):
                items.previous[row] = entry["translated"]
    if analysis is not None:
        analysis.update(total_items=len(items), nonempty=sum(classes.values()), classes=dict(classes))
    counts["pending"] = len(items) - counts["reusable"]
    return counts


def preview_rows(
    pipeline: TranslationPipeline, file_path: str, mode: str | None,
    checkpoint_data: dict[str, Any] | None, analysis: dict[str, Any] | None,
) -> dict[str, int]:
    """Estimate first-pass work locally. No name inference, API call or checkpoint write."""
    items = load_json_items(file_path)
    cfg = pipeline._batch_translation_config()
    if mode is not None:
        cfg["resume_mode"] = mode
    if cfg.get("enabled", True) and cfg.get("mtool_composition_enabled", True):
        pipeline._mtool_composition_plan = build_mtool_composition_plan(
            items, context_max_chars=0, context_max_per_item=0,
        )
    pipeline._resume_context = resume_context(pipeline, cfg)
    if checkpoint_data is None:
        checkpoint_data = checkpoint.load_checkpoint(file_path, share_model_configuration=True)
    return plan_rows(pipeline, items, checkpoint_data, cfg, preview=True, analysis=analysis)
