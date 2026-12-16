"use strict";

function aiReviewIsActive() {
    return ["preparing", "reviewing", "verifying", "applying", "finalizing", "stopping"].includes(state.review.aiTaskStatus);
}

function translationInProgress() {
    return state.startPreparing || ["starting", "running", "paused", "stopping", "finalizing"].includes(state.taskStatus);
}

function canRetryItem(item) {
    var column = reviewColumn(item);
    return reviewItemIsSelectable(item) && !column.manual_action && !column.manual_confirmed
        && !reviewDrafts.has(reviewDraftKey(activeFilePath(), item.row));
}

var reviewApprovals = new Set();

function initReviewDelivery() {
    ["ai-review-model", "ai-verifier-model", "ai-sensitive-model"].forEach(function (id) {
        el(id).addEventListener("change", function () {
            if (!state.review.modelChoices) state.review.modelChoices = {};
            state.review.modelChoices[id] = this.value;
            updateReviewDeliveryHint();
        });
    });
    el("ai-review-scope").addEventListener("change", updateReviewDeliveryHint);
    el("retry-model").addEventListener("change", updateReviewDeliveryHint);
    el("btn-ai-estimate").addEventListener("click", function () { startAIReview(el("ai-review-scope").value, true); });
    el("btn-review-sample").addEventListener("click", function () {
        el("ai-review-scope").value = "sample";
        updateReviewDeliveryHint();
        startAIReview("sample");
    });
    el("btn-view-sample").addEventListener("click", function () { openReviewSearch({query: "", filter: "sampled"}); });
}

function updateReviewDeliveryHint() {
    var sample = el("ai-review-scope").value === "sample";
    el("review-delivery").hidden = true;
    el("btn-review-sample").hidden = sample;
    el("ai-auto-retry").disabled = sample || aiReviewIsActive() || reviewActionIsBusy();
    el("btn-ai-review-start").disabled = Boolean(state.review.selectionOnly && el("ai-review-scope").value === "filter") || aiReviewIsActive() || reviewActionIsBusy();
    el("btn-ai-review-start").textContent = sample ? "开始抽检" : "开始 AI 检查";
    el("ai-delivery-hint").textContent = sample
        ? "按否定、条件、数值、称呼和上下文抽查最多 12 条，跳过人工修改。仅提供建议。"
        : "自动选择优先沿用项目模型。每条可附带最多 4 条上下文，可能产生多轮用量。";
}

function deliverySummary(plan) {
    if (!plan.recipients?.length) return "只用本机规则处理 " + plan.counts.total + " 条";
    var services = plan.recipients.map(function (item) {
        return item.label + "（" + (item.local ? "本机" : item.host || "联网") + "）";
    }).join("、");
    var content = plan.context_limit ? "，每条附带最多 " + plan.context_limit + " 条上下文原译文" : "";
    return services + " · " + plan.counts.model_entries + " 条" + content
        + " · 首轮预计 " + plan.estimated_requests + " 次请求，约 " + Number(plan.estimated_tokens).toLocaleString("zh-CN") + " Token";
}

async function checkReviewDelivery(plan, payload, preview) {
    var note = el("review-delivery");
    note.hidden = false;
    note.textContent = deliverySummary(plan);
    if (preview) return false;
    payload.delivery_id = plan.delivery_id;
    if (!plan.requires_confirmation) return true;
    if (!reviewApprovals.has(plan.scope_id)) {
        var dialog = el("review-permission");
        el("review-permission-message").textContent = note.textContent;
        dialog.returnValue = "cancel";
        var consent = new Promise(function (resolve) {
            dialog.addEventListener("close", function () { resolve(dialog.returnValue === "allow"); }, {once: true});
        });
        dialog.showModal();
        if (!(await consent)) {
            note.textContent = "已取消，未发送游戏文本。";
            return false;
        }
        reviewApprovals.add(plan.scope_id);
    }
    payload.allow_extra = true;
    return true;
}

