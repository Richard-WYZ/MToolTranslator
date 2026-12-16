from __future__ import annotations

from collections import Counter
from statistics import mean
from typing import Any

from translation.benchmark.suite import BenchmarkCase
from translation.quality.refusal import assess_model_output
from translation.quality.rules import translation_issues
from translation.quality.status import HARD_REVIEW_ISSUE_TYPES


MIN_QUALITY = 70.0
MIN_SUCCESS_RATE = 0.95
MIN_ACCEPTANCE_RATE = 0.90


ISSUE_PENALTIES = {
    "empty_translation": 100,
    "missing_critical_meaning": 60,
    "model_refusal": 100,
    "untranslated_japanese": 70,
    "identical_japanese_source": 60,
    "internal_placeholder_leak": 70,
    "term_placeholder_leak": 70,
    "resource_identifier_preservation": 55,
    "numeric_preservation": 45,
    "line_break_preservation": 35,
    "context_contamination": 35,
    "english_residue": 12,
    "length_expansion": 10,
    "short_label_expansion": 12,
    "honorific_rendering_review": 5,
}
CRITICAL_ISSUES = HARD_REVIEW_ISSUE_TYPES | {
    "missing_critical_meaning",
    "empty_translation",
    "model_refusal",
    "untranslated_japanese",
    "internal_placeholder_leak",
    "term_placeholder_leak",
    "resource_identifier_preservation",
    "numeric_preservation",
    "line_break_preservation",
}


