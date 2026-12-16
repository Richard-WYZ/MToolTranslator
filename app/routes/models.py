from __future__ import annotations

import os

from fastapi import APIRouter, HTTPException

from app.schemas import PreflightRequest, TranslateRequest
from app.services.files import require_mtool_json_file
from app.services.model_operations import check_cancelled, foreground_operation
from app.services.models import available_models, system_prompts, translate_text
from app.services.runtime_profiles import public_runtime_configuration, resolve_execution_profile
from app.services.translation_task_service import run_configuration, saved_execution_profile
from translation import checkpoint


router = APIRouter()


@router.get("/api/models")
def get_models(discover_local: bool = False, refresh: bool = False, operation_id: str | None = None):
    with foreground_operation(operation_id):
        return _get_models(discover_local, refresh)


def _get_models(discover_local: bool, refresh: bool):
    try:
        models = available_models(discover_local=True, refresh_local=refresh) if discover_local or refresh else available_models()
        check_cancelled()
        runtime = public_runtime_configuration(models)
        from translation.models.ollama_client import model_catalog_snapshot
        local = model_catalog_snapshot()
        runtime["providers"]["ollama"].update({
            "discovery_checked": local["checked"], "discovery_pending": local["pending"],
            "discovery_stale": local["stale"], "cached_model_count": len(local["models"]),
            "discovery_failed": bool(local["error"]),
        })
        enriched = []
        for item in models:
            model = dict(item)
            name = str(model.get("name") or "")
            provider = str(model.get("provider") or ("api" if name.startswith("api:") else "ollama"))
            model["id"] = name
            model["provider"] = provider
            model["display_name"] = name.split(":", 1)[-1]
            model["availability"] = (
                runtime["providers"]["api"]["health"]
                if provider == "api"
                else runtime["providers"]["ollama"]["health"]
            )
            enriched.append(model)
        from translation.models.router import configured_non_text_outputs
        return {"models": enriched, "runtime": runtime, "discovery": {
            "ollama": local, "non_text_outputs": configured_non_text_outputs(),
        }}
    except ConnectionError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.post("/api/translate")
def api_translate(req: TranslateRequest):
    """Single-cell translation legacy endpoint."""
    try:
        return {"status": "ok", "translation": translate_text(req.text, req.model, req.provider, req.prompt_style)}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.get("/api/prompts")
def get_prompts():
    return {"prompts": system_prompts()}


@router.post("/api/preflight")
def preflight(req: PreflightRequest):
    if not os.path.isfile(req.file_path):
        raise HTTPException(status_code=404, detail="File not found")
    require_mtool_json_file(req.file_path)
    checkpoint_data = checkpoint.load_checkpoint(req.file_path, share_model_configuration=True)
    checkpoint_model = str(checkpoint_data.get("model") or "")
    if req.saved_profile:
        from translation.models.router import connection_changed
        if not checkpoint_model or checkpoint_model in {"incremental", "imported"}:
            raise HTTPException(409, "请先选择本次使用的翻译模型")
        if connection_changed(checkpoint_model, checkpoint_data.get("model_configuration") or {}):
            raise HTTPException(409, "连接已切换。请恢复原服务，或选「更换模型」继续翻译。")
        req.model, req.provider = checkpoint_model, None
        req.execution_profile, req.profile_options = saved_execution_profile(checkpoint_data, checkpoint_model)
        if req.resume_mode == "auto" and not checkpoint_data.get("resume_schema"):
            req.resume_mode = "remaining"
    selected_model, batch_cfg, profile = resolve_execution_profile(
        req.execution_profile,
        req.model,
        req.provider,
        req.profile_options,
    )
    analysis = {}
    from translation.runtime import preview_translation
    batch_cfg = run_configuration(batch_cfg, resume_mode=req.resume_mode, budget=req.budget)
    plan = preview_translation(req.file_path, selected_model, batch_cfg, resume_mode=req.resume_mode,
                               analysis=analysis, checkpoint_data=checkpoint_data)
    model_bound = plan["model_bound"]
    checkpoint_stats = checkpoint_data.get("stats", {}) if (
        checkpoint_data.get("entries") or checkpoint_data.get("stats", {}).get("total")
    ) else {}
    checkpoint_model_match = bool(checkpoint_stats) and checkpoint_model == selected_model
    warnings = []
    provider_name = "ollama" if selected_model.startswith("ollama:") else "api"
    current_models = available_models(discover_local=True, refresh_local=True) if provider_name == "ollama" else available_models()
    runtime = public_runtime_configuration(current_models)
    provider_status = runtime["providers"][provider_name]
    if not provider_status.get("configured"):
        warnings.append("所选提供方当前不可用或配置不完整。")
    if provider_name == "api":
        warnings.append("API 模型只验证了配置状态；预检不会发送推理请求，也不会产生模型用量。")
    if req.execution_profile == "custom":
        warnings.append("自定义参数未经过完整基准验证，请在正式翻译前先用样本测试。")
    if checkpoint_stats and not checkpoint_model_match and checkpoint_model != "incremental":
        warnings.append(f"原模型为 {checkpoint_model or '其他模型'}，本次按 {selected_model} 重新校验。")
    if plan["retranslate"]:
        warnings.append(f"本次会重新翻译 {plan['retranslate']} 条，手改内容将保留。")
    return {
        "ok": not any("不可用" in warning for warning in warnings),
        "plan": plan,
        "file": {
            "path": req.file_path,
            "total_entries": int(analysis.get("total_items", 0) or 0),
            "nonempty_entries": int(analysis.get("nonempty", 0) or 0),
            "model_bound_entries": model_bound,
            "deterministic_or_preserved_entries": max(0, int(analysis.get("total_items", 0) or 0) - model_bound),
            "classes": analysis.get("classes", {}),
        },
        "profile": profile,
        "checkpoint": {
            "found": bool(checkpoint_stats),
            "completed": int(checkpoint_stats.get("completed", 0) or 0),
            "total": int(checkpoint_stats.get("total", 0) or 0),
            "saved_model": checkpoint_model,
            "model_match": checkpoint_model_match,
            "reuse_status": "none" if not checkpoint_stats else "validation_pending" if checkpoint_model_match else "model_mismatch",
        },
        "effective_batch": {
            "concurrency": profile["concurrency"],
            "batch_size": profile["batch_size"],
            "max_batch_chars": profile["max_batch_chars"],
            "protocol": profile["protocol"],
        },
        "warnings": warnings,
    }


__all__ = ["router"]
