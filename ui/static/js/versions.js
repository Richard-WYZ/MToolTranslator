"use strict";

// Limits apply to one run. Keep them outside provider credentials so switching a
// service cannot silently drop the user's request or token ceiling.
var budgetIds = {
    max_requests: "budget-requests", max_tokens: "budget-tokens", max_cost: "budget-cost",
    input_price: "budget-in", output_price: "budget-out",
};

function translationBudget() {
    var result = {};
    Object.keys(budgetIds).forEach(function (key) {
        var box = el(budgetIds[key]);
        if (!box) return;
        if (box.validity && !box.validity.valid) throw new Error("请检查用量上限，请求次数和 Token 应为非负整数");
        if (Number(box.value) > 0) result[key] = Number(box.value);
    });
    if (result.max_cost && !(result.input_price && result.output_price)) {
        throw new Error("设置金额上限时，请在翻译任务的用量上限中填写输入和输出单价");
    }
    return result;
}

function refreshBudget() {
    var label = el("budget-summary");
    try {
        var limits = translationBudget(), parts = [];
        if (limits.max_requests) parts.push(limits.max_requests + " 次");
        if (limits.max_tokens) parts.push(limits.max_tokens.toLocaleString("zh-CN") + " Token");
        if (limits.max_cost) parts.push("金额 " + limits.max_cost);
        label.textContent = parts.join(" / ") || "不限";
        label.classList.remove("invalid");
        localStorage.setItem("lgt.runLimits", JSON.stringify(limits));
    } catch (error) {
        label.textContent = error.message;
        label.classList.add("invalid");
    }
}

function renderUsageBudget(usage) {
    var meter = el("budget-meter"), budget = usage.budget || {}, parts = [];
    if (usage.request_calls || budget.max_requests) {
        parts.push("已请求 " + (usage.request_calls || 0) + (budget.max_requests ? " / " + budget.max_requests : "") + " 次");
    }
    if (budget.max_tokens || budget.estimated_tokens) {
        parts.push((budget.estimated_tokens ? "含估算 " : "已用 ") + (budget.accounted_tokens || 0).toLocaleString("zh-CN")
            + (budget.max_tokens ? " / " + budget.max_tokens.toLocaleString("zh-CN") : "") + " Token");
    }
    if (budget.input_price && budget.output_price) {
        parts.push("估算金额 " + Number(budget.estimated_cost || 0).toFixed(4)
            + (budget.max_cost ? " / " + budget.max_cost : ""));
    }
    meter.hidden = !parts.length;
    meter.textContent = parts.join("　");
}

function stopVersionLookup() {
    if (state.versionLookup) state.versionLookup.abort();
    state.versionLookup = null;
    el("version-spinner").hidden = true;
    el("version-stop").hidden = true;
    el("version-compare").disabled = false;
    el("version-source").disabled = false;
}

function resetProjectVersion() {
    stopVersionLookup();
    state.versionPlan = null;
    state.versionBusy = false;
    state.runMode = "";
    state.projectModel = "";
    state.projectConnectionChanged = false;
    state.incremental = false;
    state.projectFailures = 0;
    state.runConsent = "";
    el("run-notice").hidden = true;
    el("version-match").hidden = true;
    el("version-reveal").hidden = true;
    el("version-plan").hidden = true;
    el("version-note").textContent = "";
    el("version-source").replaceChildren();
    el("budget-meter").hidden = true;
}

function versionProgress(note) {
    var controller = new AbortController();
    state.versionLookup = controller;
    el("version-match").hidden = false;
    el("version-plan").hidden = true;
    el("version-spinner").hidden = false;
    el("version-stop").hidden = false;
    el("version-compare").disabled = true;
    el("version-source").disabled = true;
    el("version-note").textContent = note;
    return controller;
}

