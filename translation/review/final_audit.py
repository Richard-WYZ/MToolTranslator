from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import translation.checkpoint as checkpoint
from translation.classification import deterministic_translation, looks_like_short_label
from translation.pollution import translation_pollution_issues
from translation.quality import assess_model_output, new_issues, status_for_output, translation_issues
from translation.terminology import Glossary


# These issues describe the serialized output itself, so a terminal audit must
# replace stale pipeline-era findings even when an older checkpoint did not
# record which issue types came from a prior artifact audit. Operational
# diagnostics are intentionally excluded and remain available for telemetry.
RECOMPUTED_FINAL_ISSUE_TYPES = {
    "suspected_meta_response",
    "replacement_character_corruption",
    "short_fragment_repetition",
    "duplicated_clause",
    "reply_polarity",
    "ambiguous_plant_term",
    "duration_unit",
    "context_contamination",
    "contextual_term_pollution",
    "empty_translation",
    "english_residue",
    "glossary_pollution",
    "glossary_update_pending",
    "glossary_proper_name_pollution",
    "honorific_rendering_review",
    "identical_japanese_source",
    "internal_placeholder_leak",
    "length_expansion",
    "line_break_preservation",
    "marker_lost",
    "missing_output_key",
    "model_refusal",
    "numeric_preservation",
    "resource_identifier_preservation",
    "runtime_token_preservation",
    "short_label_expansion",
    "suspicious_artifact",
    "symbol_preservation",
    "term_placeholder_leak",
    "term_preservation",
    "unsupported_glossary_name",
    "unsupported_context_expansion",
    "unsupported_proper_name",
    "untranslated_japanese",
    "version_marker_lost",
}


