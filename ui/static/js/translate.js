"use strict";

async function ensureCanReplaceFile() {
    if (state.exportBusy) { toast("正在导出，请稍候再切换项目"); return false; }
    if (state.review.actionBusy || state.startPreparing || state.inspectingFile || state.versionBusy) return false;
    if (!state.filePath) return true;
    if (["starting", "running", "paused", "stopping", "finalizing"].includes(state.taskStatus) || aiReviewIsActive()) {
        toast("任务仍在运行，请先停止并等待写盘", "error");
        return false;
    }
    if (typeof flushReviewDraft === "function" && !(await flushReviewDraft())) return false;
    if (typeof confirmGlossaryLeave === "function" && !confirmGlossaryLeave()) return false;
    if (typeof closeGlossaryDetail === "function") closeGlossaryDetail(true);
    // Switching projects keeps the working copy and checkpoint in project history.
    return true;
}
async function applyImportedFile(result, fallbackSize) {
    var preview = await API.get("/preview?path=" + encodeURIComponent(result.saved_path) + "&limit=10");
    resetFile();
    state.filePath = result.saved_path; state.sourceFilePath = result.saved_path;
    state.originalFilePath = result.original_path || ""; state.fileName = result.filename;
    state.fileSize = result.file_size || fallbackSize || 0; state.sessionId = result.session_id;
    state.projectName = result.project_display_name || "";
    state.preview = preview;
    state.totalRows = preview.total_rows || 0;
    renderFile(); invalidatePreflight();
    if (typeof findPreviousProjects === "function") findPreviousProjects(state.filePath);
}

async function inspectExistingTranslations(options) {
    if (!state.filePath || state.inspectingFile || state.reviewOnly || !await ensureCanReplaceFile()) return;
    state.inspectingFile = true;
    var fill = options && options.fill === true;
    if (typeof stopVersionLookup === "function") stopVersionLookup();
    updateActionStates();
    try {
        var result = await API.post("/review/import", { file_path: state.filePath, session_id: state.sessionId });
        state.reviewOnly = !fill;
        state.incremental = Boolean(fill);
        state.runMode = fill ? "remaining" : "";
        el("version-match").hidden = true;
        el("version-reveal").hidden = true;
        state.exportReady = true;
        state.hasUnexportedResult = true;
        el("result-summary").hidden = false;
        el("result-title").textContent = "已有译文检查完成";
        el("result-description").textContent = "";
        renderResultMetrics(result);
        if (!fill && (state.page === "translate" || state.page === "review")) {
            await openReviewSearch({ query: "", scope: "both", filter: result.review_required ? "required" : "all" });
        }
        if (!fill) toast("本机检查完成，已保留原文件和已有译文", "success");
    } catch (error) {
        toast(error.message, "error");
        return;
    } finally {
        state.inspectingFile = false;
        updateActionStates();
    }
    if (fill) await startTranslation();
}

async function chooseSourceFile() {
    var bridge = window.pywebview && window.pywebview.api;
    if (!bridge || typeof bridge.choose_source_file !== "function") {
        el("file-input").click();
        return;
    }
    if (!(await ensureCanReplaceFile())) return;
    lockFileControls(true); try {
        var selected = await bridge.choose_source_file();
        if (!selected || !selected.token) return;
        if (!String(selected.filename || "").toLowerCase().endsWith(".json")) {
            toast("只支持 MTool JSON 文件", "error");
            return;
        }
        var result = await API.importLocal(selected.token);
        await applyImportedFile(result, selected.size);
    } catch (error) {
        toast(error.message, "error");
    } finally {
        lockFileControls(false);
        el("file-input").value = "";
    }
}

async function handleFile(file, sourceToken) {
    if (!file) return;
    if (!file.name.toLowerCase().endsWith(".json")) {
        toast("只支持 MTool JSON 文件", "error");
        return;
    }
    if (!(await ensureCanReplaceFile())) return;
    lockFileControls(true);
    try {
        var result = await API.upload(file, sourceToken || "");
        await applyImportedFile(result, file.size);
    } catch (error) {
        toast(error.message, "error");
    } finally {
        lockFileControls(false);
        el("file-input").value = "";
    }
}