async function findPreviousProjects(path) {
    stopVersionLookup();
    var controller = versionProgress("正在查找同一游戏的历史记录…");
    try {
        var result = await API.get("/history/matches?file_path=" + encodeURIComponent(path), {signal: controller.signal});
        if (path !== state.filePath || controller !== state.versionLookup) return;
        var matches = result.matches || [];
        stopVersionLookup();
        if (!matches.length || state.taskId || state.startPreparing || state.reviewOnly) {
            el("version-match").hidden = true;
            return;
        }
        var select = el("version-source");
        matches.forEach(function (match) {
            var option = document.createElement("option");
            option.value = match.file_path;
            option.textContent = [match.name, match.label, formatDate(match.created_at), match.matching + " 条相同"].filter(Boolean).join(" · ");
            select.appendChild(option);
        });
        el("version-title").textContent = matches[0].likely ? "发现相似项目" : "参考旧版本";
        el("version-note").textContent = "同一游戏更新后，可按原文继承已有译文。";
        if (matches[0].likely) await comparePreviousVersion();
        else {
            el("version-match").hidden = true;
            el("version-reveal").hidden = false;
        }
    } catch (error) {
        if (state.versionLookup !== controller) return;
        stopVersionLookup();
        el("version-note").textContent = error.message;
    }
}

async function comparePreviousVersion() {
    var path = state.filePath, previous = el("version-source").value;
    if (state.versionBusy || !path || !previous || translationInProgress()) return;
    stopVersionLookup();
    state.versionPlan = null;
    var controller = versionProgress("正在比对原文和已确认术语…");
    try {
        var data = await API.post("/history/compare", {file_path: path, previous_path: previous}, {signal: controller.signal});
        if (state.versionLookup !== controller || path !== state.filePath) return;
        state.versionPlan = data;
        var label = "可沿用 " + data.reused.toLocaleString("zh-CN") + " 条，其中人工修改 " + data.manual + " 条。";
        if (data.existing) label += " 新文件已有 " + data.existing + " 条译文。";
        if (data.conflicts) label += " " + data.conflicts + " 条有差异，会保留为草稿。";
        el("version-note").textContent = label;
        var counts = [["新增", data.added], ["疑似修改", data.changed], ["待处理", data.pending], ["术语", data.terms]];
        el("version-counts").innerHTML = counts.map(function (entry) {
            return "<span>" + entry[0] + " <b>" + Number(entry[1]).toLocaleString("zh-CN") + "</b></span>";
        }).join("");
        data.translate = Boolean(data.pending && translationModelReady());
        el("version-apply").textContent = data.translate ? "继承并翻译剩余条目" : "仅继承旧译";
        el("version-plan").hidden = false;
    } catch (error) {
        if (controller === state.versionLookup) el("version-note").textContent = error.message;
    } finally {
        if (controller === state.versionLookup) {
            stopVersionLookup();
            updateActionStates();
        }
    }
}

async function inheritPreviousVersion(onlyCopy) {
    var plan = state.versionPlan, path = state.filePath;
    if (state.versionBusy || !plan || !path || translationInProgress()) return;
    var translate = onlyCopy !== true && plan.translate && translationModelReady();
    state.versionBusy = true;
    el("version-spinner").hidden = false;
    el("version-note").textContent = "正在建立新版本并保留旧项目…";
    updateActionStates();
    try {
        var result = await API.post("/history/inherit", {
            file_path: path, previous_path: plan.previous_path, revision: plan.revision,
        });
        if (path !== state.filePath) return;
        state.versionPlan = null;
        state.incremental = true;
        state.runMode = "remaining";
        state.projectName = result.name;
        state.exportReady = state.hasUnexportedResult = true;
        state.reopenedPartial = Boolean(result.pending);
        state.reopenedComplete = !result.pending;
        el("version-match").hidden = true;
        renderFile();
        invalidatePreflight();
    } catch (error) {
        el("version-note").textContent = error.message;
        el("version-plan").hidden = true;
        return;
    } finally {
        state.versionBusy = false;
        el("version-spinner").hidden = true;
        updateActionStates();
    }
    if (translate && plan.pending) return startTranslation();
    if (!plan.pending) return openReviewSearch({filter: plan.conflicts ? "advisory" : "all", query: ""});
    toast("已继承旧译，选择可用模型后即可补译", "success");
}

