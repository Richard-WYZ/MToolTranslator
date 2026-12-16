"use strict";

var modelCatalogFlights = new Map();

function modelCatalogContext() {
    var settings = state.settings || {}, api = settings.api || {}, ollama = settings.ollama || {};
    return JSON.stringify([settings.active_api_profile || "", settings.default_model || "", api.preset || "", api.base_url || "", api.style || "", api.models || [], api.disabled_models || [], api.model_protocols || {}, api.protocol_mode || "", api.model_endpoints || {}, api.disable_thinking, ollama.host || "", ollama.disabled_models || []]);
}

function loadModels(showNotice, options) {
    options = options || {};
    var local = Boolean(showNotice || options.discoverLocal);
    var refresh = Boolean(showNotice || options.refresh);
    var context = modelCatalogContext();
    var key = context + (local ? ":local" : ":configured") + (refresh ? ":refresh" : "");
    if (modelCatalogFlights.has(key)) return modelCatalogFlights.get(key);
    var promise = fetchModelCatalog(context, local, refresh, showNotice).finally(function () {
        if (modelCatalogFlights.get(key) === promise) modelCatalogFlights.delete(key);
    });
    modelCatalogFlights.set(key, promise);
    return promise;
}

async function refreshTranslationModels() {
    if (modelTestsAreBlocked()) return;
    var operation = newModelOperation("refresh");
    if (!operation) return;
    el("translation-refresh").hidden = false;
    el("translation-refresh-label").textContent = "正在刷新模型目录…";
    el("btn-stop-refresh").disabled = false;
    el("btn-refresh-models").disabled = true;
    try {
        await fetchModelCatalog(modelCatalogContext(), true, true, true, operation);
    } finally {
        finishModelOperation(operation);
        el("translation-refresh").hidden = true;
        el("btn-refresh-models").disabled = false;
        if (state.settings) updateSettingsControls();
    }
}

async function fetchModelCatalog(context, local, refresh, showNotice, operation) {
    try {
        if (local && !(state.runtime && state.runtime.providers && state.runtime.providers.ollama && state.runtime.providers.ollama.configured)) {
            el("local-profile-note").textContent = "正在检测本地模型…";
        }
        var path = "/models" + (local ? "?discover_local=true&refresh=" + (refresh ? "true" : "false") : "");
        var payload = operation ? await requestWithStop(operation, path) : await API.get(path);
        if (!payload || operation?.stopping) return;
        // A provider may have changed while an optional local probe was running.
        if (context !== modelCatalogContext()) return loadModels(false);
        state.models = (payload.models || []).filter(function (model) { return model.enabled !== false; });
        state.runtime = payload.runtime || {};
        state.modelDiscovery = payload.discovery || {};
        if (state.settings?.api && state.modelDiscovery.non_text_outputs) {
            state.settings.api.non_text_outputs = state.modelDiscovery.non_text_outputs;
            if (!state.settingsDirty && state.settingsBusy === "loading") state.deferredModelCatalog = true;
        }
        configureProfiles();
        renderProfile();
        if (state.page === "review") populateAIReviewModels();
        if (state.settings && !state.settingsDirty && !state.settingsBusy) {
            initializeModelCatalog();
            renderSettings();
        }
        if (showNotice) toast("模型与提供方状态已刷新", "success");
    } catch (error) {
        toast(error.message, "error");
    }
}

function configureProfiles() {
    var profiles = (state.runtime && state.runtime.profiles) || [];
    profiles.forEach(function (profile) {
        var card = document.querySelector('[data-profile-card="' + profile.id + '"]');
        if (!card) return;
        card.classList.toggle("unavailable", !profile.available);
        card.querySelector("input").disabled = !profile.available;
    });
    var ollama = state.runtime && state.runtime.providers && state.runtime.providers.ollama;
    el("local-profile-note").textContent = ollama && ollama.configured
        ? ollama.model_count + " 个本地模型可用"
        : ollama && ollama.discovery_pending ? "正在检测本地模型…"
        : ollama && ollama.discovery_checked === false ? "本地模型尚未检测"
        : ollama && ollama.discovery_failed ? "Ollama 当前未连接"
        : ollama && ollama.cached_model_count ? "本地目录需要刷新，上次发现 " + ollama.cached_model_count + " 个模型"
        : ollama && ollama.discovery_checked ? "Ollama 已连接，尚未安装模型"
        : "本地模型尚未检测";

    var saved = localStorage.getItem("lgt.executionProfile");
    var preferLocal = saved === "local" || (!saved && state.runtime.default_provider === "ollama");
    var candidate = profiles.find(function (profile) { return profile.id === saved && profile.available; });
    if (preferLocal) candidate = profiles.find(function (profile) { return profile.id === "local"; });
    if (!candidate) candidate = profiles.find(function (profile) { return profile.id === "quality_first" && profile.available; });
    if (!candidate) candidate = profiles.find(function (profile) { return profile.available; });
    if (candidate) state.profile = candidate.id;
    all('input[name="execution-profile"]').forEach(function (input) { input.checked = input.value === state.profile; });
}