function renderFile() {
    var hasFile = Boolean(state.filePath);
    el("upload-zone").hidden = hasFile;
    el("file-card").hidden = !hasFile;
    el("import-note").hidden = hasFile;
    el("preflight-panel").hidden = !hasFile;
    el("file-step-state").textContent = hasFile ? "已导入" : "等待文件";
    if (!hasFile) {
        el("btn-preflight").disabled = true;
        return;
    }
    el("file-name").textContent = state.fileName;
    el("file-size").textContent = formatSize(state.fileSize);
    el("file-entry-count").textContent = state.totalRows.toLocaleString("zh-CN");
    el("file-name").title = state.originalFilePath || state.fileName;
    el("btn-preflight").disabled = false;
    var rows = (state.preview && state.preview.rows) || [];
    el("preview-body").innerHTML = rows.map(function (row, index) {
        return "<tr><td>" + (index + 1) + "</td><td title=\"" + escapeHtml(row[0]) + "\">" + escapeHtml(row[0]) + "</td><td title=\"" + escapeHtml(row[1]) + "\">" + escapeHtml(row[1]) + "</td></tr>";
    }).join("");
}

function resetFile() {
    stopPolling();
    stopAIReviewPolling();
    if (state.review.listController) state.review.listController.abort();
    clearTimeout(state.review.searchTimer);
    state.filePath = "";
    state.sourceFilePath = "";
    state.originalFilePath = "";
    state.fileName = "";
    state.projectName = "";
    state.fileSize = 0;
    state.sessionId = "";
    state.totalRows = 0;
    state.preview = null;
    state.reviewOnly = false;
    state.reopenedComplete = false;
    state.reopenedPartial = false;
    if (typeof resetProjectVersion === "function") resetProjectVersion();
    state.inspectingFile = false;
    state.preflight = null;
    state.taskId = "";
    state.taskStatus = "idle";
    state.workspaceRefreshAt = 0;
    state.workspaceRefreshKey = "";
    state.workspaceRefreshBusy = false;
    state.hasUnexportedResult = false;
    state.exportReady = false;
    state.review = initialReviewState(state.review);
    el("review-workspace").hidden = true;
    el("review-loading").hidden = true;
    el("review-editor").hidden = true;
    el("review-meta").hidden = true;
    el("review-search").value = "";
    el("review-search-scope").value = "both";
    el("review-jump").value = "";
    el("retry-model").value = "";
    el("nav-review-count").hidden = true;
    el("btn-preview-toggle").textContent = "预览";
    el("preflight-panel").open = false;
    el("export-more").open = false;
    el("preview-wrap").hidden = true;
    el("result-summary").hidden = true;
    resetTaskDisplay();
    renderFile();
    invalidatePreflight();
}

function lockFileControls(locked) {
    el("upload-zone").classList.toggle("disabled", locked);
    el("btn-remove-file").disabled = locked;
    el("btn-clear-file").disabled = locked;
}

function currentRunRequest() {
    var saved = state.runMode === "saved" && state.projectModel;
    var model = saved || selectedModel();
    return {
        file_path: state.filePath, model: model,
        provider: model.startsWith("ollama:") ? "ollama" : "api",
        prompt_style: "professional", execution_profile: state.profile,
        profile_options: profileOptions(), saved_profile: Boolean(saved),
        resume_mode: state.runMode === "retranslate" ? "retranslate" : state.runMode ? "remaining" : "auto",
        budget: typeof translationBudget === "function" ? translationBudget() : {},
    };
}

