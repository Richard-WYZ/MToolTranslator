"use strict";

var benchmarkRequest = 0;
var benchmarkStartPending = false;
var benchmarkCancelPending = false;
var benchmarkPollErrors = 0;
var benchmarkLastReport = null;
var benchmarkSelection = new Set();
var benchmarkConnection = "";
var benchmarkPickerStamp = "";

function benchmarkCandidates() {
    var settings = state.settings || {}, provider = currentSettingsProvider();
    var connection = JSON.stringify([provider, settings.active_api_profile || "",
        provider === "api" ? settings.api?.base_url : settings.ollama?.host]);
    var catalog = currentModelCatalog().filter(function (item) { return item.enabled && !item.nonText; });
    var ids = catalog.map(function (item) { return item.id; });
    if (benchmarkConnection !== connection) {
        benchmarkConnection = connection;
        benchmarkSelection.clear();
        if (ids.length === 1) benchmarkSelection.add(ids[0]);
    }
    benchmarkSelection.forEach(function (id) { if (!ids.includes(id)) benchmarkSelection.delete(id); });
    return ids;
}

function benchmarkBudget() {
    return typeof translationBudget === "function" ? translationBudget() : {};
}

function benchmarkScope(mode, count) {
    var single = mode === "quick", repeats = mode === "deep" ? 3 : 1;
    return {samples: count * repeats * (single ? 6 : 40), requests: count * repeats * (single ? 6 : 2)};
}

function renderBenchmarkPicker(locked) {
    var ids = benchmarkCandidates(), selected = Array.from(benchmarkSelection);
    var add = el("benchmark-add"), list = el("benchmark-selected");
    var stamp = JSON.stringify([ids, selected, locked]);
    if (stamp !== benchmarkPickerStamp && add && add.replaceChildren) {
        benchmarkPickerStamp = stamp;
        add.replaceChildren(new Option(ids.length ? "添加评测模型…" : "请先启用模型", ""));
        ids.forEach(function (id) {
            if (!benchmarkSelection.has(id)) add.add(new Option(modelLabel(id), id));
        });
        add.disabled = locked || ids.length === selected.length;
        list.replaceChildren();
        selected.forEach(function (id) {
            var button = document.createElement("button");
            button.type = "button";
            button.className = "btn btn-ghost btn-sm";
            button.textContent = modelLabel(id) + "  ×";
            button.title = button.ariaLabel = "移除 " + id;
            button.disabled = locked;
            button.dataset.removeModel = id;
            list.appendChild(button);
        });
        el("btn-benchmark-all").disabled = locked || selected.length === ids.length;
        el("btn-benchmark-all").textContent = "全选 (" + ids.length + ")";
        el("btn-benchmark-clear").disabled = locked || !selected.length;
    }
    var btn = el("btn-benchmark-start"), plan = el("benchmark-plan");
    btn.disabled = locked || !selected.length;
    btn.textContent = selected.length ? "开始评测 (" + selected.length + ")" : "开始评测";
    if (!plan) return;
    if (!selected.length) {
        plan.textContent = "只向所选模型发送自拟样本，含成人内容。选择模型后显示预计用量。";
        return;
    }
    var scope = benchmarkScope(el("benchmark-mode").value, selected.length);
    try {
        var budget = benchmarkBudget(), limits = [];
        if (budget.max_requests) limits.push(budget.max_requests + " 次请求");
        if (budget.max_tokens) limits.push(budget.max_tokens.toLocaleString("zh-CN") + " Token");
        if (budget.max_cost) limits.push("金额 " + budget.max_cost);
        plan.textContent = "共 " + scope.samples + " 条自拟样本（含成人内容），预计首轮 " + scope.requests
            + " 次请求，补译和协议重试另计。用量上限 " + (limits.join(" / ") || "不限")
            + "，可在翻译任务中调整。";
    } catch (error) {
        btn.disabled = true;
        plan.textContent = error.message;
    }
}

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
        batch: "批量翻译", batch_retry: "补译缺失或错误项",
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
    renderBenchmarkPicker(active || blocked);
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
    else if (status.status === "cancelled") message = "已停止评测，完成 " + (status.completed || 0) + " / " + (status.total || 0) + " 条";
    if (status.status === "cancelled" && status.skipped) message += "，跳过 " + status.skipped + " 条";
    if (message && result) message += "。下方为上次完整评测结果。";
    var empty = el("benchmark-empty");
    empty.hidden = active || !message;
    empty.textContent = message;
    el("benchmark-results").hidden = !result;
    if (result) el("benchmark-results").innerHTML = renderBenchmarkResult(result, status.applied, blocked || benchmarkPollErrors > 0);
}

function benchmarkRate(value) {
    return value == null ? "—" : Number(value * 100).toFixed(1).replace(/\.0$/, "") + "%";
}

