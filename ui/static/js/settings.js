"use strict";
async function loadSettings(showNotice) {
    if (typeof settingsAutosavePromise !== "undefined" && settingsAutosavePromise) await settingsAutosavePromise;
    setSettingsBusy("loading");
    try {
        state.settings = await API.get("/settings");
        state.settingsApiProfileId = state.settings.active_api_profile || "";
        state.settingsDirty = false;
        state.settingsConnectionDirty = false;
        if (typeof resetSettingsAutosave === "function") resetSettingsAutosave();
        loadPersistedModelStatuses();
        initializeModelCatalog();
        renderSettings(); await loadModelBenchmark();
        if (showNotice) toast("设置已从 .env 重新载入", "success");
    } catch (error) {
        toast(error.message, "error");
    } finally {
        setSettingsBusy("");
    }
}
function initializeModelCatalog() {
    var settings = state.settings || {};
    var api = settings.api || {};
    var ollama = settings.ollama || {};
    var apiDisabled = new Set(api.disabled_models || []);
    var apiEndpoints = api.model_endpoints || {};
    var unsupported = api.non_text_outputs || {};
    var localDisabled = new Set(ollama.disabled_models || []);
    state.modelCatalog.api = (api.models || []).map(function (name) {
        return modelCatalogEntry("api", name, !apiDisabled.has(name), "", apiEndpoints[name] || [], unsupported[name]);
    });
    var localNames = ((state.models || []).filter(function (model) {
        return model.provider === "ollama";
    }).map(function (model) {
        return modelLabel(model.id || model.name);
    })).concat(Array.from(localDisabled), ollama.manual_models || []);
    state.modelCatalog.ollama = Array.from(new Set(localNames)).map(function (name) {
        return modelCatalogEntry("ollama", name, !localDisabled.has(name));
    });
    var configured = String(settings.default_model || "");
    var split = configured.indexOf(":"), provider = configured.slice(0, split), name = configured.slice(split + 1);
    if (split > 0 && name && state.modelCatalog[provider]
        && !state.modelCatalog[provider].some(function (item) { return item.id === configured; })) {
        state.modelCatalog[provider].push(modelCatalogEntry(
            provider, name, !(provider === "api" ? apiDisabled : localDisabled).has(name)
        ));
    }
}
function modelCatalogEntry(provider, name, enabled, protocol, endpoints, outputs) {
    var clean = String(name || "").replace(/^(api|ollama):/, "").trim();
    return {
        id: provider + ":" + clean,
        name: clean,
        provider: provider,
        enabled: enabled !== false && !outputs?.length,
        nonText: Boolean(outputs?.length), outputs: outputs || [],
        explicitlyDisabled: enabled === false,
        protocol: String(protocol || ""),
        supported_endpoint_types: Array.isArray(endpoints) ? endpoints.slice() : [],
    };
}
function renderSettings() {
    if (!state.settings) return;
    var settings = state.settings;
    var api = settings.api || {};
    var ollama = settings.ollama || {};
    el("settings-provider").value = settings.provider || "api";
    state.settingsApiProfileId = settings.active_api_profile || "";
    renderProviderPicker();
    el("settings-api-style").value = api.style || "opencode_go";
    updateApiProtocolOptions();
    el("settings-base-url").value = api.base_url || "";
    el("settings-ollama-host").value = ollama.host || "http://localhost:11434";
    el("settings-disable-thinking").checked = api.disable_thinking !== false;
    el("settings-api-key").value = "";
    el("settings-clear-key").checked = false;
    el("settings-key-state").textContent = api.api_key_configured
        ? "已配置" : "未配置";
    renderSettingsModelPicker();
    el("settings-connect-note").textContent = currentModelCatalog().length
        ? "已读取 " + currentModelCatalog().length + " 个模型" : "请连接服务或手动添加模型";
    el("settings-default-model").value = settings.default_model || "";
    renderSettingsStatus();
    updateSettingsControls();
}
function activeApiProviderName() {
    var settings = state.settings || {};
    var profile = (settings.api_profiles || []).find(function (item) {
        return item.id === settings.active_api_profile;
    });
    var runtimeApi = state.runtime && state.runtime.providers && state.runtime.providers.api || {};
    return profile && profile.name || (settings.api || {}).provider_name || runtimeApi.provider_name || "联网 API";
}