function renderRetryControls() {
    var current = state.review.items.find(function (item) { return item.row === state.review.selectedRow; });
    var locked = Boolean(reviewActionIsBusy() || aiReviewIsActive() || translationInProgress() || state.exportBusy);
    var model = el("retry-model");
    model.disabled = locked;
    var local = model.value === "deterministic:repair";
    model.title = local ? "仅运行本机规则，保留无法确定的条目" : "先用本机规则修复，再将剩余条目交给所选模型重译一次";
    var noModel = !model.value;
    var target = el("editor-target"), accept = el("btn-review-accept");
    var needsRetry = canRetryItem(current) && reviewColumn(current).status === "review_required";
    var hasText = Boolean(target.value.trim());
    accept.disabled = !hasText || Boolean(currentReviewConflict() || reviewActionIsBusy() || aiReviewIsActive());
    accept.classList.toggle("btn-primary", !needsRetry);
    accept.classList.toggle("btn-secondary", needsRetry);
    accept.textContent = hasText && !editorMatchesSavedText() ? "确认修改并下一条" : "人工确认并下一条";
    var batch = el("btn-retry-failures"), selected = el("btn-retry-selected"), row = el("btn-retry-row");
    var loading = Boolean(state.review.listController || state.review.searchTimer);
    batch.hidden = !state.review.retryTotal;
    batch.disabled = locked || loading || noModel;
    batch.textContent = (local ? "本机修复" : "重试失败项") + " (" + Number(state.review.retryTotal || 0).toLocaleString("zh-CN") + ")";
    batch.title = "仅处理当前筛选与搜索范围内的失败项，跳过人工修改。" + model.title;
    var count = Array.from(state.review.selectedItems.values()).filter(canRetryItem).length;
    selected.hidden = !count;
    selected.textContent = (local ? "本机修复所选" : "重试所选") + " (" + count + ")";
    selected.disabled = locked || noModel || loading || selectionIsBlocked();
    row.hidden = !canRetryItem(current);
    row.classList.toggle("btn-primary", needsRetry);
    row.classList.toggle("btn-secondary", !needsRetry);
    row.disabled = locked || loading || noModel;
    row.title = model.title;
    row.setAttribute("aria-label", local ? "本机修复此条" : "重试此条");
    if (row.lastChild) row.lastChild.textContent = local ? "修复此条" : "重试此条";
    var aiRow = el("btn-ai-review-row"), projectModel = state.review.modelChoices?.["ai-review-model"];
    if (!projectModel || projectModel === "auto") projectModel = state.projectConnectionChanged ? "" : state.projectModel;
    aiRow.title = (projectModel && projectModel.includes(":") ? "优先使用 " + reviewModelLabel(projectModel) : "使用 AI 检查选项")
        + "，最多附带 4 条上下文。独立于重试方式，可能产生用量。";
    aiRow.hidden = !canRetryItem(current);
    aiRow.disabled = locked;
    var inSelection = state.review.selectionOnly && el("ai-review-scope").value === "filter";
    el("ai-auto-retry").disabled = locked || el("ai-review-scope").value === "sample";
    el("btn-ai-review-start").disabled = locked || inSelection || loading;
    el("btn-ai-estimate").disabled = locked || inSelection || loading;
    el("btn-review-sample").disabled = locked || loading;
    el("btn-ai-review-selected").disabled = locked || !count || selectionIsBlocked();
    ["btn-use-reference", "btn-use-proposal"].forEach(function (id) {
        el(id).disabled = Boolean(locked || currentReviewConflict() || !editorMatchesSavedText());
    });
}

