"use strict";

var pendingProviderLogin = null;
var failedPreset = "";

function showConnectionMessage(text, kind, retryPreset) {
    failedPreset = retryPreset || "";
    var panel = el("connection-feedback");
    panel.hidden = !text;
    panel.dataset.kind = kind || "";
    el("connection-message").textContent = text;
    el("btn-configure-failed").hidden = !failedPreset;
    el("btn-use-connection").hidden = kind !== "success";
    el("login-link").hidden = !pendingProviderLogin;
    el("btn-cancel-login").hidden = !pendingProviderLogin;
    el("quick-connect-spinner").hidden = !text || Boolean(kind) || !["connecting", "authorizing"].includes(state.settingsBusy);
}

function syncConnectionControls(blocked) {
    all(".quick-actions button").forEach(function (node) { node.disabled = blocked; });
    el("setup-inputs").disabled = blocked;
    el("btn-submit-setup").disabled = blocked;
    el("btn-cancel-setup").disabled = blocked;
    el("btn-configure-failed").disabled = blocked;
}

function setupPresets() {
    return [{id: "ollama", name: "Ollama", base_url: "http://127.0.0.1:11434"}]
        .concat((state.settings || {}).provider_presets || []);
}

function setupSupportsKeyless(preset, url) {
    if (!["lmstudio", "magpie", "local_openai"].includes(preset)) return false;
    try {
        var parsed = new URL(url);
        return ["http:", "https:"].includes(parsed.protocol)
            && /^(localhost|\[::1\]|127\.\d+\.\d+\.\d+)$/.test(parsed.hostname)
            && !parsed.username && !parsed.password && !parsed.search && !parsed.hash;
    } catch (error) { return false; }
}

function updateSetupFields(changed) {
    var preset = el("setup-preset").value;
    var spec = setupPresets().find(function (item) { return item.id === preset; });
    if (!spec) return;
    if (changed) {
        el("setup-url").value = spec.base_url || "";
        el("setup-key").value = "";
        el("setup-model").value = "";
    }
    var optional = setupSupportsKeyless(preset, el("setup-url").value);
    var manual = Boolean(el("setup-model").value.trim());
    el("setup-key-field").hidden = preset === "ollama";
    el("setup-key").required = !optional && preset !== "ollama";
    el("setup-key-label").textContent = optional ? "访问令牌（可选）" : "API 密钥";
    el("btn-submit-setup").textContent = manual ? "保存并使用" : "保存并获取模型";
    el("setup-help").textContent = manual ? "直接保存模型 ID，跳过目录检查。"
        : preset === "magpie" ? "本机可直接使用 Magpie 的模型组和已登录账号。"
        : preset === "ollama" ? "请先启动 Ollama，云模型使用 Ollama 客户端的登录状态。"
        : preset === "lmstudio" ? "请在 LM Studio 的 Developer 页面启动服务。"
        : "自动读取模型目录，连接成功后在本机保存。";
}

function closeConnectionSetup() {
    el("connection-setup").hidden = true;
    el("btn-setup-manual").setAttribute("aria-expanded", "false");
    el("setup-key").value = "";
    el("setup-model").value = "";
    showConnectionMessage("");
}

function openConnectionSetup(preset) {
    var select = el("setup-preset");
    select.innerHTML = setupPresets().map(function (item) {
        return '<option value="' + escapeHtml(item.id) + '">' + escapeHtml(item.name) + '</option>';
    }).join("");
    select.value = preset || "openai";
    el("connection-setup").hidden = false;
    el("btn-setup-manual").setAttribute("aria-expanded", "true");
    showConnectionMessage("");
    updateSetupFields(true);
    select.focus();
}

async function prepareConnection() {
    if (state.settingsBusy || settingsTaskIsActive() || benchmarkIsActive()) return false;
    if (settingsHasSecretEdits()) {
        showConnectionMessage("当前连接有尚未保存的密钥，请先保存或清空输入。", "error");
        return false;
    }
    if (!await flushSettingsAutosave()) {
        showConnectionMessage("当前连接的设置尚未保存，请先处理下方提示。", "error");
        return false;
    }
    return !state.settingsBusy;
}

async function applyConnection(result) {
    var settings = result.settings;
    state.settings = settings;
    state.settingsApiProfileId = settings.active_api_profile;
    state.settingsDirty = state.settingsConnectionDirty = false;
    resetSettingsAutosave();
    state.primaryModel = settings.default_model || "";
    state.profile = settings.provider === "ollama" ? "local" : "single_model";
    localStorage.setItem("lgt.executionProfile", state.profile);
    localStorage.setItem("lgt.selectedModel", state.primaryModel);
    state.review.retryModel = "";
    state.modelBenchmark = null;
    el("settings-model-search").value = "";
    el("settings-model-filter").value = "all";
    el("model-activity").hidden = true;
    el("settings-model-manual").value = "";
    loadPersistedModelStatuses();
    await loadModels(false, {discoverLocal: settings.provider === "ollama", refresh: true});
    initializeModelCatalog();
    renderSettings();
    invalidatePreflight();
    closeConnectionSetup();
    el("settings-connection-detail").open = false;
    var name = settings.provider === "ollama" ? "Ollama" : activeApiProviderName();
    showConnectionMessage(result.warning || "已启用 " + name + " · " + modelLabel(state.primaryModel),
        result.warning ? "warning" : "success");
    await loadModelBenchmark();
}