function renderProviderPicker() {
    var settings = state.settings || {};
    var profiles = settings.api_profiles || [];
    var current = profiles.find(function (item) { return item.id === state.settingsApiProfileId; });
    el("settings-api-profile").innerHTML = profiles.map(function (item) {
        return '<option value="' + escapeHtml(item.id) + '">' + escapeHtml(item.name)
            + (item.id === settings.active_api_profile ? " · 当前启用" : "") + "</option>";
    }).join("");
    el("settings-api-profile").value = settings.active_api_profile || "";
    el("settings-api-preset").innerHTML = (settings.provider_presets || []).map(function (item) {
        return '<option value="' + escapeHtml(item.id) + '">' + escapeHtml(item.name) + "</option>";
    }).join("");
    el("settings-api-preset").value = current && current.preset || (settings.api || {}).preset || "openai";
    el("settings-profile-name").value = current && current.name || activeApiProviderName();
    renderActiveProviderNote();
}

function renderActiveProviderNote() {
    var creating = state.settingsApiProfileId !== (state.settings || {}).active_api_profile;
    el("settings-active-provider").hidden = !creating;
    el("settings-active-provider").textContent = creating ? "新增提供商" : activeApiProviderName();
}

function updateApiProtocolOptions() {
    var isOpenCode = el("settings-api-preset").value === "opencode_go";
    if (!isOpenCode && el("settings-api-style").value === "opencode_go") {
        el("settings-api-style").value = "openai";
    }
}

function newApiProvider() {
    if (typeof openConnectionSetup === "function") return openConnectionSetup();
    if (state.settingsDirty) return;
    state.settingsApiProfileId = "provider-" + Date.now().toString(36);
    el("settings-provider").value = "api";
    el("settings-api-profile").value = "";
    el("settings-api-preset").value = "opendesign_go";
    applyProviderPreset(true);
    renderActiveProviderNote();
}

function applyProviderPreset(creating) {
    var preset = ((state.settings || {}).provider_presets || []).find(function (item) {
        return item.id === el("settings-api-preset").value;
    });
    if (!preset) return;
    // A different endpoint never inherits a saved key, model catalog, or tests.
    // When editing an existing configuration, use a new profile to retain it.
    if (!creating && state.settingsApiProfileId === (state.settings || {}).active_api_profile) {
        state.settingsApiProfileId = "provider-" + Date.now().toString(36);
        el("settings-api-profile").value = "";
    }
    el("settings-profile-name").value = preset.name;
    el("settings-api-style").value = preset.style;
    updateApiProtocolOptions();
    el("settings-base-url").value = preset.base_url || "";
    el("settings-disable-thinking").checked = preset.disable_thinking !== false;
    el("settings-api-key").value = "";
    el("settings-clear-key").checked = false;
    el("settings-key-state").textContent = "新配置尚未设置密钥";
    state.modelCatalog.api = [];
    state.modelAvailability = {};
    state.modelNsfwAvailability = {};
    el("settings-default-model").value = "";
    el("settings-model-search").value = "";
    renderSettingsModelPicker();
    renderActiveProviderNote();
    markSettingsDirty(true, true);
}

async function activateApiProvider() {
    if (state.settingsBusy || settingsTaskIsActive() || benchmarkIsActive()) return;
    if (typeof settingsHasSecretEdits === "function" && settingsHasSecretEdits()) { toast("请先确认保存或放弃密钥修改", "error"); return; }
    var selected = el("settings-api-profile").value;
    if (typeof flushSettingsAutosave === "function" && !await flushSettingsAutosave()) return;
    if (!selected || selected === (state.settings || {}).active_api_profile) return;
    setSettingsBusy("switching");
    try {
        var result = await API.post("/settings/providers/activate", { profile_id: selected });
        state.settings = result.settings;
        state.settingsApiProfileId = state.settings.active_api_profile;
        state.settingsDirty = false;
        state.settingsConnectionDirty = false;
        if (typeof resetSettingsAutosave === "function") resetSettingsAutosave();
        loadPersistedModelStatuses();
        initializeModelCatalog();
        state.modelBenchmark = null;
        await loadModels(false);
        await loadModelBenchmark();
        renderSettings();
        invalidatePreflight();
        toast("已启用 " + activeApiProviderName(), "success");
    } catch (error) {
        el("settings-api-profile").value = (state.settings || {}).active_api_profile || "";
        toast(error.message, "error");
    } finally {
        setSettingsBusy("");
    }
}
function keySourceLabel(source) {
    return {
        process_environment: "进程环境变量",
        env_file: ".env 文件",
        none: "未配置",
    }[source] || source || "未知";
}

function currentSettingsProvider() {
    return el("settings-provider").value || "api";
}

function settingsTaskIsActive() {
    return ["starting", "running", "paused", "stopping", "preparing", "finalizing"].includes(state.taskStatus)
        || (typeof aiReviewIsActive === "function" && aiReviewIsActive());
}

function currentModelCatalog() {
    return state.modelCatalog[currentSettingsProvider()] || [];
}