def audit_translation(
    source_text: str,
    translated: str,
    glossary: Glossary | None = None,
    glossary_mappings: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Apply the same output checks to imported and locally generated translations."""
    artifact_issues = translation_issues(
        source_text,
        translated,
        short_label=looks_like_short_label(source_text),
    )
    artifact_issues.extend(new_issues(
        artifact_issues,
        translation_pollution_issues(
            source_text,
            translated,
            glossary_mappings=glossary_mappings or [],
        ),
    ))
    if translated != source_text and translated.strip():
        assessment = assess_model_output(translated, original=source_text)
        if assessment.issue_type in {"model_refusal", "suspected_meta_response"}:
            artifact_issues.extend(new_issues(artifact_issues, [{
                "type": assessment.issue_type, "message": assessment.message,
            }]))
    if glossary_mappings and glossary:
        missing_terms = glossary.missing_hits(
            source_text, translated, glossary.find_hits(source_text),
        )
        if missing_terms:
            artifact_issues.extend(new_issues(artifact_issues, [{
                "type": "term_preservation",
                "message": "Confirmed terms are absent: "
                + ", ".join(f"{item['source']}=>{item['target']}" for item in missing_terms[:8]),
            }]))
    return artifact_issues


def _inherited_findings(
    entry: dict[str, Any], entries: dict[str, Any], output: dict[str, Any],
) -> set[str]:
    """Do not report the same serialized error on a generated parent and its failing line."""
    inherited: set[str] = set()
    for issue in entry.get("issues") or []:
        if not isinstance(issue, dict) or issue.get("type") not in {
            "composed_dependency_review_required", "composed_dependency_needs_review",
        }:
            continue
        for row in issue.get("dependency_rows") or []:
            child = entries.get(f"{row}_0", {})
            source, translated = child.get("original"), child.get("translated")
            if (not source or output.get(source) != translated or not isinstance(translated, str)
                    or child.get("status") not in {"review_required", "translated_needs_review"}):
                continue
            inherited.update(
                item["type"] for item in audit_translation(source, translated)
                if item["type"] in {
                    "untranslated_japanese", "identical_japanese_source", "empty_translation",
                    "model_refusal", "suspected_meta_response", "english_residue",
                }
            )
    return inherited


def reconcile_final_artifact(
    file_path: str,
    output_path: str,
    *,
    audited_rows: set[int] | None = None,
) -> dict[str, Any]:
    """Re-audit the serialized artifact and persist only changed final states.

    Translation, composition, and AI review can all modify text after the first
    per-entry validation. This terminal pass makes the actual JSON artifact the
    source of truth for review status without re-translating any entry.
    """
    source_target = Path(file_path)
    output_target = Path(output_path)
    if not source_target.is_file() or not output_target.is_file():
        return {"performed": False, "reason": "source_or_output_missing"}

    source = _load_mapping(source_target)
    output = _load_mapping(output_target)
    source_keys = list(source)
    output_keys = list(output)
    data = checkpoint.load_checkpoint(file_path, share_model_configuration=True)
    entries = data.get("entries", {}) if isinstance(data.get("entries"), dict) else {}
    glossary = Glossary(file_path=checkpoint.get_glossary_path(file_path))
    glossary_mappings = [
        {"source": src, "target": tgt, "owner": owner, "type": typ}
        for src, tgt, owner, typ in glossary.iter_mappings()
    ]
    records: list[dict[str, Any]] = []

    # Review edits already validate the complete key order. Only the changed
    # leaves and their dependent parents need another linguistic audit.
    audit = range(len(source_keys)) if audited_rows is None else sorted(audited_rows)
    pending = 0
    for row in audit:
        source_key = source_keys[row]
        entry_key = f"{row}_0"
        entry = entries.get(entry_key, {})
        if not isinstance(entry, dict):
            entry = {}
        if entry.get("pending_retranslation") or (not entry and data.get("resume_schema")):
            # Missing records in a partial run have never been submitted.
            # Auditing their original/blank values would mark them completed.
            pending += 1
            continue
        source_text = str(source_key)
        translated = str(output[source_key]) if source_key in output else ""
        if (source_key in output and checkpoint.manual_review_matches(entry, source_text)
                and translated == entry.get("translated")):
            continue
        existing_status = checkpoint.normalize_status(
            str(entry.get("status", "")),
            entry.get("issues", []) if isinstance(entry.get("issues"), list) else [],
            translated=str(entry.get("translated", "")),
            original=str(entry.get("original", source_text)),
        )
        previous_artifact_issue_types = {
            str(issue_type)
            for issue_type in entry.get("final_artifact_issue_types", []) or []
        }
        existing_issues = [
            dict(issue)
            for issue in entry.get("issues", []) or []
            if isinstance(issue, dict)
            and str(issue.get("type", "")) not in (
                previous_artifact_issue_types | RECOMPUTED_FINAL_ISSUE_TYPES
            )
            and not (
                issue.get("type") == "uncertain_person_name"
                and str(issue.get("message", "")).rsplit(":", 1)[-1].strip() in glossary.terms
            )
        ]
        explicitly_preserved = (
            existing_status == "preserved"
            and source_key in output
            and translated == source_text
            and deterministic_translation(source_text, glossary=glossary) == source_text
        )
        artifact_issues: list[dict[str, Any]] = []
        if source_key not in output:
            artifact_issues.append({
                "type": "missing_output_key",
                "message": "The final artifact is missing an authoritative source key.",
            })
        elif not explicitly_preserved:
            artifact_issues = audit_translation(source_text, translated, glossary, glossary_mappings)
            if (artifact_issues and entry.get("entry_classification") == "composed_multiline"
                    and translated == entry.get("translated")):
                inherited = _inherited_findings(entry, entries, output)
                artifact_issues = [issue for issue in artifact_issues if issue["type"] not in inherited]

        issues = existing_issues + new_issues(existing_issues, artifact_issues)
        if any(issue.get("type") in {"composed_dependency_review_required", "retranslation_failed"} for issue in issues):
            status = "review_required"
        elif explicitly_preserved and not artifact_issues:
            status = "preserved"
        else:
            status = status_for_output(source_text, translated, issues)
        if (
            translated == str(entry.get("translated", ""))
            and status == existing_status
            and issues == (entry.get("issues") or [])
            and previous_artifact_issue_types == {
                str(issue.get("type", "translation_issue"))
                for issue in artifact_issues
            }
        ):
            continue
        records.append({
            "row": row,
            "col": 0,
            "original": source_text,
            "translated": translated,
            "status": status,
            "issues": issues,
            "json_key": source_text,
            "entry_classification": entry.get("entry_classification", ""),
            **{
                name: entry[name] for name in (
                    "composition_version", "dependencies", "dependency_fingerprint", "retained_previous", "ai_review_task_id",
                    "ai_review_decision", "ai_review_resolved_issues", "ai_review_rollback_task_id",
                )
                if name in entry and entry.get("translated") == translated
            },
            "batch_id": entry.get("batch_id", "final_artifact_audit"),
            "model_identifier": entry.get("model_identifier", data.get("model", "")),
            "model_configuration": entry.get("model_configuration", data.get("model_configuration", {})),
            "translation_direction": entry.get("translation_direction", data.get("translation_direction", "ja-Hans")),
            "prompt_version": entry.get("prompt_version", data.get("prompt_version", "default")),
            "glossary_version": entry.get("glossary_version", data.get("glossary_version", "0")),
            "retry_count": int(entry.get("retry_count", 0) or 0),
            "review_reasons": [
                str(issue.get("type", "translation_issue"))
                for issue in issues
            ],
            "final_artifact_issue_types": sorted({
                str(issue.get("type", "translation_issue"))
                for issue in artifact_issues
            }),
        })

    if records:
        checkpoint.save_progress_many(file_path, records)
    return {
        "performed": True,
        "source_entries": len(source_keys),
        "output_entries": len(output_keys),
        "audit_scope": "full" if audited_rows is None else "edited",
        "audited_rows": len(audit) - pending,
        "skipped_pending_rows": pending,
        "same_key_order": source_keys == output_keys,
        "missing_key_count": sum(key not in output for key in source_keys),
        "extra_key_count": sum(key not in source for key in output_keys),
        "reconciled_entry_count": len(records),
    }


def _load_mapping(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(payload, dict):
        raise ValueError(f"Expected a flat JSON object: {path}")
    return payload


__all__ = ["audit_translation", "RECOMPUTED_FINAL_ISSUE_TYPES", "reconcile_final_artifact"]