function modelsForProvider(provider) {
    return state.models.filter(function (model) { return model.provider === provider; });
}

function runtimeProfile(profileId) {
    var profiles = (state.runtime && state.runtime.profiles) || [];
    return profiles.find(function (profile) { return profile.id === profileId; }) || null;
}

function isCloudOllama(item) {
    return Boolean(item && (item.cloud || item.remote_model || item.remote_host || /[:-]cloud$/i.test(item.id || item.name || "")));
}

function fillModelSelect(select, models, selected, allowEmpty) {
    select.innerHTML = "";
    if (allowEmpty) {
        var empty = document.createElement("option");
        empty.value = "";
        empty.textContent = "不启用";
        select.appendChild(empty);
    }
    if (!models.length && !allowEmpty) {
        var unavailable = document.createElement("option");
        unavailable.value = "";
        unavailable.textContent = "没有可用模型";
        select.appendChild(unavailable);
        return;
    }
    var groups = {};
    models.forEach(function (model) {
        var provider = model.provider || "other";
        if (!groups[provider]) {
            groups[provider] = document.createElement("optgroup");
            groups[provider].label = provider === "api" ? activeApiProviderName() : "Ollama";
            select.appendChild(groups[provider]);
        }
        var option = document.createElement("option");
        option.value = model.id || model.name;
        option.textContent = (model.display_name || modelLabel(model.name))
            + (provider === "ollama" && isCloudOllama(model) ? " · 云模型" : "")
            + (model.manual ? " · 手动添加" : "");
        groups[provider].appendChild(option);
    });
    var values = models.map(function (model) { return model.id || model.name; });
    if (values.includes(selected) || (allowEmpty && selected === "")) select.value = selected;
}

function populateModelSelectors() {
    var primary = el("model-select");
    var apiModels = modelsForProvider("api");
    var localModels = modelsForProvider("ollama");
    var current = state.profile === "quality_first"
        ? selectedModel()
        : state.primaryModel || localStorage.getItem("lgt.selectedModel") || primary.value || (state.runtime && state.runtime.default_model) || "";
    var visible = state.profile === "local" ? localModels : apiModels;
    var visibleIds = visible.map(function (model) { return model.id || model.name; });
    if (!visibleIds.includes(current)) {
        var configured = state.runtime && state.runtime.default_model;
        current = visibleIds.includes(configured)
            ? configured
            : visibleIds.includes("api:qwen3.7-plus")
                ? "api:qwen3.7-plus"
                : visibleIds[0] || "";
    }
    var defaultProfile = runtimeProfile("quality_first");
    var defaultId = defaultProfile && defaultProfile.primary_model;
    fillModelSelect(primary, visible.map(function (model) {
        if (model.id !== defaultId || !defaultProfile.available) return model;
        return Object.assign({}, model, { display_name: modelLabel(model.id) + "（当前默认）" });
    }), current, false);
    var connection = state.settings && state.settings.api || {};
    var routeKey = JSON.stringify([state.settings && state.settings.active_api_profile, connection.base_url]);
    ["fast-model", "sensitive-model", "quality-model"].forEach(function (id) {
        var select = el(id);
        var selection = state.customRouteKey === routeKey ? select.value : "";
        fillModelSelect(select, apiModels, selection, true);
    });
    state.customRouteKey = routeKey;
}

function changePrimaryModel(value) {
    var profile = runtimeProfile("quality_first");
    if (state.profile === "quality_first" && profile && value !== profile.primary_model) {
        state.profile = "single_model";
        el("translation-options").querySelector('input[value="single_model"]').checked = true;
    }
    state.primaryModel = value;
    localStorage.setItem("lgt.selectedModel", value);
    state.review.retryModel = "";
    renderProfile();
}

function translationModelReady() {
    var profile = runtimeProfile(state.profile);
    return Boolean(profile && profile.available && selectedModel() && el("model-select").value);
}

function selectedModel() {
    if (state.profile === "quality_first") {
        var profile = runtimeProfile("quality_first");
        return profile && profile.primary_model || "api:qwen3.7-plus";
    }
    return el("model-select").value;
}

function profileOptions() {
    if (state.profile !== "custom") return {};
    return {
        protocol: el("custom-protocol").value,
        json_batch_size: Number(el("custom-batch-size").value),
        max_batch_chars: Number(el("custom-max-chars").value),
        api_concurrency: Number(el("custom-concurrency").value),
        api_parallel_enabled: true,
        api_event_driven_enabled: true,
        api_adaptive_concurrency_enabled: true,
        api_model_routing_enabled: Boolean(el("fast-model").value || el("quality-model").value),
        api_fast_model: el("fast-model").value,
        api_quality_model: el("quality-model").value,
        api_sensitive_routing_enabled: Boolean(el("sensitive-model").value),
        api_sensitive_model: el("sensitive-model").value,
    };
}