async function runPreflight(options) {
    options = options || {};
    if (!state.filePath || (state.startPreparing && !options.silent)) return null;
    el("btn-preflight").disabled = true;
    el("btn-preflight").textContent = "正在分析…";
    var path = state.filePath;
    var requestId = state.preflightRequestId = (state.preflightRequestId || 0) + 1;
    if (state.preflightController) state.preflightController.abort();
    var controller = typeof AbortController === "function" ? new AbortController() : null;
    state.preflightController = controller;
    updateActionStates();
    el("preflight-state").textContent = "检查中…";
    try {
        var payload = await API.post("/preflight", options.request || currentRunRequest(), { signal: controller && controller.signal });
        if (path !== state.filePath || requestId !== state.preflightRequestId) return null;
        state.preflight = payload;
        renderPreflight();
        if (!options.silent || !payload.ok) toast(payload.ok ? "文件检查通过" : "暂时无法开始，请查看文件检查详情", payload.ok ? "success" : "error");
        if (!payload.ok) el("preflight-panel").open = true;
        return payload;
    } catch (error) {
        if (path !== state.filePath || requestId !== state.preflightRequestId) return null;
        state.preflight = null;
        if (error.name === "AbortError") {
            el("preflight-state").textContent = "已停止";
            return null;
        }
        toast(error.message, "error");
        el("preflight-panel").open = true;
        el("preflight-state").textContent = "检查失败";
        el("preflight-empty").hidden = false;
        el("preflight-result").hidden = true;
        el("preflight-empty").textContent = error.message;
        return null;
    } finally {
        if (state.preflightController === controller) state.preflightController = null;
        el("btn-preflight").disabled = false;
        el("btn-preflight").textContent = "重新检查文件";
        updateActionStates();
    }
}

function renderPreflight() {
    var payload = state.preflight;
    if (!payload) return;
    el("preflight-empty").hidden = true;
    el("preflight-result").hidden = false;
    el("pf-total").textContent = payload.file.total_entries.toLocaleString("zh-CN");
    el("pf-model").textContent = payload.file.model_bound_entries.toLocaleString("zh-CN");
    var plan = payload.plan || {};
    el("preflight-plan").textContent = payload.plan
        ? "可复用 " + plan.reusable + " 条（其中人工 " + plan.manual + " 条），本机处理 " + plan.local
            + " 条，预计送译 " + plan.model_bound + " 条（其中重译 " + plan.retranslate + " 条）。"
        : "";
    el("pf-preserved").textContent = payload.file.deterministic_or_preserved_entries.toLocaleString("zh-CN");
    el("pf-checkpoint").textContent = payload.checkpoint.found
        ? payload.checkpoint.completed.toLocaleString("zh-CN") + (payload.checkpoint.model_match ? "" : " · 需重验")
        : "无";
    el("preflight-state").textContent = payload.ok
        ? "预计送译 " + payload.file.model_bound_entries.toLocaleString("zh-CN") + " 条" : "需要处理";
    el("preflight-routes").innerHTML = '<div class="route-map">' + payload.profile.routes.map(function (route) {
        return '<span class="route-chip"><b>' + escapeHtml(route.role) + "</b><span>" + escapeHtml(modelLabel(route.model)) + "</span></span>";
    }).join("") + "</div>";
    var notices = (payload.warnings || []).map(function (warning) {
        return '<div class="notice warning">' + escapeHtml(warning) + "</div>";
    });
    el("preflight-warnings").innerHTML = notices.join("");
}

