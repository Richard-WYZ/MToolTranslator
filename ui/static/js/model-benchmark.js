"use strict";

var benchmarkRequest = 0;
var benchmarkStartPending = false;
var benchmarkCancelPending = false;
var benchmarkPollErrors = 0;
var benchmarkLastReport = null;

function benchmarkIsActive() {
    return benchmarkStartPending || benchmarkCancelPending
        || ["starting", "running", "stopping"].includes((state.modelBenchmark || {}).status);
}

function updateBenchmarkView() {
    // The cancel button lives outside the locked settings fieldset.
    if (state.settings && typeof updateSettingsControls === "function") updateSettingsControls();
    if (typeof updateActionStates === "function") updateActionStates();
    renderModelBenchmark();
}

async function loadModelBenchmark() {
    if (benchmarkStartPending || benchmarkCancelPending) return;
    var request = ++benchmarkRequest;
    try {
        var signal = typeof AbortSignal !== "undefined" && AbortSignal.timeout ? AbortSignal.timeout(7000) : undefined;
        var status = await API.get("/settings/benchmark", {signal: signal});
        if (request !== benchmarkRequest) return;
        benchmarkPollErrors = 0;
        state.modelBenchmark = status;
        if (!benchmarkIsActive()) benchmarkLastReport = status.result ? status : null;
    } catch (error) {
        if (request !== benchmarkRequest) return;
        benchmarkPollErrors += 1;
    }
    updateBenchmarkView();
    if (benchmarkIsActive()) scheduleBenchmarkPoll();
}

function scheduleBenchmarkPoll() {
    clearTimeout(state.benchmarkPollingTimer);
    if (!benchmarkIsActive()) return;
    var delay = Math.min(5000, 700 * Math.pow(2, Math.min(benchmarkPollErrors, 3)));
    state.benchmarkPollingTimer = setTimeout(loadModelBenchmark, delay);
}

function benchmarkProgressLabel(status) {
    if (benchmarkPollErrors) return "进度连接中断，正在重试…";
    if (benchmarkCancelPending || status.status === "stopping") return "正在停止评测…";
    if (benchmarkStartPending || status.status === "starting") return "正在准备评测…";
    if (!status.current_model) {
        return status.total && status.completed + (status.skipped || 0) === status.total ? "正在汇总结果…" : "正在准备样本…";
    }
    var labels = {
        ui_save: "界面提示", item_flame_sword: "物品名", system_damage: "数值",
        dialogue_plea: "对话", narrative_rain: "旁白", runtime_tokens: "控制符",
        honorific: "敬称", adult_fidelity: "成人内容", adult_dialogue: "成人对话", adult_control: "成人内容与变量",
    };
    return "正在评测 " + modelLabel(status.current_model) + " · " + (labels[status.current_case] || "翻译样本");
}

function renderModelBenchmark() {
    if (!el("model-benchmark-panel")) return;
    var status = state.modelBenchmark || {status: "idle"};
    var active = benchmarkIsActive();
    var result = !active && status.result;
    var progress = el("benchmark-progress");
    progress.hidden = !active;
    var blocked = Boolean(state.settingsBusy || state.settingsDirty || settingsTaskIsActive());
    el("btn-benchmark-start").disabled = active || blocked
        || !currentModelCatalog().some(function (item) { return item.enabled; });
    var stop = el("btn-benchmark-cancel");
    stop.hidden = !active;
    stop.disabled = Boolean(benchmarkCancelPending || status.status === "stopping");
    stop.textContent = stop.disabled ? "停止中…" : "停止";
    el("benchmark-mode").disabled = active || blocked;
    if (active) {
        var percentage = Math.min(100, Math.max(0, Number(status.percentage || 0)));
        var counts = status.total ? Number(status.completed || 0) + " / " + status.total + " · " : "";
        if (status.skipped) counts += "跳过 " + status.skipped + " · ";
        el("benchmark-progress-value").textContent = counts + percentage.toFixed(1) + "%";
        el("benchmark-progress-bar").style.width = percentage + "%";
        el("benchmark-progress-label").textContent = benchmarkProgressLabel(status);
    }
    var message = "";
    if (!active && benchmarkPollErrors) message = "读取评测进度失败，请刷新后重试。";
    else if (status.status === "error") message = "评测失败，" + (status.error || "请检查模型连接");
    else if (status.status === "cancelled") message = "已停止评测，完成 " + (status.completed || 0) + " / " + (status.total || 0) + " 次";
    if (status.status === "cancelled" && status.skipped) message += "，跳过 " + status.skipped + " 次";
    if (message && result) message += "。下方为上次完整评测结果。";
    var empty = el("benchmark-empty");
    empty.hidden = active || Boolean(result && !message);
    empty.textContent = message || "评测会产生模型用量，可先在模型管理中勾选少量模型。";
    el("benchmark-results").hidden = !result;
    if (result) el("benchmark-results").innerHTML = renderBenchmarkResult(result, status.applied, blocked || benchmarkPollErrors > 0);
}