async function connectQuickly(payload, manual) {
    if (!await prepareConnection()) return;
    var operation = newModelOperation("quick");
    if (!operation) return;
    if (!manual) closeConnectionSetup();
    setSettingsBusy("connecting");
    var stop = el("btn-stop-quick-connect");
    stop.hidden = Boolean(payload.model);
    stop.disabled = false;
    var service = setupPresets().find(function (item) { return item.id === payload.preset; });
    showConnectionMessage(payload.model ? "正在保存模型…" : "正在连接 " + (service?.name || "") + "，获取模型目录…");
    try {
        var result = await requestWithStop(operation, "/settings/quick-connect", payload);
        if (!result) { showConnectionMessage("已停止连接，当前配置已保留", "stopped"); return; }
        stop.hidden = true;
        await applyConnection(result);
    } catch (error) {
        showConnectionMessage(error.message, "error", manual ? "" : payload.preset);
    } finally {
        stop.hidden = true;
        finishModelOperation(operation);
        setSettingsBusy("");
    }
}

function releaseLogin() {
    if (pendingProviderLogin) clearTimeout(pendingProviderLogin.timer);
    pendingProviderLogin = null;
    el("login-link").removeAttribute("href");
    el("login-link").hidden = true;
    el("btn-cancel-login").hidden = true;
}

async function cancelProviderLogin() {
    var login = pendingProviderLogin;
    if (!login) return;
    releaseLogin();
    try {
        await API.post("/settings/login/cancel", {login_id: login.id});
        showConnectionMessage("已取消登录，当前连接已保留", "stopped");
    } catch (error) { showConnectionMessage(error.message, "error"); }
    finally { setSettingsBusy(""); }
}

async function pollProviderLogin(login) {
    if (pendingProviderLogin !== login) return;
    try {
        var data = await API.post("/settings/login/status", {login_id: login.id});
        if (pendingProviderLogin !== login) return;
        if (data.status === "pending" || data.status === "exchanging") {
            if (Date.now() >= login.expires) return cancelProviderLogin();
            login.timer = setTimeout(function () { pollProviderLogin(login); }, 1100);
            return;
        }
        releaseLogin();
        if (data.status !== "ready") throw new Error(data.message || "授权已结束，请重试");
        showConnectionMessage("授权成功，正在获取模型…");
        var result = await API.post("/settings/login/finish", {login_id: login.id});
        await applyConnection(result);
    } catch (error) {
        if (pendingProviderLogin && pendingProviderLogin !== login) return;
        releaseLogin();
        showConnectionMessage(error.message, "error");
    }
    if (!pendingProviderLogin) setSettingsBusy("");
}

async function loginOpenRouter() {
    if (!await prepareConnection()) return;
    closeConnectionSetup();
    setSettingsBusy("authorizing");
    try {
        var response = await API.post("/settings/login/start", {});
        var target = new URL(response.url);
        if (target.origin !== "https://openrouter.ai" || target.pathname !== "/auth") throw new Error("授权地址无效");
        var login = pendingProviderLogin = {
            id: response.login_id, expires: Date.now() + response.expires_in * 1000,
        };
        el("login-link").href = target.href;
        showConnectionMessage("请在浏览器中完成 OpenRouter 授权，成功后会在本机保存连接。");
        var bridge = window.pywebview && window.pywebview.api;
        if (bridge && typeof bridge.open_provider_login === "function") {
            await bridge.open_provider_login(target.href).catch(function () { return false; });
        } else {
            window.open(target.href, "_blank", "noopener,noreferrer");
        }
        pollProviderLogin(login);
    } catch (error) {
        releaseLogin();
        showConnectionMessage(error.message, "error");
        setSettingsBusy("");
    }
}

function bindConnectionEvents() {
    el("btn-stop-quick-connect").addEventListener("click", stopModelOperation);
    // Keep the active profile usable while the user tries a different host.
    // A pasted address must never carry the old connection's saved key.
    el("settings-base-url").addEventListener("change", function () {
        var api = state.settings?.api || {}, proposed = this.value.trim();
        if (!api.base_url || !api.api_key_configured || !proposed
            || state.settingsApiProfileId !== state.settings.active_api_profile) return;
        try {
            if (new URL(api.base_url).origin === new URL(proposed).origin) return;
        } catch (error) { return; }
        this.value = api.base_url;
        markSettingsDirty(true, true);
        var matched = setupPresets().find(function (spec) {
            return spec.base_url && spec.base_url.replace(/\/+$/, "") === proposed.replace(/\/+$/, "");
        });
        var protocol = ["anthropic", "responses"].includes(api.style) ? api.style : "openai";
        openConnectionSetup(matched ? matched.id : protocol);
        el("setup-url").value = proposed;
        updateSetupFields(false);
        showConnectionMessage("服务主机已变化，请在这里添加新连接。原配置和密钥已保留。", "warning");
        el("setup-url").focus();
    });
    all("[data-connect]").forEach(function (node) {
        node.addEventListener("click", function () { connectQuickly({preset: node.dataset.connect}, false); });
    });
    el("btn-setup-manual").addEventListener("click", function () {
        if (el("connection-setup").hidden) openConnectionSetup();
        else closeConnectionSetup();
    });
    el("btn-configure-failed").addEventListener("click", function () { openConnectionSetup(failedPreset); });
    el("btn-cancel-setup").addEventListener("click", closeConnectionSetup);
    el("btn-login-openrouter").addEventListener("click", loginOpenRouter);
    el("btn-cancel-login").addEventListener("click", cancelProviderLogin);
    el("setup-preset").addEventListener("change", function () { updateSetupFields(true); });
    ["setup-url", "setup-model"].forEach(function (id) {
        el(id).addEventListener("input", function () { updateSetupFields(false); });
    });
    el("connection-setup").addEventListener("submit", function (event) {
        event.preventDefault();
        connectQuickly({
            preset: el("setup-preset").value, base_url: el("setup-url").value.trim(),
            api_key: el("setup-key").value.trim(), model: el("setup-model").value.trim(),
        }, true);
    });
}