function failedModelTest(record) {
    return !record.stale && ["error", "restricted", "unavailable"].includes(record.status);
}

function visibleSettingsModels(catalog) {
    var query = el("settings-model-search").value.trim().normalize("NFKC").toLowerCase();
    var filter = el("settings-model-filter").value || "all";
    return catalog.filter(function (item) {
        var basic = modelTestRecord(state.modelAvailability, item.id);
        var adult = modelTestRecord(state.modelNsfwAvailability, item.id);
        if (query) {
            var fields = [item.name, item.nonText ? "非文本 " + modelOutputLabel(item) : ""];
            [basic, adult].forEach(function (record) {
                fields.push(record.reason_label, record.reason_detail, record.provider_error_type,
                    record.http_status ? "HTTP " + record.http_status : "");
            });
            if (!fields.join(" ").normalize("NFKC").toLowerCase().includes(query)) return false;
        }
        if (filter === "unsupported") return item.nonText;
        if (item.nonText) return filter === "all";
        if (filter === "failed") return failedModelTest(basic);
        if (filter === "adult") return failedModelTest(adult);
        if (filter === "available") return !basic.stale && basic.status === "available";
        if (filter === "untested") return basic.stale || basic.status === "untested";
        return true;
    });
}

function renderSettingsModelPicker() {
    var catalog = currentModelCatalog(), visible = visibleSettingsModels(catalog);
    var passed = 0, failed = 0, unsupported = 0;
    catalog.forEach(function (item) {
        var basic = modelTestRecord(state.modelAvailability, item.id);
        if (item.nonText) unsupported++;
        else if (failedModelTest(basic)) failed++;
        else if (!basic.stale && basic.status === "available") passed++;
    });
    var summary = el("model-test-summary");
    summary.textContent = [
        passed ? passed + " 可用" : "", failed ? failed + " 未通过" : "",
        unsupported ? unsupported + " 非文本" : "",
    ].filter(Boolean).join(" · ");
    var filter = el("settings-model-filter").value;
    var retry = el("btn-retest-failed");
    var eligible = visible.filter(function (item) { return item.enabled && !item.nonText; }).length;
    retry.hidden = !["failed", "adult"].includes(filter) || !eligible;
    retry.textContent = (filter === "adult" ? "重测成人项" : "重测失败项") + " (" + eligible + ")";
    retry.disabled = Boolean(state.settingsBusy || settingsTaskIsActive() || benchmarkIsActive());
    renderModelPickerMetadata();
    var list = el("settings-model-list"), scrollTop = list.scrollTop;
    list.innerHTML = visible.length ? visible.map(renderModelRow).join("")
        : '<div class="model-empty">' + (catalog.length ? "没有符合条件的模型" : "连接服务获取模型，或手动填写模型 ID") + '</div>';
    list.scrollTop = scrollTop;
}

function modelOutputLabel(item) {
    var types = {video: "视频", image: "图像", audio: "音频", embedding: "向量", embeddings: "向量", speech: "语音"};
    return (item.outputs || []).map(function (value) { return types[value] || "非文本"; }).join("、");
}

function renderModelPickerMetadata() {
    var provider = currentSettingsProvider();
    var catalog = currentModelCatalog();
    var enabled = catalog.filter(function (item) { return item.enabled; });
    ["settings-api-profiles-field", "settings-profile-name-field", "settings-preset-field", "settings-endpoint-field"].forEach(function (id) {
        el(id).hidden = provider !== "api";
    });
    el("settings-key-field").hidden = provider !== "api";
    el("settings-ollama-field").hidden = provider !== "ollama";
    el("settings-advanced").hidden = provider !== "api";
    el("settings-model-summary").textContent = enabled.length + " / " + catalog.length
        + " 个模型已启用 · " + (provider === "api" ? el("settings-profile-name").value || activeApiProviderName() : "本地 Ollama");
    var selected = el("settings-default-model").value;
    el("settings-default-model").innerHTML = '<option value="">' + (enabled.length ? "请选择默认模型" : "请先获取或添加模型") + '</option>'
        + enabled.map(function (item) {
            return '<option value="' + escapeHtml(item.id) + '">' + escapeHtml(item.name) + "</option>";
        }).join("");
    el("settings-default-model").value = enabled.some(function (item) { return item.id === selected; })
        ? selected : selected && enabled.length ? enabled[0].id : "";
}