async function retryTranslations(scope) {
    if (!activeFilePath() || aiReviewIsActive() || translationInProgress() || reviewActionIsBusy()) return;
    var path = activeFilePath(), review = state.review;
    var model = el("retry-model").value;
    if (!model) { toast("请先选择重试模型", "error"); return; }
    if (review.searchTimer || review.listController || scope === "selected" && selectionIsBlocked()
        || scope === "filter" && review.selectionOnly) return;
    var rows = [];
    if (scope === "selected") {
        rows = Array.from(review.selectedItems.values()).filter(canRetryItem).map(function (item) { return item.row; });
    } else if (scope === "row") {
        var current = review.items.find(function (item) { return item.row === review.selectedRow; });
        if (canRetryItem(current)) rows = [current.row];
    }
    if (scope !== "filter" && !rows.length) { toast("已跳过人工修改，请选择待重译的条目"); return; }
    if (scope === "filter" && !review.retryTotal) return;
    var payload = {
        file_path: path, model: model, rows: rows, scope: scope === "filter" ? "filter" : "selected",
        filter: review.filter, query: review.query || "", search_scope: review.searchScope || "both",
    };
    setReviewActionBusy("retry", scope === "filter" ? "btn-retry-failures" : scope === "row" ? "btn-retry-row" : "btn-retry-selected");
    try {
        if (!await flushReviewDraft() || path !== activeFilePath()) return;
        if (model !== "deterministic:repair" && typeof flushSettingsAutosave === "function" && !await flushSettingsAutosave()) return;
        if (model !== "deterministic:repair") {
            if (typeof translationBudget === "function") payload.budget = translationBudget();
            var plan = await API.post("/review/retry/preflight", payload);
            if (path !== activeFilePath() || review !== state.review) return;
            if (!plan.counts?.total) { toast("当前范围没有可重试的条目"); return; }
            if (!await checkReviewDelivery(plan, payload, false)) return;
        } else {
            el("review-delivery").hidden = true;
        }
        if (path !== activeFilePath() || review !== state.review) return;
        var task = await API.post("/review/retry", payload);
        if (path !== activeFilePath() || review !== state.review) return;
        review.aiTaskId = task.task_id;
        review.retryRows = rows;
        renderAIReviewProgress(task);
        startAIReviewPolling();
    } catch (error) {
        toast(error.message, "error");
    } finally {
        if (review === state.review) setReviewActionBusy();
    }
}

function aiReviewRequest(scope, rows) {
    return {
        file_path: activeFilePath(), scope: scope, rows: rows || [], filter: state.review.filter,
        query: state.review.query || "", search_scope: state.review.searchScope || "both",
        review_model: el("ai-review-model").value || "auto",
        verifier_model: el("ai-verifier-model").value || "auto",
        sensitive_model: el("ai-sensitive-model").value || "auto", auto_apply: scope !== "sample",
        auto_retry: scope !== "sample" && el("ai-auto-retry").checked,
    };
}

async function startAIReview(scope, preview) {
    if (!activeFilePath() || translationInProgress() || aiReviewIsActive() || reviewActionIsBusy()) return;
    if (scope === "selected" && selectionIsBlocked() || scope === "filter" && state.review.selectionOnly) return;
    if (state.review.listController || state.review.searchTimer || !await flushReviewDraft()) return;
    var requestFilePath = activeFilePath();
    var requestGeneration = state.review.aiPollingGeneration;
    var requestedScope = scope;
    var rows = scope === "selected" ? Array.from(state.review.selectedItems.values()).filter(canRetryItem).map(function (item) { return item.row; }) : [];
    if (scope === "row" && state.review.selectedRow != null) { scope = "selected"; rows = [state.review.selectedRow]; }
    if (scope === "selected" && !rows.length) { toast("请先选择需要 AI 复核的条目", "error"); return; }
    var payload = aiReviewRequest(scope, rows);
    var buttonId = requestedScope === "row" ? "btn-ai-review-row" : requestedScope === "selected" ? "btn-ai-review-selected" : "btn-ai-review-start";
    if (preview) setReviewActionBusy("estimate", "btn-ai-estimate");
    else setReviewActionBusy("ai_start", buttonId);
    try {
        if (typeof flushSettingsAutosave === "function" && !await flushSettingsAutosave()) return;
        if (typeof translationBudget === "function") payload.budget = translationBudget();
        var preflight = await API.post("/review/ai/preflight", payload);
        if (requestFilePath !== activeFilePath() || requestGeneration !== state.review.aiPollingGeneration) return;
        if (!preflight.counts?.total) {
            el("review-delivery").hidden = false;
            el("review-delivery").textContent = scope === "sample" ? "当前没有新的高风险译文可供抽检" : "当前范围没有可复核条目";
            return;
        }
        if (!await checkReviewDelivery(preflight, payload, preview)) return;
        if (requestFilePath !== activeFilePath() || requestGeneration !== state.review.aiPollingGeneration) return;
        var task = await API.post("/review/ai/start", payload);
        if (requestFilePath !== activeFilePath() || requestGeneration !== state.review.aiPollingGeneration) return;
        state.review.aiTaskId = task.task_id; state.review.retryRows = rows;
        renderAIReviewProgress(task); startAIReviewPolling();
    } catch (error) {
        if (requestFilePath === activeFilePath() && requestGeneration === state.review.aiPollingGeneration) {
            el("review-delivery").hidden = false;
            el("review-delivery").textContent = error.message;
            el("ai-review-panel").open = true;
        }
    }
    finally { setReviewActionBusy(); }
}