async function startTranslation() {
    if (state.settingsBusy || (typeof benchmarkIsActive === "function" && benchmarkIsActive())) return;
    if (!state.filePath || state.startPreparing || state.reviewOnly || state.inspectingFile || state.versionBusy || ["starting", "running", "paused", "stopping", "finalizing"].includes(state.taskStatus) || aiReviewIsActive()) return;
    state.startPreparing = true;
    if (typeof stopVersionLookup === "function") stopVersionLookup();
    updateTaskStatus("starting");
    el("btn-start").textContent = "正在准备…";
    updateActionStates();
    try {
        if (typeof flushSettingsAutosave === "function" && !(await flushSettingsAutosave())) {
            state.taskStatus = "idle";
            updateTaskStatus("idle", "设置未能保存，请重试。");
            return;
        }
        state.taskStatus = "starting";
        var request = currentRunRequest();
        if (typeof flushReviewDraft === "function" && !(await flushReviewDraft())) {
            state.taskStatus = "idle";
            updateTaskStatus("idle", "译文尚未保存，请先处理保存错误。");
            return;
        }
        var prepared = await runPreflight({ silent: true, request: request });
        if (!prepared || !prepared.ok) {
            state.taskStatus = "idle";
            updateTaskStatus("idle", el("preflight-state").textContent === "已停止"
                ? "已停止检查，保留原有进度" : "暂时无法开始，请按文件检查详情修复后重试。");
            return;
        }
        if (typeof confirmRecalculation === "function" && !confirmRecalculation(prepared, request)) {
            state.taskStatus = "idle";
            return;
        }
        var result = request.saved_profile
            ? await API.post("/recovery/resume", {file_path: request.file_path, resume_mode: request.resume_mode, budget: request.budget})
            : await API.post("/translate/start", request);
        state.projectModel = result.profile?.primary_model || request.model;
        state.projectConnectionChanged = false;
        state.review.stats = null;
        state.projectFailures = 0;
        state.runMode = "saved";
        state.runConsent = "";
        state.incremental = false;
        state.versionPlan = null;
        el("version-match").hidden = true;
        el("version-reveal").hidden = true;
        state.reopenedComplete = false;
        state.reopenedPartial = false;
        state.taskId = result.task_id;
        state.taskStatus = "running";
        state.hasUnexportedResult = true;
        state.exportReady = false;
        el("result-summary").hidden = true;
        el("nav-review-count").hidden = true;
        el("preflight-panel").open = false;
        startPolling();
        updateActionStates();
    } catch (error) {
        state.taskStatus = "error";
        updateTaskStatus("error", error.message);
        toast(error.message, "error");
    } finally {
        state.startPreparing = false;
        el("btn-start").textContent = "开始翻译";
        updateActionStates();
    }
}

function startPolling() {
    stopPolling();
    state.pollingFailures = 0;
    var generation = ++state.pollingGeneration;
    scheduleProgressPoll(generation, 0);
}
function stopPolling() {
    if (state.pollingTimer) {
        clearTimeout(state.pollingTimer);
        state.pollingTimer = null;
    }
    state.pollingGeneration += 1;
}

function scheduleProgressPoll(generation, delay) {
    if (generation !== state.pollingGeneration || !state.taskId) return;
    state.pollingTimer = setTimeout(function () { pollProgress(generation); }, delay);
}

async function pollProgress(generation) {
    if (!state.taskId || generation !== state.pollingGeneration) return;
    try {
        var progress = await API.get("/translate/" + encodeURIComponent(state.taskId) + "/progress");
        if (generation !== state.pollingGeneration) return;
        state.pollingFailures = 0;
        state.taskStatus = progress.status;
        if (progress.profile?.primary_model) state.projectModel = progress.profile.primary_model;
        renderProgress(progress);
        if (["completed", "cancelled", "error"].includes(progress.status)) {
            stopPolling();
            state.hasUnexportedResult = Boolean(progress.snapshot_ready);
            state.exportReady = Boolean(progress.snapshot_ready);
            updateActionStates(progress);
            if (!await refreshVisibleWorkspaceDuringTranslation(progress, true)) await refreshReviewCount();
            return;
        }
        refreshVisibleWorkspaceDuringTranslation(progress);
        updateActionStates(progress);
        scheduleProgressPoll(generation, 900);
    } catch (error) {
        if (generation !== state.pollingGeneration) return;
        state.pollingFailures += 1;
        if (state.pollingFailures >= 2) await refreshTaskStatusFallback(generation);
        if (state.pollingFailures === 3) toast("进度连接暂时中断，正在自动重试", "error");
        scheduleProgressPoll(generation, Math.min(5000, 900 * state.pollingFailures));
    }
}

async function refreshTaskStatusFallback(generation) {
    try {
        var payload = await API.get("/translate/tasks");
        if (generation !== state.pollingGeneration) return;
        var task = (payload.tasks || []).find(function (item) { return item.task_id === state.taskId; });
        if (!task) return;
        state.taskStatus = task.status;
        updateTaskStatus(task.status);
    } catch (error) {
        // The sequential progress loop remains authoritative and keeps retrying.
    }
}