function renderProfile() {
    var protocolSelect = el("custom-protocol");
    protocolSelect.querySelector('option[value="json"]').textContent = "JSON（推荐）";
    protocolSelect.querySelector('option[value="line"]').textContent = "Line（实验性）";
    if (!protocolSelect.dataset.defaultApplied) {
        protocolSelect.value = "json";
        protocolSelect.dataset.defaultApplied = "true";
    }
    all(".profile-card").forEach(function (card) {
        card.classList.toggle("selected", card.dataset.profileCard === state.profile);
    });
    if (runtimeProfile(state.profile)?.available) localStorage.setItem("lgt.executionProfile", state.profile);
    populateModelSelectors();
    var primary = el("model-select");
    var quality = state.profile === "quality_first";
    primary.disabled = !primary.value;
    el("advanced-config").style.display = state.profile === "custom" ? "block" : "none";
    if (state.profile === "custom") el("advanced-config").open = true;
    var descriptions = {
        quality_first: "使用当前提供商可用的模型或已应用的测试策略。",
        single_model: "整个任务只使用这个 API 模型。",
        local: "使用当前 Ollama 服务，选择云模型时会联网。",
        custom: "此模型用于普通文本；其他模型在高级配置中选择。",
    };
    var profile = runtimeProfile(state.profile);
    var ready = translationModelReady();
    el("model-help").hidden = ready && quality && (profile.routes || []).length <= 1;
    el("model-help").textContent = !ready
        ? (state.profile === "local" ? el("local-profile-note").textContent + "，请检查本地服务或切换方案。"
            : "打开模型设置，连接 API 并选择默认模型，或使用本地 Ollama。")
        : quality && profile.description || descriptions[state.profile] || "";
    el("btn-open-settings").classList.toggle("btn-primary", !ready);
    el("btn-open-settings").classList.toggle("btn-secondary", ready);
    el("btn-open-settings").classList.toggle("icon-only", ready);
    el("model-setup-label").hidden = ready;
    el("profile-step-state").textContent = profile ? profile.name : state.profile;
    // A late local discovery response should not reset an unrelated API preflight.
    var signature = JSON.stringify([modelCatalogContext(), state.profile, selectedModel(), profileOptions(), profile, ready]);
    if (state.profileSignature !== signature) {
        state.profileSignature = signature;
        invalidatePreflight();
    } else updateActionStates();
}

function effectiveRoutes() {
    var primary = selectedModel();
    if (state.profile === "quality_first") {
        var qualityProfile = runtimeProfile("quality_first");
        if (qualityProfile && Array.isArray(qualityProfile.routes)) return qualityProfile.routes;
        return [{ role: "普通文本", model: primary }];
    }
    if (state.profile === "custom") {
        var options = profileOptions();
        var routes = [{ role: "普通文本", model: primary }];
        if (options.api_fast_model) routes.unshift({ role: "短标签", model: options.api_fast_model });
        if (options.api_sensitive_model) routes.push({ role: "敏感文本", model: options.api_sensitive_model });
        if (options.api_quality_model) routes.push({ role: "质量修复", model: options.api_quality_model });
        return routes;
    }
    return [{ role: "全部文本", model: primary }];
}

function renderRouteMap() {
    var routes = effectiveRoutes();
    el("route-map").innerHTML = routes.map(function (route) {
        return '<span class="route-chip"><b>' + escapeHtml(route.role) + '</b><span>' + escapeHtml(modelLabel(route.model) || "未选择") + "</span></span>";
    }).join("");
    var model = state.runMode === "saved" && state.projectModel || selectedModel() || "";
    var isLocal = model.startsWith("ollama:");
    var cloud = isLocal && isCloudOllama(state.models.find(function (entry) { return entry.id === model; }) || {id: model});
    var provider = activeApiProviderName();
    el("top-provider").textContent = state.projectConnectionChanged && state.runMode === "saved" ? "连接已切换"
        : isLocal ? (cloud ? "Ollama 云端" : "Ollama") : !translationModelReady() ? "配置模型"
        : provider === "联网 API" ? provider : provider + " · API";
}

function invalidatePreflight() {
    state.runConsent = "";
    state.preflight = null;
    el("preflight-state").textContent = "开始时自动检查";
    el("preflight-empty").textContent = "尚未检查";
    el("preflight-empty").hidden = false;
    el("preflight-result").hidden = true;
    updateActionStates();
    renderRouteMap();
}