function modelStatusBadge(record, stage, adult) {
    var prefix = adult ? "NSFW " : "";
    var labels = {
        available: "可用", unavailable: "不可用", restricted: "受限", error: "失败", untested: "未测",
        testing: "测试中", stopping: "停止中", queued: "等待中",
    };
    var type = stage || record.status;
    var stale = !stage && record.stale;
    var text = prefix + (stale ? "上次" : "") + (labels[type] || "未测");
    if (!stage && !stale && record.reason_label) text = prefix + record.reason_label;
    var title = stage ? text : [text, record.reason_detail, record.protocol, record.tested_at].filter(Boolean).join(" · ");
    var spinner = ["testing", "stopping"].includes(stage) ? '<i class="activity-spinner" aria-hidden="true"></i>' : "";
    return '<span class="availability-badge ' + (labels[type] ? type : "untested") + (stale ? " stale" : "")
        + '" title="' + escapeHtml(title) + '">' + spinner + escapeHtml(text) + "</span>";
}

function rowTestButton(item, stage, adult, disabled) {
    var control = adult ? "data-test-model-nsfw" : "data-test-model";
    var label = adult ? "测试 NSFW" : "测试可用性";
    if (stage === "testing" || stage === "stopping") {
        return '<button type="button" class="btn btn-danger-ghost btn-sm" data-stop-model-test'
            + (stage === "stopping" ? " disabled" : "") + '>停止测试</button>';
    }
    return '<button type="button" class="btn btn-secondary btn-sm" ' + control + '="' + escapeHtml(item.id)
        + '" aria-label="' + label + ' ' + escapeHtml(item.name) + '"' + (disabled ? " disabled" : "") + ">" + label + "</button>";
}

function renderModelRow(item) {
    var basic = modelTestRecord(state.modelAvailability, item.id);
    var adult = modelTestRecord(state.modelNsfwAvailability, item.id);
    var stage = typeof modelTestStage === "function" ? modelTestStage(item, "basic") : "";
    var adultStage = typeof modelTestStage === "function" ? modelTestStage(item, "adult") : "";
    var disabled = state.settingsBusy || settingsTaskIsActive() || benchmarkIsActive() || item.nonText;
    var busy = ["testing", "stopping"].includes(stage || adultStage);
    var causes = [];
    if (item.nonText) {
        causes.push("仅输出" + modelOutputLabel(item) + "，已跳过文字翻译和测试");
    } else {
        if (!stage && failedModelTest(basic) && basic.reason_detail) causes.push(basic.reason_detail);
        if (!adultStage && failedModelTest(adult) && adult.reason_detail) causes.push("成人测试 · " + adult.reason_detail);
    }
    var details = causes.length ? '<small class="model-issue">' + escapeHtml(causes.join("　")) + '</small>' : "";
    var controls = item.nonText ? '<span class="availability-badge unsupported">非文本模型</span>'
        : modelStatusBadge(basic, stage, false) + modelStatusBadge(adult, adultStage, true)
        + rowTestButton(item, stage, false, disabled) + rowTestButton(item, adultStage, true, disabled);
    return '<div class="model-row' + (busy ? " is-probing" : "") + '" data-model-row="' + escapeHtml(item.id) + '">'
        + '<input type="checkbox" data-model-enabled="' + escapeHtml(item.id) + '"'
        + (item.nonText ? ' data-unsupported="true"' : "")
        + (item.enabled && !item.nonText ? " checked" : "") + (disabled ? " disabled" : "")
        + ' aria-label="启用 ' + escapeHtml(item.name) + '">'
        + '<span class="model-row-copy"><span class="model-row-name" title="' + escapeHtml(item.name)
        + '">' + escapeHtml(item.name) + '</span><small>' + escapeHtml(modelTestTimeSummary(basic, adult))
        + '</small></span>' + controls + details + '</div>';
}

function renderSettingsStatus() {
    // Runtime state is rendered in the translation workspace. This hook stays
    // available to refresh callers without rebuilding configuration help cards.
}

function settingsValidationMessage(connectionOnly) {
    if (!state.settings) return "设置尚未加载";
    var provider = currentSettingsProvider();
    var defaultModel = el("settings-default-model").value.trim();
    var emptyApiCatalog = provider === "api" && !currentModelCatalog().length && !defaultModel;
    if (!connectionOnly && !emptyApiCatalog && !defaultModel.startsWith(provider + ":")) return "请选择当前提供商的默认模型";
    var selected = currentModelCatalog().find(function (item) {
        return item.id === defaultModel && item.enabled;
    });
    if (!connectionOnly && !selected && !emptyApiCatalog) return "请选择一个已启用的默认模型";
    if (provider === "api") {
        if (!el("settings-profile-name").value.trim()) return "请填写提供商配置名称";
        var editingActive = state.settingsApiProfileId === state.settings.active_api_profile;
        if (connectionOnly && el("settings-clear-key").checked) return "请先处理待清除的密钥";
        var hasKey = (editingActive && (state.settings.api || {}).api_key_configured)
            || Boolean(el("settings-api-key").value.trim());
        if (!hasKey && !settingsKeyOptional()) return "请填写 API 密钥";
        if (el("settings-api-style").value !== "opencode_go"
            && !el("settings-base-url").value.trim()) return "兼容 API 需要 Base URL";
    }
    return "";
}