function renderProgress(progress) {
    var current = Number(progress.current || 0);
    var total = Number(progress.total || state.totalRows || 0);
    var percent = Math.max(0, Math.min(100, Number(progress.percentage || 0)));
    el("task-progress-fill").style.width = percent + "%";
    el("task-progress-text").textContent = current.toLocaleString("zh-CN") + " / " + total.toLocaleString("zh-CN");
    el("task-progress-percent").textContent = percent.toFixed(percent % 1 ? 1 : 0) + "%";
    el("metric-elapsed").textContent = formatDuration(progress.elapsed_seconds);
    el("metric-eta").textContent = progress.eta_seconds == null ? "—" : formatDuration(progress.eta_seconds);
    el("metric-rate").textContent = progress.entries_per_minute ? progress.entries_per_minute.toLocaleString("zh-CN") + " 条/分" : "—";
    var usage = progress.token_usage || {};
    var totalTokens = usage.total_tokens || ((usage.prompt_tokens || usage.input_tokens || 0) + (usage.completion_tokens || usage.output_tokens || 0));
    el("metric-tokens").textContent = totalTokens ? Number(totalTokens).toLocaleString("zh-CN") : "—";
    if (typeof renderUsageBudget === "function") renderUsageBudget(usage);
    el("control-note").hidden = !progress.control_note;
    el("control-note").textContent = progress.control_note || "";
    updateTaskStatus(progress.status, progress.error);
    if (progress.interruption) {
        el("task-status-badge").textContent = "已中断，可继续";
        el("task-status-badge").className = "status-badge warning";
    }
    el("phase-track").hidden = Boolean(progress.interruption || progress.status === "cancelled" || progress.status === "error");
    updatePhases(progress.phase);
    if (["completed", "cancelled", "error"].includes(progress.status)) renderResult(progress);
}

function updatePhases(phase) {
    var order = ["analysis", "translation", "validation", "completed"];
    var currentIndex = Math.max(0, order.indexOf(phase));
    if (phase === "finalized" || phase === "stopping") currentIndex = 2;
    all("#phase-track > div").forEach(function (node, index) {
        node.classList.toggle("done", phase === "completed" ? true : index < currentIndex);
        node.classList.toggle("active", phase !== "completed" && index === currentIndex);
    });
}

function updateTaskStatus(status, error) {
    var labels = {
        idle: "未开始", starting: "正在准备", running: "翻译中", paused: "已暂停",
        stopping: "正在保存进度", finalizing: "正在检查结果", completed: "翻译完成", cancelled: "已停止，进度已保存", error: "任务异常",
    };
    var classes = {
        idle: "neutral", starting: "running", running: "running", paused: "warning",
        stopping: "warning", finalizing: "running", completed: "success", cancelled: "warning", error: "danger",
    };
    el("task-status-badge").className = "status-badge " + (classes[status] || "neutral");
    el("task-status-badge").textContent = labels[status] || status;
    el("task-subtitle").textContent = error || ({
        idle: "选好文件后，点击开始即可",
        starting: "正在检查文件和当前设置，通过后自动开始翻译",
        running: "总进度包含规则保留、断点恢复、模型翻译与合成条目",
        paused: "不会派发新请求，已发出的请求可能仍在返回",
        stopping: "正在等待已发出的请求结束并刷新输出文件",
        finalizing: "正在校验检查点、输出结构与复核报告",
        completed: "翻译、质量处理与复核报告已经生成",
        cancelled: "部分结果已写盘，可复核或导出部分结果",
        error: "已保存当前可用检查点，请查看错误后恢复任务",
    }[status] || "任务状态已更新");
}

function renderResult(progress) {
    el("result-summary").hidden = false;
    var summary = progress.review_summary || {};
    var needs = Number(summary.translated_needs_review || 0) + Number(summary.review_required || 0);
    var title = progress.status === "completed"
        ? (needs ? "翻译完成，可继续检查译文" : "翻译与质量检查完成")
        : progress.status === "cancelled" ? "任务已停止，部分结果已安全写盘" : "任务异常结束，检查点已保留";
    el("result-title").textContent = progress.interruption ? "已保留进度，处理后可继续" : title;
    el("result-summary").dataset.status = progress.status;
    el("result-description").textContent = progress.reused ? "已复用 " + Number(progress.reused).toLocaleString("zh-CN") + " 条" : "";
    renderResultMetrics(summary);
}

