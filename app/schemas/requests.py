from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field


class GlossaryTermRequest(BaseModel):
    source: str
    target: str


class DynamicGlossaryRequest(BaseModel):
    file_path: str
    source: str
    target: str = ""


class PromoteGlossaryRequest(BaseModel):
    file_path: str
    source: str
    target: Optional[str] = None


class RunOptions(BaseModel):
    resume_mode: Literal["auto", "remaining", "retranslate"] = "auto"
    budget: Dict[str, Any] = Field(default_factory=dict)


class TranslateStartRequest(RunOptions):
    file_path: str
    model: Optional[str] = None
    provider: Optional[str] = None
    prompt_style: str = "professional"
    execution_profile: str = "quality_first"
    profile_options: Dict[str, Any] = {}


class PreflightRequest(RunOptions):
    file_path: str
    saved_profile: bool = False
    model: Optional[str] = None
    provider: Optional[str] = None
    execution_profile: str = "quality_first"
    profile_options: Dict[str, Any] = {}


class RecoveryResumeRequest(RunOptions):
    file_path: str
    model: Optional[str] = None
    prompt_style: str = "professional"
    execution_profile: Optional[str] = None
    profile_options: Dict[str, Any] = {}


class CleanupRequest(BaseModel):
    file_path: str
    task_id: Optional[str] = None
    fast: bool = False


class BatchTranslateStartRequest(BaseModel):
    file_paths: List[str]
    model: str
    prompt_style: str = "professional"
    translate_columns: List[int] = [0, 1]


class TranslateRequest(BaseModel):
    text: str
    model: Optional[str] = None
    provider: Optional[str] = None
    prompt_style: Optional[str] = "professional"


class SettingsUpdateRequest(BaseModel):
    provider: str
    api_non_text_outputs: Optional[Dict[str, List[str]]] = None
    api_protocol_mode: Optional[str] = None
    api_model_endpoints: Optional[Dict[str, List[str]]] = None
    api_profile_id: Optional[str] = None
    api_profile_name: Optional[str] = None
    api_preset: Optional[str] = None
    api_style: str = "opencode_go"
    api_base_url: str = ""
    api_models: List[str] = []
    disabled_api_models: List[str] = []
    api_model_protocols: Dict[str, str] = {}
    disabled_ollama_models: List[str] = []
    ollama_manual_models: Optional[List[str]] = None
    default_model: str
    disable_thinking: bool = True
    ollama_host: str = "http://localhost:11434"
    api_key_action: str = "keep"
    api_key: str = ""


class SettingsConnectionTestRequest(BaseModel):
    provider: str
    operation_id: Optional[str] = Field(default=None, pattern=r"^[0-9a-fA-F]{32}$")
    model: Optional[str] = None
    test_kind: Literal["basic", "adult"] = "basic"
    protocol: Literal["auto", "chat_completions", "messages", "responses"] = "auto"


class SettingsProviderActivateRequest(BaseModel):
    profile_id: str


class SettingsModelDiscoveryRequest(BaseModel):
    provider: str
    operation_id: Optional[str] = Field(default=None, pattern=r"^[0-9a-fA-F]{32}$")


class SettingsBenchmarkStartRequest(BaseModel):
    provider: Literal["api", "ollama"]
    models: List[str] = Field(default_factory=list)
    mode: Literal["quick", "standard", "deep"] = "standard"
    budget: Dict[str, Any] = Field(default_factory=dict)


class SettingsBenchmarkApplyRequest(BaseModel):
    strategy: Literal["quality", "efficiency", "balanced", "nsfw"] = "balanced"


class ColumnMapping(BaseModel):
    column_index: int
    action: str


class ExportRequest(BaseModel):
    session_id: str
    file_path: str
    file_type: str = "json"
    column_mappings: List[ColumnMapping] = []
    output_dir: Optional[str] = None
    output_path: Optional[str] = None
    overwrite_original: bool = False


class ExportFinalizeRequest(BaseModel):
    cleanup_token: str
    cleanup: bool = True


class HistoryProjectNameRequest(BaseModel):
    file_path: str
    project_name: str = ""


class VersionRequest(BaseModel):
    file_path: str
    previous_path: str
    revision: str = ""


class ReconcileRequest(BaseModel):
    file_path: str
    choice: Literal["checkpoint", "output"]
    revision: str


class DesktopImportRequest(BaseModel):
    source_token: str


class ExistingTranslationsRequest(BaseModel):
    session_id: str
    file_path: str


class ReviewSaveRequest(BaseModel):
    file_path: str
    row: int
    col: int
    text: str
    action: str = "accept"
    expected_original: str | None = None
    expected_translation: str | None = None


class ReviewBatchSaveRequest(BaseModel):
    file_path: str
    edits: List[Dict[str, Any]]


class DeliveryOptions(BaseModel):
    delivery_id: Optional[str] = None
    allow_extra: bool = False
    budget: Dict[str, Any] = Field(default_factory=dict)


class AIReviewRequest(DeliveryOptions):
    file_path: str
    scope: Literal["required", "all", "selected", "filter", "sample"] = "required"
    rows: List[int] = Field(default_factory=list)
    filter: str = "issues"
    query: str = ""
    search_scope: Literal["both", "source", "target", "reason"] = "both"
    review_model: Optional[str] = "auto"
    verifier_model: Optional[str] = "auto"
    sensitive_model: Optional[str] = "auto"
    auto_apply: bool = True
    auto_retry: bool = True


class ReviewRetryRequest(DeliveryOptions):
    file_path: str
    model: str
    scope: Literal["required", "selected", "filter"] = "required"
    rows: List[int] = Field(default_factory=list)
    filter: str = "required"
    query: str = ""
    search_scope: Literal["both", "source", "target", "reason"] = "both"


class AIReviewActionRequest(BaseModel):
    file_path: str
    budget: Dict[str, Any] = Field(default_factory=dict)