function renderRunOptions(active, reviewing) {
    var hasModel = Boolean(state.projectModel);
    var original = state.runMode === "saved" && hasModel;
    var show = (hasModel || state.incremental) && !state.reviewOnly;
    var mode = el("run-mode");
    el("resume-options").hidden = !show;
    mode.options[0].disabled = !hasModel;
    mode.options[1].textContent = hasModel ? "更换模型，只补缺失和失败项" : "翻译新增和待处理条目";
    mode.value = state.runMode || "remaining";
    mode.disabled = Boolean(active || reviewing);
    el("saved-model").textContent = original || active && hasModel
        ? "使用 " + state.projectModel + (state.projectConnectionChanged ? "（连接已切换）" : "")
        : state.runMode === "retranslate" ? "保留手改译文和上个版本" : "";
    var failed = Number(state.review.stats?.required_review ?? state.projectFailures ?? 0);
    el("retry-in-review").hidden = active || !state.exportReady || !failed;
    el("model-config").hidden = original || active && hasModel;
    el("translation-options").hidden = el("model-config").hidden;
    if (original || active && hasModel) el("model-help").hidden = true;
    el("run-preparing").hidden = !state.preflightController;
    el("run-notice").hidden = !state.runConsent;
    if (state.runConsent) el("btn-start").textContent = "确认重译";
    if (!active && state.incremental && !hasModel && state.runMode === "remaining") el("btn-start").textContent = "翻译剩余条目";
    if (original && !active) {
        el("btn-start").textContent = state.reopenedComplete || state.taskStatus === "completed" ? "补译缺失和失败项" : "按原方案继续";
        if ((state.reopenedComplete || state.taskStatus === "completed") && !failed) {
            el("btn-start").hidden = true;
        }
        el("task-hint").textContent = state.projectConnectionChanged ? "原连接已切换，请恢复连接或更换模型。" : "保留现有译文与人工修改";
    } else if (show && !active && state.runMode === "retranslate" && !state.runConsent) {
        el("btn-start").textContent = "检查重译范围";
    }
    if (state.versionPlan && !el("version-match").hidden && !active) {
        el("btn-start").textContent = "独立翻译全文";
        el("btn-start").classList.remove("btn-primary");
        el("btn-start").classList.add("btn-secondary");
        el("version-copy").hidden = !state.versionPlan.translate;
    }
    ["version-apply", "version-copy", "version-dismiss", "version-compare", "version-source"].forEach(function (id) {
        el(id).disabled = Boolean(active || reviewing || (state.versionLookup && id !== "version-dismiss"));
    });
    all("input,button", el("run-budget")).forEach(function (node) { node.disabled = Boolean(active || reviewing); });
}

function setRunMode(value) {
    state.runMode = value;
    state.runConsent = "";
    if (value !== "saved") renderProfile();
    invalidatePreflight();
}

function confirmRecalculation(prepared, request) {
    var plan = prepared.plan || {};
    if (!plan.retranslate || request.resume_mode !== "retranslate") return true;
    var key = JSON.stringify([request, plan, prepared.profile]);
    if (state.runConsent === key) return true;
    state.runConsent = key;
    el("run-decision").textContent = "将重译 " + plan.retranslate.toLocaleString("zh-CN") + " 条，预计送译 "
        + plan.model_bound.toLocaleString("zh-CN") + " 条。旧版本会留在历史中。";
    el("run-notice").hidden = false;
    return false;
}

async function showVersionDifferences(path, offset) {
    if (!await ensureCanReplaceFile()) return;
    var dialog = el("compare-dialog"), info = el("compare-info");
    if (!dialog.open) dialog.showModal();
    state.difference = null;
    el("compare-rows").replaceChildren();
    el("use-output").disabled = el("use-checkpoint").disabled = true;
    el("compare-back").disabled = el("compare-next").disabled = true;
    info.textContent = "正在读取两个版本…";
    var seq = state.compareRequest = (state.compareRequest || 0) + 1;
    try {
        var data = await API.get("/history/differences?file_path=" + encodeURIComponent(path) + "&offset=" + (offset || 0));
        if (seq !== state.compareRequest || !dialog.open) return;
        state.difference = Object.assign({path: path}, data);
        info.textContent = data.total ? "共 " + data.total + " 条差异，当前第 " + (data.offset + 1)
            + " 至 " + (data.offset + data.rows.length) + " 条" : "两个版本已经一致";
        el("compare-rows").innerHTML = data.rows.map(function (r) {
            return '<article><p>第 ' + (r.row + 1) + ' 行　' + escapeHtml(r.source) + '</p><div><b>断点</b>'
                + escapeHtml(r.checkpoint || "（空）") + '</div><div><b>文件</b>' + escapeHtml(r.output || "（空）") + '</div></article>';
        }).join("");
        el("compare-rows").scrollTop = 0;
        el("compare-pages").hidden = data.total <= 25;
        el("compare-back").disabled = !data.offset;
        el("compare-next").disabled = data.offset + 25 >= data.total;
        el("use-output").disabled = el("use-checkpoint").disabled = !data.total;
    } catch (error) { info.textContent = error.message; }
}