function renderResultMetrics(summary) {
    var failed = Number(summary.review_required || 0);
    state.projectFailures = failed;
    el("btn-show-failures").hidden = !failed;
    el("btn-show-failures").textContent = "查看 " + failed.toLocaleString("zh-CN") + " 条失败项";
    var metrics = [
        ["已翻译", summary.translated || 0],
        ["建议复核", summary.translated_needs_review || 0],
        ["翻译失败", failed],
        ["规则保留", summary.preserved || 0],
    ];
    if (summary.pending) metrics.push(["尚未处理", summary.pending]);
    el("result-metrics").innerHTML = metrics.map(function (item) {
        return "<span>" + item[0] + " <b>" + Number(item[1]).toLocaleString("zh-CN") + "</b></span>";
    }).join("");
}

function updateActionStates(progress) {
    var status = state.taskStatus;
    var active = state.startPreparing || ["running", "paused", "stopping", "finalizing", "starting"].includes(status);
    var modelReady = state.runMode === "saved" && state.projectModel || typeof translationModelReady !== "function" || translationModelReady();
    var reviewing = aiReviewIsActive() || Boolean(state.review.actionBusy) || state.inspectingFile || Boolean(state.versionBusy);
    var terminal = ["completed", "cancelled", "error"].includes(status);
    var existing = Number(state.preview && state.preview.existing_translations || 0);
    var canInspect = existing && !state.reviewOnly && !state.reopenedComplete && !state.reopenedPartial && !state.exportReady && !state.taskId && !active;
    el("existing-translations").hidden = !canInspect;
    el("existing-hint").textContent = state.inspectingFile ? "正在本机检查译文与格式…"
        : "发现 " + existing.toLocaleString("zh-CN") + " 条已有译文，可在本机检查，无需调用模型。";
    el("btn-check-existing").disabled = Boolean(reviewing || state.exportBusy);
    el("btn-fill-existing").hidden = !canInspect || !modelReady;
    el("btn-fill-existing").disabled = Boolean(reviewing || state.exportBusy || state.settingsBusy);
    el("profile-panel").hidden = Boolean(state.reviewOnly);
    el("preflight-panel").hidden = !state.filePath || state.reviewOnly;
    el("task-progress").hidden = !active && !terminal;
    var modelBusy = state.settingsBusy || (typeof benchmarkIsActive === "function" && benchmarkIsActive());
    el("btn-start").disabled = active || !state.filePath || reviewing || !modelReady || Boolean(state.exportBusy || modelBusy);
    el("btn-start").hidden = Boolean(state.reviewOnly || active && !state.startPreparing);
    el("btn-start").textContent = state.startPreparing ? "正在准备…" : status === "completed" || state.reopenedComplete ? "重新检查并续译"
        : status === "cancelled" || status === "error" || state.reopenedPartial ? "从断点继续" : canInspect ? "重新翻译全文" : "开始翻译";
    el("btn-start").classList.toggle("btn-primary", !state.exportReady);
    el("btn-start").classList.toggle("btn-secondary", Boolean(state.exportReady));
    el("btn-open-review").hidden = !state.filePath || (!active && !state.exportReady && !state.hasUnexportedResult);
    el("task-hint").hidden = Boolean(active || terminal);
    el("task-hint").textContent = state.reviewOnly ? "已保留原译文，可在复核页按需重译"
        : state.inspectingFile ? "检查中…" : !state.filePath ? "选择文件后即可开始" : !modelReady ? "请先配置可用模型"
        : reviewing ? "正在处理译文" : state.reopenedComplete ? "已有翻译结果，切换模型后可能重新翻译部分条目"
        : state.profile === "local" ? "文本发送至 Ollama，云模型会联网"
        : "待译文本将发送给所选 API 模型";
    el("btn-pause").disabled = status !== "running";
    el("btn-resume").disabled = status !== "paused";
    el("btn-stop").disabled = !["running", "paused"].includes(status);
    el("btn-pause").hidden = status !== "running";
    el("btn-resume").hidden = status !== "paused";
    el("btn-stop").hidden = !["running", "paused", "stopping"].includes(status);
    el("btn-preflight").disabled = active || reviewing || !state.filePath || !modelReady || Boolean(state.preflightController);
    all("input, select, button", el("profile-panel")).forEach(function (node) {
        if (active) {
            if (!node.hasAttribute("data-task-disabled")) node.dataset.taskDisabled = node.disabled ? "1" : "0";
            node.disabled = true;
        } else if (node.hasAttribute("data-task-disabled")) {
            node.disabled = node.dataset.taskDisabled === "1";
            delete node.dataset.taskDisabled;
        }
    });
    if (progress && progress.snapshot_ready) state.exportReady = true;
    var canExport = state.exportReady && !state.exportBusy && !active && !reviewing;
    el("btn-export").disabled = !canExport;
    el("btn-export").hidden = !state.exportReady || Boolean(active);
    el("btn-export").textContent = state.reviewOnly || state.reopenedPartial || status === "cancelled" || status === "error"
        || state.review.stats && (state.review.stats.required_review || state.review.stats.pending)
        || !el("btn-show-failures").hidden ? "导出当前结果" : "导出完整结果";
    el("btn-review-export").disabled = !canExport;
    el("btn-export-original").disabled = !canExport;
    el("export-more").hidden = !state.exportReady || !state.originalFilePath || !(window.pywebview && window.pywebview.api);
    if (typeof renderRunOptions === "function") renderRunOptions(active, reviewing);
    lockFileControls(active || state.exportBusy || reviewing);
}