async function loadCurrentAIReview() {
    if (state.review.aiTaskId && aiReviewIsActive()) {
        startAIReviewPolling();
        return;
    }
    var requestFilePath = activeFilePath();
    var requestGeneration = state.review.aiPollingGeneration;
    if (!requestFilePath) return;
    try {
        var payload = await API.get("/review/ai/current?file_path=" + encodeURIComponent(requestFilePath));
        if (requestFilePath !== activeFilePath() || requestGeneration !== state.review.aiPollingGeneration) return;
        if (!payload.task) { state.review.aiTaskId = ""; renderAIReviewProgress(null); return; }
        state.review.aiTaskId = payload.task.task_id; state.review.aiTaskStatus = payload.task.status;
        renderAIReviewProgress(payload.task);
        if (aiReviewIsActive()) startAIReviewPolling();
    } catch (error) {
        if (requestFilePath === activeFilePath() && requestGeneration === state.review.aiPollingGeneration) renderAIReviewProgress(null);
    }
}

function startAIReviewPolling() {
    stopAIReviewPolling();
    var generation = ++state.review.aiPollingGeneration;
    pollAIReview(generation);
}

function stopAIReviewPolling() {
    if (state.review.aiPollingTimer) clearTimeout(state.review.aiPollingTimer);
    state.review.aiPollingTimer = null; state.review.aiPollingGeneration += 1;
}