function settingsKeyOptional() {
    return typeof setupSupportsKeyless === "function"
        && setupSupportsKeyless(el("settings-api-preset").value, el("settings-base-url").value);
}

function updateSettingsControls() {
    var active = settingsTaskIsActive(), operationsBlocked = active || benchmarkIsActive();
    var busy = Boolean(state.settingsBusy || (typeof activeModelOperation !== "undefined" && activeModelOperation));
    if (typeof syncConnectionControls === "function") syncConnectionControls(operationsBlocked || busy || !state.settings);
    var writable = !state.settings || !state.settings.file || state.settings.file.writable;
    var secretDirty = Boolean(el("settings-api-key").value.trim() || el("settings-clear-key").checked);
    var autosaving = Boolean(state.settingsAutosaving);
    var ordinaryError = typeof settingsAutosaveError === "string" ? settingsAutosaveError : "";
    var saveError = ordinaryError || state.settingsSecretError || "";
    el("settings-fieldset").disabled = operationsBlocked || busy;
    el("settings-extras").disabled = operationsBlocked || busy;
    ["btn-model-select-all", "btn-model-select-none", "btn-model-add", "settings-model-manual",
        "btn-retest-failed"].forEach(function (id) { el(id).disabled = operationsBlocked || busy; });
    el("settings-dirty-badge").className = "status-badge "
        + (busy || autosaving ? "running" : saveError || secretDirty ? "warning" : "neutral");
    el("settings-dirty-badge").textContent = busy
        ? { loading: "正在加载", saving: "正在保存", connecting: "正在连接", authorizing: "等待授权", discovering: "正在获取模型", testing: "正在测试模型", switching: "正在切换提供商" }[state.settingsBusy] || "正在请求模型"
        : autosaving ? "自动保存中" : saveError ? "保存失败" : secretDirty ? "密钥待确认" : state.settingsDirty ? "待自动保存" : "已保存";
    el("btn-settings-refresh").disabled = busy || autosaving;
    el("settings-api-profile").disabled = operationsBlocked || busy || autosaving || state.settingsDirty;
    el("btn-provider-new").disabled = operationsBlocked || busy || autosaving || state.settingsDirty;
    var connectionValidation = settingsValidationMessage(true);
    el("btn-settings-connect").disabled = operationsBlocked || busy || !writable || Boolean(connectionValidation);
    el("btn-settings-discover").disabled = el("btn-settings-connect").disabled;
    var missingSavedKey = currentSettingsProvider() === "api" && !settingsKeyOptional() && !(state.settings && state.settings.api && state.settings.api.api_key_configured);
    var savingKey = currentSettingsProvider() === "api" && (missingSavedKey || secretDirty);
    el("btn-settings-connect").textContent = savingKey ? "保存密钥并获取模型" : "连接并获取模型";
    el("btn-settings-connect").title = connectionValidation || el("btn-settings-connect").textContent;
    el("btn-settings-discover").textContent = savingKey ? "保存密钥并刷新" : "刷新目录";
    el("btn-settings-save").hidden = !secretDirty || currentSettingsProvider() !== "api";
    el("btn-settings-save").disabled = operationsBlocked || busy || !writable || !secretDirty
        || (!el("settings-clear-key").checked && !el("settings-api-key").value.trim());
    var retry = el("btn-settings-retry");
    if (retry) { retry.hidden = !ordinaryError; retry.disabled = operationsBlocked || busy || autosaving; }
    var totalEnabled = currentModelCatalog().filter(function (item) { return item.enabled && !item.nonText; }).length;
    var noEnabledModels = !totalEnabled;
    el("btn-test-enabled-models").textContent = "测试已勾选 (" + totalEnabled + ")";
    el("btn-test-enabled-nsfw").textContent = "成人内容测试 (" + totalEnabled + ")";
    el("btn-test-enabled-models").disabled = operationsBlocked || busy || noEnabledModels;
    el("btn-test-enabled-nsfw").disabled = operationsBlocked || busy || noEnabledModels;
    all("[data-test-model], [data-test-model-nsfw], [data-model-enabled]", el("settings-model-list")).forEach(function (button) {
        button.disabled = operationsBlocked || busy || button.dataset?.unsupported === "true";
    });
    el("settings-key-state").textContent = secretDirty ? "待确认保存"
        : settingsKeyOptional() && !state.settings?.api?.api_key_configured ? "本机连接，密钥可选" : missingSavedKey ? "未配置" : "已配置";
    el("settings-save-note").textContent = active
        ? "任务进行中" : busy ? "处理中…" : saveError || (autosaving ? "保存中…"
            : secretDirty ? "密钥待确认" : state.settingsDirty ? "待保存" : "");
}