async function pauseTranslation() {
    try {
        var result = await API.post("/translate/" + state.taskId + "/pause");
        state.taskStatus = result.status;
        updateTaskStatus(result.status);
        updateActionStates();
    } catch (error) { toast(error.message, "error"); }
}
async function resumeTranslation() {
    try {
        var result = await API.post("/translate/" + state.taskId + "/resume");
        state.taskStatus = result.status;
        updateTaskStatus(result.status);
        updateActionStates();
    } catch (error) { toast(error.message, "error"); }
}
async function stopTranslation() {
    try {
        var result = await API.post("/translate/" + state.taskId + "/cancel");
        state.taskStatus = result.status;
        updateTaskStatus(result.status);
        updateActionStates();
        startPolling();
    } catch (error) { toast(error.message, "error"); }
}

function resetTaskDisplay() {
    el("task-progress-fill").style.width = "0%";
    el("task-progress-text").textContent = "0 / 0";
    el("task-progress-percent").textContent = "0%";
    ["metric-elapsed", "metric-eta", "metric-rate", "metric-tokens"].forEach(function (id) { el(id).textContent = "—"; });
    el("control-note").hidden = true;
    updateTaskStatus("idle");
    updatePhases("analysis");
    updateActionStates();
}

async function refreshVisibleWorkspaceDuringTranslation(progress, terminal) {
    var page = state.page, path = activeFilePath(), review = state.review;
    if (!["review", "glossary"].includes(page) || !path) return false;
    var key = path + ":" + progress.workspace_revision + ":" + progress.status + ":" + page;
    if (!terminal && (state.workspaceRefreshBusy || key === state.workspaceRefreshKey
        || Date.now() - state.workspaceRefreshAt < 5000)) return false;
    if (page === "review" && (!canRefreshReviewList() || (review.listController && !terminal))) return false;
    state.workspaceRefreshBusy = true;
    state.workspaceRefreshAt = Date.now();
    try {
        if (page === "review") await loadReviewList(review.offset, true);
        else await loadGlossary();
        if (review === state.review) state.workspaceRefreshKey = key;
        return page === "review";
    } catch (error) {
        return false;
    } finally {
        if (review === state.review) state.workspaceRefreshBusy = false;
    }
}