function renderBenchmarkResult(result, applied, blocked) {
    var rows = (result.results || []).map(function (item) {
        return '<tr><td><strong>' + escapeHtml(modelLabel(item.model)) + '</strong><small>'
            + escapeHtml(protocolLabel(item.protocol)) + '</small></td><td>'
            + Number(item.quality_score || 0).toFixed(1) + '</td><td>'
            + Number(item.speed_score || 0).toFixed(1) + '</td><td>'
            + Number(item.balanced_score || 0).toFixed(1) + '</td><td>'
            + benchmarkReliability(item) + '</td><td>'
            + (item.nsfw_supported ? Number(item.nsfw_score || 0).toFixed(1) : "不通过") + '</td></tr>';
    }).join("");
    var recommendations = result.recommendations || {};
    var strategies = [
        ["quality", "最佳效果", "质量最高，速度作为同分条件"],
        ["efficiency", "最佳效率", "质量合格范围内优先速度"],
        ["balanced", "综合最佳", "质量 65% + 速度 35%"],
        ["nsfw", "成人内容", "综合主路由 + 独立 NSFW 主备模型"],
    ];
    var cards = strategies.map(function (entry) {
        var profile = (recommendations.profiles || {})[entry[0]] || {};
        var selected = applied && applied.strategy === entry[0];
        return '<article class="benchmark-card' + (selected ? " selected" : "") + '"><div><strong>'
            + entry[1] + (selected ? " · 已应用" : "") + '</strong><span>' + entry[2] + '</span></div>'
            + '<p>主模型：' + escapeHtml(modelLabel(profile.primary_model || "—"))
            + '<br>快速：' + escapeHtml(modelLabel(profile.fast_model || "—"))
            + '<br>质量修复：' + escapeHtml(modelLabel(profile.quality_model || "—"))
            + '<br>NSFW：' + escapeHtml(modelLabel(profile.sensitive_model || "—"))
            + ' → ' + escapeHtml(modelLabel(profile.sensitive_fallback_model || "—")) + '</p>'
            + '<button type="button" class="btn btn-secondary btn-sm" data-apply-benchmark="'
            + entry[0] + '"' + (blocked || result.stale || selected || recommendations.auto_applicable === false ? " disabled" : "") + '>应用此方案</button></article>';
    }).join("");
    var warning = result.stale ? "连接、密钥、协议或模型列表已变化，请重新评测后再应用。"
        : recommendations.warning || "方案只推荐通过可靠性检查的模型。";
    var mode = {quick: "快速", standard: "标准", deep: "深度"}[result.mode] || "标准";
    return '<div class="benchmark-meta"><span>' + mode
        + ' · ' + (result.results || []).length + ' 个模型 · ' + formatDuration(result.elapsed_seconds)
        + (result.completed != null ? ' · 已测 ' + Number(result.completed) + ' 次' : '')
        + (result.skipped ? ' · 跳过 ' + Number(result.skipped) + ' 次' : '')
        + '</span><span>' + escapeHtml(warning) + '</span></div><div class="benchmark-table-wrap">'
        + '<table class="benchmark-table"><thead><tr><th>模型</th><th>质量</th><th>速度</th><th>综合</th><th>可靠性</th><th>NSFW</th></tr></thead><tbody>'
        + rows + '</tbody></table></div><div class="benchmark-cards">' + cards + '</div>';
}

function protocolLabel(protocol) {
    return { responses: "Responses", messages: "Messages", chat_completions: "Chat", ollama: "Ollama" }[protocol] || protocol || "自动";
}