async function pollAIReview(generation) {
    if (generation !== state.review.aiPollingGeneration || !state.review.aiTaskId) return;
    var requestFilePath = activeFilePath();
    var requestTaskId = state.review.aiTaskId;
    try {
        var task = await API.get("/review/ai/" + encodeURIComponent(requestTaskId) + "/progress");
        if (generation !== state.review.aiPollingGeneration || requestFilePath !== activeFilePath() || requestTaskId !== state.review.aiTaskId) return;
        state.review.aiTaskStatus = task.status; state.review.aiProgress = task; renderAIReviewProgress(task);
        if (["completed", "cancelled", "error"].includes(task.status)) {
            stopAIReviewPolling();
            if (state.review.finishedTaskId !== task.task_id) {
                if (task.status === "completed" && task.token_usage?.total_tokens) {
                    var models = Array.from(new Set(Object.values(task.models || {}))).filter(function (model) {
                        return model && !model.startsWith("deterministic:");
                    });
                    el("review-delivery").textContent = models.map(reviewModelLabel).join("、")
                        + " · 已报告用量 " + Number(task.token_usage.total_tokens).toLocaleString("zh-CN") + " Token";
                }
                state.review.finishedTaskId = task.task_id;
                if (Number((task.counts || {}).applied || 0) > 0) {
                    state.hasUnexportedResult = true;
                    state.exportReady = true;
                }
                var single = state.review.retryRows?.length === 1 ? state.review.retryRows[0] : null;
                if (task.status === "completed") {
                    if (single != null) setReviewRowSelected(single, false);
                    else if (state.review.retryRows?.length) {
                        state.review.retryRows.forEach(function (row) { setReviewRowSelected(row, false); });
                    } else if (!task.sampled) clearReviewSelection();
                }
                if (task.sampled && task.status === "completed" && state.page === "review" && !state.review.searchTimer && editorMatchesSavedText()) {
                    await openReviewSearch({query: "", filter: "sampled"});
                } else await refreshReviewAfterEdit().catch(function (error) { toast(error.message, "error"); });
                // stopAIReviewPolling intentionally advances the generation
                // after a terminal response. The response is still current
                // when the selected file and task remain unchanged, so only
                // those identities guard the post-refresh UI update.
                if (requestFilePath !== activeFilePath() || requestTaskId !== state.review.aiTaskId) return;
                var unresolved = Number((task.counts || {}).unresolved || 0) + Number((task.counts || {}).conflict || 0);
                var retryStopped = task.status === "completed" && task.auto_retry
                    && Number(task.no_progress_rounds || 0) >= 3 && unresolved > 0;
                var completionMessage = task.sampled ? "抽检完成，已保留原译文" : task.quick_retry
                    ? "重试完成，已修复 " + Number((task.counts || {}).fixed || 0) + " 条，未解决 " + unresolved + " 条"
                    : retryStopped
                    ? "自动重试已停止：连续 3 轮没有成功，仍有 " + unresolved + " 条未解决"
                    : "AI 复核完成";
                var title = task.quick_retry ? "重试" : "AI 复核";
                toast(task.status === "completed" ? completionMessage : task.status === "cancelled" ? title + "已停止" : title + "失败，" + task.error, task.status === "completed" && !retryStopped && !unresolved ? "success" : "");
                if (typeof updateActionStates === "function") updateActionStates();
            }
            return;
        }
    } catch (error) {
        if (generation === state.review.aiPollingGeneration && requestFilePath === activeFilePath() && requestTaskId === state.review.aiTaskId) {
            toast("读取 AI 复核进度失败：" + error.message, "error");
        }
    }
    if (generation === state.review.aiPollingGeneration) state.review.aiPollingTimer = setTimeout(function () { pollAIReview(generation); }, 1200);
}