function benchmarkUsage(item, budget) {
    if (item.tokens_per_10k == null) return '<span title="缺少完整的模型用量或有效译文">—</span>';
    var label = Number(item.tokens_per_10k).toLocaleString("zh-CN") + " Token";
    if (budget?.input_price && budget?.output_price && item.input_tokens_per_10k != null
        && Math.abs(item.input_tokens_per_10k + item.output_tokens_per_10k - item.tokens_per_10k) <= 1) {
        var amount = (item.input_tokens_per_10k * budget.input_price + item.output_tokens_per_10k * budget.output_price) / 1000000;
        label += '<small title="按本次填写的同一组单价估算，实际价格以各服务商为准">约 ' + amount.toPrecision(3) + '</small>';
    }
    return label;
}

function benchmarkStrategies(recommendations, applied, blocked) {
    if (recommendations.auto_applicable === false) return "";
    var groups = new Map();
    var roles = {primary_model: "主模型", fast_model: "短标签", quality_model: "质量修复",
        sensitive_model: "成人内容", sensitive_fallback_model: "成人内容备用"};
    var strategies = [
        ["balanced", "综合", "质量 65% + 速度 35%"],
        ["efficiency", "效率", "速度相近时优先低用量"],
        ["quality", "效果", "质量相同时优先速度"],
        ["nsfw", "成人内容", "优先使用通过兼容检查的模型"],
    ];
    strategies.forEach(function (entry) {
        var profile = (recommendations.profiles || {})[entry[0]];
        if (!profile) return;
        var key = JSON.stringify(Object.keys(roles).map(function (role) { return profile[role]; }));
        if (!groups.has(key)) groups.set(key, {profile: profile, entry: entry, labels: []});
        var group = groups.get(key);
        group.labels.push(entry[1]);
        if (applied && applied.strategy === entry[0] && Object.keys(roles).every(function (role) {
            return applied.profile && applied.profile[role] === profile[role];
        })) group.selected = true;
    });
    return Array.from(groups.values()).map(function (group) {
        var byModel = new Map(), profile = group.profile;
        Object.keys(roles).forEach(function (role) {
            var id = profile[role];
            if (!id || (role === "sensitive_fallback_model" && id === profile.sensitive_model)) return;
            if (!byModel.has(id)) byModel.set(id, []);
            byModel.get(id).push(roles[role]);
        });
        var targets = Array.from(byModel.entries()).map(function (item) {
            var label = byModel.size === 1 ? "仅使用" : item[1].join("、");
            return label + " <b>" + escapeHtml(modelLabel(item[0])) + "</b>";
        });
        return '<article class="benchmark-card' + (group.selected ? " selected" : "") + '"><div><strong>'
            + group.labels.join(" · ") + '</strong><span>'
            + (group.labels.length > 1 ? "相同模型分配已合并" : group.entry[2]) + '</span></div>'
            + '<p>' + targets.join("<br>") + '</p>'
            + '<button type="button" class="btn btn-secondary btn-sm" data-apply-benchmark="'
            + group.entry[0] + '"' + (blocked || group.selected ? " disabled" : "") + '>'
            + (group.selected ? "已应用" : "应用此方案") + '</button></article>';
    }).join("");
}

function renderBenchmarkResult(result, applied, blocked) {
    var rows = (result.results || []).map(function (item) {
        var throughput = item.accepted_per_minute == null ? "—" : Number(item.accepted_per_minute).toFixed(1);
        var scores = item.balanced_score == null ? "" : " · 综合 " + Number(item.balanced_score).toFixed(1);
        var repairs = result.mode === "quick" || item.retry_batches == null ? "—"
            : Number(item.retried_rows || 0) + " 条补译<small>疑似截断 " + Number(item.truncated_batches || 0) + " 批</small>";
        return '<tr><td><strong>' + escapeHtml(modelLabel(item.model)) + '</strong><small>'
            + escapeHtml(protocolLabel(item.protocol)) + (item.token_usage ? " · " + Number(item.token_usage.request_calls || 0) + " 次请求" : "") + '</small></td><td>'
            + Number(item.quality_score || 0).toFixed(1) + '<small>成人 '
            + (item.nsfw_supported ? Number(item.nsfw_score || 0).toFixed(1) : "未通过") + '</small></td><td>'
            + throughput + '<small>首轮 ' + benchmarkRate(item.first_pass_rate) + '</small></td><td>'
            + benchmarkReliability(item) + '<small>严重 ' + benchmarkRate(item.critical_rate) + scores + '</small></td><td>'
            + repairs + '</td><td>' + benchmarkUsage(item, result.token_usage?.budget) + '</td></tr>';
    }).join("");
    var recommendations = result.recommendations || {};
    var serviceChanged = result.provider && result.provider !== currentSettingsProvider();
    var cards = benchmarkStrategies(recommendations, applied, blocked || serviceChanged || result.stale);
    var warning = serviceChanged ? "上次评测使用其他服务，请切回原服务再应用。"
        : result.stale ? "连接或评测方式已变化，请重新评测后再应用。"
        : recommendations.warning || "合格条数按实际耗时统计，万字用量含补译，费用按填写单价估算。";
    var mode = {quick: "快速", standard: "标准", deep: "深度"}[result.mode] || "标准";
    return '<div class="benchmark-meta"><span>' + mode
        + ' · ' + (result.results || []).length + ' 个模型 · ' + formatDuration(result.elapsed_seconds)
        + (result.completed != null ? ' · 已测 ' + Number(result.completed) + ' 条' : '')
        + (result.skipped ? ' · 跳过 ' + Number(result.skipped) + ' 条' : '')
        + '</span><span>' + escapeHtml(warning) + '</span></div><div class="benchmark-table-wrap">'
        + '<table class="benchmark-table"><thead><tr><th>模型</th><th>质量</th><th>合格条 / 分</th><th>合格率</th><th>补译与截断</th><th title="每万字合格原文的估计消耗">万字用量</th></tr></thead><tbody>'
        + rows + '</tbody></table></div><div class="benchmark-cards">' + cards + '</div>';
}