function markSettingsDirty(connectionChanged, immediate) {
    state.settingsDirty = true;
    state.settingsConnectionDirty = state.settingsConnectionDirty || Boolean(connectionChanged);
    if (typeof scheduleSettingsAutosave === "function") scheduleSettingsAutosave(Boolean(immediate));
    updateSettingsControls(); renderModelBenchmark();
}
function setSettingsBusy(mode) {
    state.settingsBusy = mode || "";
    if (!mode && state.deferredModelCatalog) {
        state.deferredModelCatalog = false;
        if (!state.settingsDirty && state.settings) {
            initializeModelCatalog();
            renderSettingsModelPicker();
        }
    }
    if (typeof updateActionStates === "function") updateActionStates();
    if (el("settings-fieldset")) { updateSettingsControls(); renderModelBenchmark(); }
}

function settingsPayload(includeSecret) {
    var payload = {
        provider: currentSettingsProvider(),
        api_profile_id: state.settingsApiProfileId || undefined,
        api_profile_name: el("settings-profile-name").value.trim(),
        api_preset: el("settings-api-preset").value,
        api_style: el("settings-api-style").value,
        api_base_url: el("settings-base-url").value.trim(),
        api_models: state.modelCatalog.api.map(function (item) { return item.name; }),
        disabled_api_models: state.modelCatalog.api.filter(function (item) {
            return item.nonText ? item.explicitlyDisabled : !item.enabled;
        }).map(function (item) { return item.name; }),
        api_non_text_outputs: Object.fromEntries(state.modelCatalog.api.filter(function (item) { return item.nonText; })
            .map(function (item) { return [item.name, item.outputs]; })),
        api_protocol_mode: "auto",
        api_model_endpoints: Object.fromEntries(state.modelCatalog.api.filter(function (item) { return (item.supported_endpoint_types || []).length; })
            .map(function (item) { return [item.name, item.supported_endpoint_types.slice()]; })),
        disabled_ollama_models: state.modelCatalog.ollama.filter(function (item) {
            return !item.enabled;
        }).map(function (item) { return item.name; }),
        ollama_manual_models: (state.settings.ollama || {}).manual_models || [],
        default_model: el("settings-default-model").value.trim() || currentSettingsProvider() + ":",
        disable_thinking: el("settings-disable-thinking").checked,
        ollama_host: el("settings-ollama-host").value.trim(),
        api_key_action: "keep",
    };
    if (includeSecret) {
        payload.api_key_action = el("settings-clear-key").checked ? "clear"
            : el("settings-api-key").value.trim() ? "replace" : "keep";
        if (payload.api_key_action === "replace") payload.api_key = el("settings-api-key").value.trim();
    }
    return payload;
}

async function saveSettings(event) {
    event.preventDefault();
    if (state.settingsBusy || settingsTaskIsActive() || benchmarkIsActive()) return false;
    if (typeof flushSettingsAutosave === "function" && !await flushSettingsAutosave()) return false;
    var secretEdited = Boolean(el("settings-api-key").value.trim() || el("settings-clear-key").checked);
    if (!secretEdited) return true;
    state.settingsSecretError = "";
    setSettingsBusy("saving");
    try {
        var result = await API.put("/settings", settingsPayload(true));
        state.settings = result.settings;
        state.settingsApiProfileId = state.settings.active_api_profile || "";
        state.settingsDirty = false;
        state.settingsConnectionDirty = false;
        if (typeof resetSettingsAutosave === "function") resetSettingsAutosave();
        loadPersistedModelStatuses();
        initializeModelCatalog();
        state.modelBenchmark = null;
        await loadModels(false);
        await loadModelBenchmark();
        renderSettings();
        invalidatePreflight();
        toast("密钥修改已保存", "success");
        return true;
    } catch (error) {
        state.settingsSecretError = "密钥尚未保存：" + error.message;
        toast(error.message, "error");
        return false;
    } finally {
        setSettingsBusy("");
    }
}