async function resolveVersionDifference(choice) {
    var data = state.difference;
    if (!data || state.reconciling) return;
    state.reconciling = true;
    all("button", el("compare-dialog")).forEach(function (node) { node.disabled = true; });
    el("compare-info").textContent = "正在保留另一版并恢复项目…";
    try {
        var result = await API.post("/history/reconcile", {file_path: data.path, revision: data.revision, choice: choice});
        el("compare-dialog").close();
        if (sameHistoryPath(activeFilePath(), data.path)) resetFile();
        await loadHistory();
        showHistoryFeedback("已恢复 " + result.resolved + " 条，另一版已保存在历史中");
    } catch (error) {
        el("compare-info").textContent = error.message;
    } finally {
        state.reconciling = false;
        el("close-compare").disabled = false;
    }
}

function bindProjectVersions() {
    var saved = {};
    try { saved = JSON.parse(localStorage.getItem("lgt.runLimits") || "{}"); } catch (_) { saved = {}; }
    Object.keys(budgetIds).forEach(function (key) {
        var input = el(budgetIds[key]);
        if (saved && Number(saved[key]) > 0) input.value = saved[key];
        input.addEventListener("input", refreshBudget);
    });
    if (saved && Object.keys(saved).length) refreshBudget();
    el("clear-budget").addEventListener("click", function () {
        Object.values(budgetIds).forEach(function (id) { el(id).value = ""; });
        refreshBudget();
    });
    el("version-compare").addEventListener("click", comparePreviousVersion);
    el("version-reveal").addEventListener("click", function () {
        el("version-reveal").hidden = true;
        el("version-match").hidden = false;
    });
    el("version-source").addEventListener("change", comparePreviousVersion);
    el("version-apply").addEventListener("click", inheritPreviousVersion);
    el("version-copy").addEventListener("click", function () { inheritPreviousVersion(true); });
    el("version-dismiss").addEventListener("click", function () {
        stopVersionLookup();
        state.versionPlan = null;
        el("version-match").hidden = true;
        el("version-reveal").hidden = !el("version-source").value;
        updateActionStates();
    });
    el("version-stop").addEventListener("click", function () {
        stopVersionLookup();
        el("version-match").hidden = !el("version-source").value;
        el("version-note").textContent = "已停止比较，项目保持原样";
    });
    el("run-mode").addEventListener("change", function () { setRunMode(this.value); });
    el("retry-in-review").addEventListener("click", function () {
        openReviewSearch({filter: "required", query: ""});
    });
    el("only-remaining").addEventListener("click", function () { setRunMode("remaining"); });
    el("cancel-prepare").addEventListener("click", function () {
        if (state.preflightController) state.preflightController.abort();
    });
    el("compare-dialog").addEventListener("cancel", function (event) { if (state.reconciling) event.preventDefault(); });
    el("close-compare").addEventListener("click", function () { el("compare-dialog").close(); });
    ["checkpoint", "output"].forEach(function (choice) {
        el("use-" + choice).addEventListener("click", function () { resolveVersionDifference(choice); });
    });
    [["compare-next", 25], ["compare-back", -25]].forEach(function (item) {
        el(item[0]).addEventListener("click", function () {
            var data = state.difference;
            if (data) showVersionDifferences(data.path, data.offset + item[1]);
        });
    });
}