function protocolLabel(protocol) {
    return { responses: "Responses", messages: "Messages", chat_completions: "Chat", ollama: "Ollama" }[protocol] || protocol || "自动";
}

function benchmarkReliability(item) {
    var rate = benchmarkRate(item.acceptance_rate);
    var hint = item.reason_label ? '<small title="' + escapeHtml(item.reason_detail || "") + '">'
        + escapeHtml(item.reason_label) + (item.http_status ? ' · HTTP ' + Number(item.http_status) : '')
        + (item.skipped_samples ? ' · 跳过 ' + Number(item.skipped_samples) + ' 条' : '') + '</small>' : "";
    return '<span class="health-badge ' + (item.qualified ? "good" : "bad") + '">'
        + rate + ' · ' + (item.qualified ? "通过" : "未通过") + '</span>' + hint;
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
    benchmarkCandidates();
    var models = Array.from(benchmarkSelection), budget;
    if (!models.length) { toast("请先选择要评测的模型", "error"); return; }
    try { budget = benchmarkBudget(); }
    catch (error) { toast(error.message, "error"); return; }
    var mode = el("benchmark-mode").value;
    var taskId = window.crypto?.randomUUID?.().replace(/-/g, "") || "";
    var request = ++benchmarkRequest;
    benchmarkStartPending = true;
    benchmarkPollErrors = 0;
    benchmarkLastReport = state.modelBenchmark?.result ? state.modelBenchmark : null;
    state.modelBenchmark = {status: "starting", task_id: taskId, total: benchmarkScope(mode, models.length).samples};
    updateBenchmarkView();
    var response;
    try {
        response = await API.post(benchmarkPath("/settings/benchmark/start", taskId), {
            provider: currentSettingsProvider(), models: models, mode: mode, budget: budget,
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
        state.primaryModel = response.profile.primary_model;
        state.profile = state.primaryModel.startsWith("ollama:") ? "local" : "quality_first";
        localStorage.setItem("lgt.selectedModel", state.primaryModel);
        localStorage.setItem("lgt.executionProfile", state.profile);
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
    el("benchmark-mode").addEventListener("change", renderModelBenchmark);
    el("model-benchmark-panel").addEventListener("toggle", renderModelBenchmark);
    el("benchmark-add").addEventListener("change", function () {
        if (this.value && benchmarkCandidates().includes(this.value)) benchmarkSelection.add(this.value);
        renderModelBenchmark();
    });
    el("btn-benchmark-all").addEventListener("click", function () {
        benchmarkSelection = new Set(benchmarkCandidates());
        renderModelBenchmark();
    });
    el("btn-benchmark-clear").addEventListener("click", function () {
        benchmarkSelection.clear();
        renderModelBenchmark();
    });
    el("benchmark-selected").addEventListener("click", function (event) {
        var button = event.target.closest("[data-remove-model]");
        if (button) { benchmarkSelection.delete(button.dataset.removeModel); renderModelBenchmark(); }
    });
    el("btn-benchmark-start").addEventListener("click", startModelBenchmark);
    el("btn-benchmark-cancel").addEventListener("click", cancelModelBenchmark);
    el("benchmark-results").addEventListener("click", function (event) {
        var button = event.target.closest("[data-apply-benchmark]");
        if (button) applyModelBenchmark(button.dataset.applyBenchmark);
    });
}