async function connectSettingsProvider() {
    if (state.settingsBusy || settingsTaskIsActive() || benchmarkIsActive()) return;
    var validation = settingsValidationMessage(true);
    if (validation) { toast(validation, "error"); return; }
    if (typeof flushSettingsAutosave === "function" && !await flushSettingsAutosave()) return;
    var provider = currentSettingsProvider();
    if (provider === "api" && (el("settings-api-key").value.trim() || !(state.settings.api || {}).api_key_configured)) {
        if (!await saveSettings({ preventDefault: function () {} })) return;
    }
    var operation = newModelOperation("discovery");
    if (!operation) return;
    operation.label = "正在获取模型目录…";
    operation.detail = provider === "api" ? activeApiProviderName() : "Ollama";
    setSettingsBusy("discovering");
    renderModelActivity(operation);
    var discovered = false;
    try {
        var previousDefault = el("settings-default-model").value;
        var result = await requestWithStop(operation, "/settings/models/discover", { provider: provider });
        if (!result || operation.stopping) {
            operation.detail = "已保留原目录";
            return;
        }
        if (!result.ok || !Array.isArray(result.models) || !result.models.length) {
            throw new Error(result.warning || "未获取到模型，已保留原目录。请检查地址、密钥或手动添加模型。");
        }
        var previous = new Map(currentModelCatalog().map(function (item) { return [item.id, item]; }));
        state.modelCatalog[provider] = (result.models || []).map(function (item) {
            var old = previous.get(item.id);
            return modelCatalogEntry(provider, item.name, old ? (old.nonText ? !old.explicitlyDisabled : old.enabled) : true, "",
                item.supported_endpoint_types || (old && old.supported_endpoint_types) || [], item.non_text_outputs);
        });
        if (provider === "api") {
            var seen = new Set(state.modelCatalog.api.map(function (item) { return item.id; }));
            previous.forEach(function (item) { if (!seen.has(item.id)) state.modelCatalog.api.push(item); });
        }
        renderSettingsModelPicker();
        if (currentModelCatalog().some(function (item) { return item.id === previousDefault && item.enabled; })) {
            el("settings-default-model").value = previousDefault;
        } else {
            var first = currentModelCatalog().find(function (item) { return item.enabled; });
            el("settings-default-model").value = first ? first.id : "";
        }
        discovered = true;
        el("settings-connect-note").textContent = "已获取 " + result.models.length + " 个模型";
        operation.label = "已获取 " + result.models.length + " 个模型";
    } catch (error) {
        operation.failed = true;
        operation.label = "获取失败";
        operation.detail = error.message;
        el("settings-connect-note").textContent = "获取失败：" + error.message;
    } finally {
        operation.finished = true;
        finishModelOperation(operation);
        renderModelActivity(operation);
        setSettingsBusy("");
    }
    if (discovered) {
        markSettingsDirty(false, true);
        if (typeof flushSettingsAutosave === "function") await flushSettingsAutosave();
    }
}

function setAllCurrentModels(enabled) {
    currentModelCatalog().forEach(function (item) { if (!item.nonText) item.enabled = enabled; });
    renderSettingsModelPicker();
    markSettingsDirty(false, true);
}

function addSettingsModel() {
    var raw = el("settings-model-manual").value.trim();
    var provider = currentSettingsProvider();
    if (!raw || /[\s,]/.test(raw)) { toast("请填写单个有效模型 ID", "error"); return; }
    var item = modelCatalogEntry(provider, raw, true);
    if (currentModelCatalog().some(function (entry) { return entry.id === item.id; })) {
        toast("该模型已在列表中", "error"); return;
    }
    state.modelCatalog[provider].push(item);
    if (provider === "ollama") {
        state.settings.ollama.manual_models = (state.settings.ollama.manual_models || []).concat(item.name);
    }
    el("settings-model-manual").value = "";
    renderSettingsModelPicker();
    if (!el("settings-default-model").value) el("settings-default-model").value = item.id;
    markSettingsDirty(false, true);
}