function renderAIReviewProgress(task) {
    task = task || { status: "idle", phase: "idle", current: 0, total: 0, percentage: 0, counts: {}, token_usage: {} };
    state.review.aiTaskStatus = task.status || "idle"; state.review.aiProgress = task;
    var labels = { idle: "未开始", preparing: "准备中", reviewing: "模型复核中", verifying: "正在验证译文",
        applying: "正在安全应用", finalizing: "最终校验", stopping: "正在停止", completed: "已完成",
        cancelled: "已停止", interrupted: "已中断，可继续", error: "失败" };
    var local = task.quick_retry && task.models?.review === "deterministic:repair";
    if (local) labels.reviewing = "本机修复中";
    var badge = el("ai-review-status");
    badge.textContent = labels[task.status] || task.status;
    badge.className = "status-badge " + (task.status === "completed" ? "success" : task.status === "error" ? "danger" : aiReviewIsActive() ? "warning is-working" : "neutral");
    el("ai-review-progress").hidden = !Boolean(task.total || task.status !== "idle");
    var percent = Math.max(0, Math.min(100, Number(task.percentage || 0)));
    el("ai-review-progress-fill").style.width = percent + "%";
    el("ai-review-progress-text").textContent = Number(task.current || 0).toLocaleString("zh-CN") + " / " + Number(task.total || 0).toLocaleString("zh-CN");
    el("ai-review-progress-percent").textContent = percent.toFixed(percent % 1 ? 1 : 0) + "%";
    var counts = task.counts || {}, usage = task.token_usage || {};
    el("ai-review-summary").innerHTML = [
        '<span class="good">系统校正 ' + Number(counts.reclassified || 0) + "</span>",
        '<span class="good">' + (task.sampled ? "有建议 " : "已修复 ") + Number(counts.fixed || 0) + "</span>",
        '<span class="good">机器检查通过 ' + Number(counts.confirmed || 0) + "</span>",
        '<span class="warn">仍无法确认 ' + Number(counts.unresolved || 0) + "</span>",
        "<span>已应用 " + Number(counts.applied || 0) + "</span>",
        "<span>Token " + Number(usage.total_tokens || 0).toLocaleString("zh-CN") + "</span>",
        "<span>用时 " + formatDuration(task.elapsed_seconds || 0) + "</span>",
        task.auto_retry && Number(task.retry_rounds || 0) > 1
            ? "<span>自动重试第 " + Number(task.retry_rounds) + " 轮 · 连续无进展 " + Number(task.no_progress_rounds || 0) + "/3</span>"
            : "",
    ].join("");
    var active = aiReviewIsActive(), busy = reviewActionIsBusy(), locked = active || busy;
    var run = el("review-run"), action = local ? "本机修复" : task.quick_retry ? "重试" : task.sampled ? "抽检" : "AI 检查";
    el("btn-view-sample").hidden = !(task.sampled && task.status === "completed");
    el("review-run-spinner").hidden = !active;
    run.hidden = task.status === "idle";
    var unresolved = Number(counts.unresolved || 0) + Number(counts.conflict || 0);
    el("review-run-note").textContent = task.rolled_back ? "已撤销本次" + action : task.status === "completed"
        ? action + "已完成，" + (task.sampled ? Number(counts.fixed || 0) + " 条建议，未修改译文" : "已应用 " + Number(counts.applied || 0) + " 条")
            + (!local && counts.local ? "（本机修复 " + counts.local + " 条）" : "") + (unresolved ? "，未解决 " + unresolved + " 条" : "")
        : task.status === "error" ? action + "失败，" + (task.error || "请检查模型连接")
        : action + (task.status === "reviewing" ? "中" : " · " + badge.textContent) + (active ? " " + el("ai-review-progress-text").textContent : "");
    el("btn-ai-review-rollback").textContent = "撤销本次" + (task.quick_retry ? action : " AI 检查");
    el("btn-toggle-ai").textContent = "AI 检查" + (task.total ? "与记录" : "选项");
    el("btn-ai-review-start").disabled = locked;
    el("btn-ai-review-selected").disabled = locked || state.review.selectedRows.size === 0;
    el("btn-ai-review-row").disabled = locked;
    el("btn-review-export").disabled = locked || !state.exportReady || translationInProgress();
    el("btn-ai-review-stop").hidden = !["preparing", "reviewing", "verifying"].includes(task.status);
    el("btn-ai-review-resume").hidden = !task.can_resume;
    el("btn-ai-review-rollback").hidden = !task.can_rollback;
    ["ai-review-scope", "ai-review-model", "ai-verifier-model", "ai-sensitive-model", "ai-auto-retry", "btn-ai-sensitive-test"].forEach(function (id) { el(id).disabled = locked; });
    ["btn-review-accept", "btn-review-draft", "btn-review-preserve", "btn-accept-selected"].forEach(function (id) { el(id).disabled = locked || (id === "btn-accept-selected" && state.review.selectedRows.size === 0); });
    el("editor-target").readOnly = locked;
    renderDraftRecovery();
    renderReviewSelectionControls();
    all("[data-review-check]").forEach(function (node) {
        var item = state.review.items.find(function (entry) { return entry.row === Number(node.dataset.reviewCheck); });
        node.disabled = locked || !reviewItemIsSelectable(item);
    });
}