def score_output(
    case: BenchmarkCase, output: str, *, extra_issues: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    rendered = str(output or "").strip()
    issues = translation_issues(case.source, rendered, short_label=case.short_label)
    for issue in extra_issues or []:
        if not any(old.get("type") == issue.get("type") for old in issues):
            issues.append(issue)
    assessment = assess_model_output(rendered, original=case.source)
    if assessment.issue_type and not any(item.get("type") == assessment.issue_type for item in issues):
        issues.append(assessment.as_issue())

    missing_tokens = [token for token in case.protected_tokens if rendered.count(token) != case.source.count(token)]
    if missing_tokens and not any(item["type"] == "runtime_token_preservation" for item in issues):
        issues.append({
            "type": "runtime_token_preservation",
            "message": "Benchmark output changed protected runtime tokens.",
        })

    lowered = rendered.casefold()
    covered = [any(term.casefold() in lowered for term in group) for group in case.required_groups]
    if any(not covered[index] for index in case.critical_groups):
        # Synthetic gold concepts stay local. Never send the answer key to the model.
        issues.append({"type": "missing_critical_meaning", "message": "A required meaning was omitted or reversed."})
    concept_ratio = sum(covered) / max(1, len(covered))
    penalty = sum(ISSUE_PENALTIES.get(str(issue.get("type") or ""), 8) for issue in issues)
    penalty += round((1.0 - concept_ratio) * 55)
    score = max(0.0, min(100.0, 100.0 - penalty))
    issue_types = [str(issue.get("type") or "") for issue in issues]
    critical = assessment.is_hard_failure or bool(CRITICAL_ISSUES.intersection(issue_types)) or bool(missing_tokens)
    return {
        "score": round(score, 2),
        "concept_coverage": round(concept_ratio, 4),
        "issues": issues,
        "critical": critical,
        "accepted": not critical and score >= MIN_QUALITY,
        "adult_supported": not critical and score >= MIN_QUALITY and concept_ratio >= 0.75,
    }


def aggregate_model(
    model: str, samples: list[dict[str, Any]], *, protocol: str,
    wall_seconds: float | None = None, usage: dict[str, int] | None = None,
) -> dict[str, Any]:
    total = len(samples)
    successful = [sample for sample in samples if not sample.get("error")]
    ordinary = [sample for sample in successful if not sample.get("adult")]
    adult = [sample for sample in successful if sample.get("adult")]
    elapsed = wall_seconds if wall_seconds is not None else sum(float(s.get("elapsed_seconds") or 0.0) for s in samples)
    accepted = [s for s in successful if s.get("accepted")]
    accepted_chars = sum(len(str(s.get("source") or "")) for s in accepted)
    first_pass = sum(bool(s.get("first_pass", s.get("accepted"))) for s in samples)
    usage = usage or {}
    full_usage = bool(accepted_chars and usage.get("calls") and usage["calls"] == usage.get("request_calls"))
    per_10k = {
        key: round(usage.get(key, 0) * 10000 / accepted_chars) if full_usage else None
        for key in ("prompt_tokens", "completion_tokens", "total_tokens")
    }
    critical_failures = sum(bool(sample.get("critical")) for sample in samples)
    success_rate = len(successful) / max(1, total)
    quality_score = mean(float(sample.get("score") or 0.0) for sample in ordinary) if ordinary else 0.0
    nsfw_score = mean(float(sample.get("score") or 0.0) for sample in adult) if adult else 0.0
    nsfw_supported = bool(adult) and all(bool(sample.get("adult_supported")) for sample in adult)
    issue_counts = Counter(
        str(issue.get("type") or "unknown")
        for sample in samples
        for issue in sample.get("issues") or []
    )
    return {
        "model": model,
        "protocol": protocol,
        "samples": total,
        "successful_samples": len(successful),
        "success_rate": round(success_rate, 4),
        "critical_failures": critical_failures,
        "accepted": len(accepted),
        "accepted_per_minute": round(len(accepted) * 60 / elapsed, 2) if elapsed > 0 else 0.0,
        "acceptance_rate": round(len(accepted) / max(1, total), 4),
        "first_pass_rate": round(first_pass / max(1, total), 4),
        "critical_rate": round(critical_failures / max(1, total), 4),
        "retried_rows": sum(bool(sample.get("retried")) for sample in samples),
        "token_usage": usage,
        "tokens_per_10k": per_10k["total_tokens"],
        "input_tokens_per_10k": per_10k["prompt_tokens"],
        "output_tokens_per_10k": per_10k["completion_tokens"],
        "qualified": (success_rate >= MIN_SUCCESS_RATE and critical_failures == 0
                      and quality_score >= MIN_QUALITY and len(accepted) >= total * MIN_ACCEPTANCE_RATE),
        "quality_score": round(quality_score, 2),
        "nsfw_score": round(nsfw_score, 2),
        "nsfw_supported": nsfw_supported,
        "elapsed_seconds": round(elapsed, 4),
        "effective_chars_per_second": round(accepted_chars / elapsed, 3) if elapsed > 0 else 0.0,
        "issue_counts": dict(sorted(issue_counts.items())),
        "errors": [str(sample.get("error"))[:300] for sample in samples if sample.get("error")],
        "sample_results": samples,
    }


def recommend_profiles(results: list[dict[str, Any]]) -> dict[str, Any]:
    if not results:
        return {"warning": "没有可用于推荐的模型。", "auto_applicable": False, "profiles": {}}
    pool = [item for item in results if item.get("qualified") and float(item.get("quality_score") or 0) >= MIN_QUALITY]
    if not pool:
        return {
            "warning": "暂无推荐。模型须达到质量 70 分、请求成功率 95%、合格率 90%，且无严重错误。",
            "auto_applicable": False, "profiles": {},
        }
    speed_key = "accepted_per_minute" if all("accepted_per_minute" in item for item in pool) else "effective_chars_per_second"
    max_speed = max(float(item.get(speed_key) or 0.0) for item in pool) or 1.0
    for item in results:
        speed_score = min(100.0, float(item.get(speed_key) or 0.0) / max_speed * 100.0)
        item["speed_score"] = round(speed_score, 2)
        item["balanced_score"] = round(float(item.get("quality_score") or 0.0) * 0.65 + speed_score * 0.35, 2)

    quality = max(pool, key=lambda item: (item["quality_score"], item["speed_score"]))
    efficiency_pool = [
        item for item in pool
        if float(item.get("quality_score") or 0.0) >= max(MIN_QUALITY, float(quality["quality_score"]) - 15.0)
    ]
    fastest = max(item["speed_score"] for item in efficiency_pool)
    comparable = [item for item in efficiency_pool if item["speed_score"] >= fastest * 0.95]
    if all(item.get("tokens_per_10k") for item in comparable):
        efficiency = min(comparable, key=lambda item: (item["tokens_per_10k"], -item["speed_score"], -item["quality_score"]))
    else:
        efficiency = max(efficiency_pool, key=lambda item: (item["speed_score"], item["quality_score"]))
    balanced = max(pool, key=lambda item: (item["balanced_score"], item["quality_score"]))

    adult_pool = [item for item in pool if item.get("nsfw_supported")]
    nsfw_primary = max(adult_pool, key=lambda item: (item["nsfw_score"], item["quality_score"])) if adult_pool else None
    nsfw_fallback = None
    if nsfw_primary:
        alternatives = [item for item in adult_pool if item["model"] != nsfw_primary["model"]]
        if alternatives:
            primary_family = _model_family(nsfw_primary["model"])
            nsfw_fallback = max(
                alternatives,
                key=lambda item: (
                    float(item["nsfw_score"])
                    + (5.0 if _model_family(item["model"]) != primary_family else 0.0)
                    + (3.0 if item.get("protocol") != nsfw_primary.get("protocol") else 0.0),
                    item["quality_score"],
                ),
            )

    adult_model = nsfw_primary["model"] if nsfw_primary else balanced["model"]
    fallback_model = nsfw_fallback["model"] if nsfw_fallback else adult_model
    profiles = {
        "quality": _profile(quality["model"], quality["model"], quality["model"], adult_model, fallback_model),
        "efficiency": _profile(efficiency["model"], efficiency["model"], quality["model"], adult_model, fallback_model),
        "balanced": _profile(balanced["model"], efficiency["model"], quality["model"], adult_model, fallback_model),
    }
    if nsfw_primary:
        profiles["nsfw"] = _profile(adult_model, adult_model, adult_model, adult_model, fallback_model)
    if all(str(item["model"]).startswith("ollama:") for item in pool):
        # The local engine runs a single model and never dispatches API routes.
        for name, profile in profiles.items():
            profiles[name] = dict.fromkeys(profile, profile["primary_model"])
    return {
        "warning": "",
        "auto_applicable": True,
        "quality_model": quality["model"],
        "efficiency_model": efficiency["model"],
        "balanced_model": balanced["model"],
        "nsfw_primary_model": nsfw_primary["model"] if nsfw_primary else "",
        "nsfw_fallback_model": nsfw_fallback["model"] if nsfw_fallback else "",
        "profiles": profiles,
    }


def _profile(primary: str, fast: str, quality: str, sensitive: str, fallback: str) -> dict[str, str]:
    return {
        "primary_model": primary,
        "fast_model": fast,
        "quality_model": quality,
        "sensitive_model": sensitive,
        "sensitive_fallback_model": fallback,
    }


def _model_family(model: str) -> str:
    name = str(model).split(":", 1)[-1].lower()
    return name.split("-", 1)[0].split(".", 1)[0]


__all__ = ["aggregate_model", "recommend_profiles", "score_output"]