function bindSettingsEvents() {
    bindModelBenchmarkEvents();
    el("btn-stop-model-tests").addEventListener("click", function () { stopModelOperation(); });
    el("btn-dismiss-model-activity").addEventListener("click", function () { el("model-activity").hidden = true; });
    el("btn-model-show-failures").addEventListener("click", function () {
        el("settings-model-tools").open = true;
        el("settings-model-search").value = "";
        el("settings-model-filter").value = state.lastModelTestKind === "adult" ? "adult" : "failed";
        renderSettingsModelPicker();
        el("settings-model-list").scrollTop = 0;
        el("settings-model-tools").scrollIntoView({block: "nearest"});
    });
    el("btn-retest-failed").addEventListener("click", function () {
        var filter = el("settings-model-filter").value;
        if (!["failed", "adult"].includes(filter)) return;
        var rows = visibleSettingsModels(enabledModelsForCurrentProvider());
        runModelTests(filter === "failed" ? "basic" : "adult", new Set(rows.map(function (item) { return item.id; })));
    });
    el("settings-form").addEventListener("submit", saveSettings);
    if (el("btn-settings-retry")) el("btn-settings-retry").addEventListener("click", function () { flushSettingsAutosave(); });
    el("settings-api-profile").addEventListener("change", activateApiProvider);
    el("btn-provider-new").addEventListener("click", newApiProvider);
    el("settings-api-preset").addEventListener("change", function () { applyProviderPreset(false); });
    el("settings-profile-name").addEventListener("input", function () { markSettingsDirty(false); });
    el("btn-model-add").addEventListener("click", addSettingsModel);
    el("settings-model-manual").addEventListener("keydown", function (event) {
        if (event.key === "Enter") { event.preventDefault(); addSettingsModel(); }
    });
    el("btn-settings-refresh").addEventListener("click", function () { loadSettings(true); });
    el("btn-settings-connect").addEventListener("click", connectSettingsProvider);
    el("btn-settings-discover").addEventListener("click", connectSettingsProvider);
    el("btn-test-enabled-models").addEventListener("click", function () {
        testEnabledModels("basic");
    });
    el("btn-test-enabled-nsfw").addEventListener("click", function () {
        testEnabledModels("adult");
    });
    el("btn-model-select-all").addEventListener("click", function () { setAllCurrentModels(true); });
    el("btn-model-select-none").addEventListener("click", function () { setAllCurrentModels(false); });
    el("settings-model-search").addEventListener("input", renderSettingsModelPicker);
    el("settings-model-filter").addEventListener("change", function () {
        el("settings-model-list").scrollTop = 0;
        renderSettingsModelPicker();
    });
    el("settings-model-list").addEventListener("change", function (event) {
        var checkbox = event.target.closest("[data-model-enabled]");
        if (!checkbox) return;
        var item = currentModelCatalog().find(function (entry) {
            return entry.id === checkbox.dataset.modelEnabled;
        });
        if (item && !item.nonText) item.enabled = checkbox.checked;
        renderModelPickerMetadata();
        markSettingsDirty(false, true);
    });
    el("settings-model-list").addEventListener("click", function (event) {
        if (event.target.closest("[data-stop-model-test]")) { stopModelOperation(); return; }
        var nsfwButton = event.target.closest("[data-test-model-nsfw]");
        if (nsfwButton) {
            testModelNsfwAvailability(nsfwButton.dataset.testModelNsfw);
            return;
        }
        var button = event.target.closest("[data-test-model]");
        if (button) testModelAvailability(button.dataset.testModel);
    });
    el("settings-provider").addEventListener("change", function () {
        state.profile = this.value === "ollama" ? "local" : "quality_first";
        if (typeof localStorage !== "undefined") localStorage.setItem("lgt.executionProfile", state.profile);
        state.primaryModel = "";
        if (state.review) state.review.retryModel = "";
        el("settings-model-search").value = "";
        el("settings-model-filter").value = "all";
        el("model-activity").hidden = true;
        renderSettingsModelPicker();
        el("settings-connect-note").textContent = currentModelCatalog().length
            ? "已读取 " + currentModelCatalog().length + " 个模型" : "请连接服务或手动添加模型";
        markSettingsDirty(false, true);
    });
    el("settings-default-model").addEventListener("change", function () {
        if (this.value) {
            state.primaryModel = this.value;
            if (state.review) state.review.retryModel = "";
            state.profile = this.value.startsWith("ollama:") ? "local" : "single_model";
            if (typeof localStorage !== "undefined") {
                localStorage.setItem("lgt.selectedModel", this.value);
                localStorage.setItem("lgt.executionProfile", state.profile);
            }
        }
        markSettingsDirty(false, true);
    });
    ["settings-base-url", "settings-ollama-host"].forEach(function (id) {
        el(id).addEventListener("input", function () {
            markSettingsDirty(true);
        });
    });
    el("settings-disable-thinking").addEventListener("change", function () { markSettingsDirty(true, true); });
    el("settings-api-key").addEventListener("input", function () {
        if (this.value) el("settings-clear-key").checked = false;
        state.settingsSecretError = "";
        if (typeof syncSettingsDirtyState === "function") syncSettingsDirtyState();
        else state.settingsDirty = true;
        updateSettingsControls();
    });
    el("settings-clear-key").addEventListener("change", function () {
        if (this.checked) el("settings-api-key").value = "";
        state.settingsSecretError = "";
        if (typeof syncSettingsDirtyState === "function") syncSettingsDirtyState();
        else state.settingsDirty = true;
        updateSettingsControls();
    });
}