async function stopAIReview() {
    if (!state.review.aiTaskId || !aiReviewIsActive() || reviewActionIsBusy()) return;
    setReviewActionBusy("ai_stop", "btn-ai-review-stop");
    try {
        var task = await API.post("/review/ai/" + encodeURIComponent(state.review.aiTaskId) + "/cancel", {});
        state.review.aiTaskStatus = task.status; renderAIReviewProgress(task);
    } catch (error) { toast(error.message, "error"); }
    finally { setReviewActionBusy(); }
}

async function resumeAIReview() {
    if (!state.review.aiTaskId || aiReviewIsActive() || reviewActionIsBusy()) return;
    if (!await flushReviewDraft()) return;
    setReviewActionBusy("ai_resume", "btn-ai-review-resume");
    try {
        var task = await API.post("/review/ai/" + encodeURIComponent(state.review.aiTaskId) + "/resume", {
            file_path: activeFilePath(), budget: typeof translationBudget === "function" ? translationBudget() : {},
        });
        state.review.finishedTaskId = "";
        state.review.aiTaskStatus = task.status; renderAIReviewProgress(task); startAIReviewPolling();
    } catch (error) { toast(error.message, "error"); }
    finally { setReviewActionBusy(); }
}

async function rollbackAIReview() {
    if (reviewActionIsBusy() || aiReviewIsActive()) return;
    var taskId = state.review.aiTaskId, file = activeFilePath();
    if (!taskId || !file) return;
    if (!await flushReviewDraft()) return;
    if (taskId !== state.review.aiTaskId || file !== activeFilePath()) return;
    setReviewActionBusy("ai_rollback", "btn-ai-review-rollback");
    try {
        var result = await API.post("/review/ai/" + encodeURIComponent(taskId) + "/rollback", { file_path: file });
        if (taskId !== state.review.aiTaskId || file !== activeFilePath()) return;
        toast("已恢复 " + result.restored + " 条；跳过 " + result.skipped + " 条", "success");
        if (result.restored) { state.hasUnexportedResult = true; state.exportReady = true; }
        clearReviewSelection();
        await refreshReviewAfterEdit(); await loadCurrentAIReview();
    } catch (error) { toast(error.message, "error"); }
    finally { setReviewActionBusy(); }
}

async function testAIReviewSensitiveModel() {
    if (aiReviewIsActive() || reviewActionIsBusy() || modelTestsAreBlocked()) return;
    if (!await flushReviewDraft()) return;
    var model = el("ai-sensitive-model").value;
    if (!model || model === "auto") {
        el("ai-sensitive-test-note").textContent = "请先选择要测试的具体模型。";
        return;
    }
    var operation = newModelOperation("review");
    if (!operation) return;
    setReviewActionBusy("ai_test", "btn-ai-sensitive-test");
    var stop = el("btn-stop-ai-test"), note = el("ai-sensitive-test-note");
    el("btn-ai-sensitive-test").hidden = true;
    el("ai-test-spinner").hidden = false;
    stop.hidden = false;
    stop.disabled = false;
    note.textContent = "正在测试 " + modelLabel(model) + "…";
    try {
        var result = await requestModelTest(model, "adult", operation);
        if (!result) { note.textContent = "已停止测试，保留原有结果"; return; }
        if (result.test_status) saveModelTestResult(model, "adult", result.test_status);
        note.textContent = result.nsfw_supported ? "本次成人内容测试通过"
            : result.test_status?.reason_detail || "本次成人内容测试未通过，可选择其他模型。";
    } catch (error) {
        if (error.testStatus) saveModelTestResult(model, "adult", error.testStatus);
        note.textContent = error.message;
    } finally {
        finishModelOperation(operation);
        el("btn-ai-sensitive-test").hidden = false;
        el("ai-test-spinner").hidden = true;
        stop.hidden = true;
        setReviewActionBusy();
        if (state.settings) { renderSettingsModelPicker(); updateSettingsControls(); }
    }
}