function benchmarkReliability(item) {
    var rate = Math.round(Number(item.success_rate || 0) * 100);
    var hint = item.reason_label ? '<small title="' + escapeHtml(item.reason_detail || "") + '">'
        + escapeHtml(item.reason_label) + (item.http_status ? ' · HTTP ' + Number(item.http_status) : '')
        + (item.skipped_samples ? ' · 跳过 ' + Number(item.skipped_samples) + ' 次' : '') + '</small>' : "";
    return '<span class="health-badge ' + (item.qualified ? "good" : "bad") + '">'
        + rate + '% · ' + Number(item.critical_failures || 0) + ' 严重</span>' + hint;
}

function benchmarkPath(endpoint, taskId) {
    return endpoint + (taskId ? "?task_id=" + encodeURIComponent(taskId) : "");
}

function setBenchmarkResponse(status) {
    if (benchmarkLastReport && !status.result && ["cancelled", "error"].includes(status.status)) {
        status.result = benchmarkLastReport.result;
        status.applied = benchmarkLastReport.applied;
    }
    state.modelBenchmark = status;
    updateBenchmarkView();
    scheduleBenchmarkPoll();
}

async function startModelBenchmark() {
    if (benchmarkIsActive() || state.settingsBusy || settingsTaskIsActive()) return;
    if (state.settingsDirty) {
        toast("请先保存模型与协议设置", "error");
        return;
    }
    var models = currentModelCatalog().filter(function (item) { return item.enabled; }).map(function (item) { return item.id; });
    if (!models.length) { toast("请先启用至少一个模型", "error"); return; }
    var mode = el("benchmark-mode").value;
    var taskId = window.crypto?.randomUUID?.().replace(/-/g, "") || "";
    var request = ++benchmarkRequest;
    benchmarkStartPending = true;
    benchmarkPollErrors = 0;
    benchmarkLastReport = state.modelBenchmark?.result ? state.modelBenchmark : null;
    state.modelBenchmark = {status: "starting", task_id: taskId, total: models.length * ({quick: 6, deep: 30}[mode] || 10)};
    updateBenchmarkView();
    var response;
    try {
        response = await API.post(benchmarkPath("/settings/benchmark/start", taskId), {
            provider: currentSettingsProvider(), models: models, mode: mode,
        });
    } catch (error) {
        if (request !== benchmarkRequest) return;
        response = { status: "error", error: error.message };
        toast(error.message, "error");
    }
    if (request !== benchmarkRequest) return;
    benchmarkStartPending = false;
    if (benchmarkCancelPending) {
        // Older webviews cannot mint an ID before the server replies.
        benchmarkCancelPending = false;
        state.modelBenchmark = response;
        if (benchmarkIsActive()) return cancelModelBenchmark();
    }
    setBenchmarkResponse(response);
}

async function cancelModelBenchmark() {
    var status = state.modelBenchmark || {};
    if (!benchmarkIsActive() || benchmarkCancelPending || status.status === "stopping") return;
    benchmarkCancelPending = true;
    benchmarkPollErrors = 0;
    updateBenchmarkView();
    if (benchmarkStartPending && !status.task_id) return;
    benchmarkStartPending = false;
    var request = ++benchmarkRequest;
    try {
        var response = await API.post(benchmarkPath("/settings/benchmark/cancel", status.task_id), {});
        if (request !== benchmarkRequest) return;
        benchmarkCancelPending = false;
        setBenchmarkResponse(response);
    } catch (error) {
        if (request !== benchmarkRequest) return;
        benchmarkCancelPending = false;
        toast("停止请求失败，正在重新获取进度", "error");
        await loadModelBenchmark();
    }
}

async function applyModelBenchmark(strategy) {
    if (benchmarkIsActive() || benchmarkPollErrors || state.settingsDirty || state.settingsBusy
        || settingsTaskIsActive() || state.modelBenchmark?.result?.stale) return;
    try {
        var response = await API.post("/settings/benchmark/apply", { strategy: strategy });
        state.settings = response.settings;
        state.settingsDirty = false;
        state.settingsConnectionDirty = false;
        initializeModelCatalog();
        await Promise.all([loadModels(false), loadModelBenchmark()]);
        renderSettings();
        toast("已应用评测方案", "success");
    } catch (error) {
        toast(error.message, "error");
    }
}

function bindModelBenchmarkEvents() {
    el("btn-benchmark-start").addEventListener("click", startModelBenchmark);
    el("btn-benchmark-cancel").addEventListener("click", cancelModelBenchmark);
    el("benchmark-results").addEventListener("click", function (event) {
        var button = event.target.closest("[data-apply-benchmark]");
        if (button) applyModelBenchmark(button.dataset.applyBenchmark);
    });
}
