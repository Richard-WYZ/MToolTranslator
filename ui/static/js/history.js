"use strict";

function historyActionIsBusy() {
    return state.history.loading || state.history.clearingAll || state.history.deletingPaths.size > 0;
}

function historyPathKey(path) {
    return String(path || "").replace(/\\/g, "/").toLowerCase();
}

function sameHistoryPath(left, right) {
    return historyPathKey(left) === historyPathKey(right);
}

function syncHistoryActionState() {
    var busy = historyActionIsBusy();
    var status = el("history-busy-status");
    status.hidden = !busy;
    status.querySelector("span:last-child").textContent = state.history.clearingAll
        ? "正在清除历史记录，请稍候…"
        : (state.history.deletingPaths.size ? "正在更新项目…" : "正在加载历史记录…");
    el("page-history").setAttribute("aria-busy", busy ? "true" : "false");
    el("btn-refresh-history").disabled = busy;
    el("btn-history-trash").disabled = busy;
    el("btn-history-undo").disabled = busy;
    all("#history-list button").forEach(function (button) {
        var path = button.dataset.deleteHistoryPath || button.dataset.resumePath || button.dataset.openPath || button.dataset.renameHistoryPath || "";
        var deletingThis = Array.from(state.history.deletingPaths).some(function (item) { return sameHistoryPath(item, path); });
        button.disabled = busy || button.dataset.pathUnavailable === "true";
        button.classList.toggle("is-loading", deletingThis && Boolean(button.dataset.deleteHistoryPath));
    });
}

async function loadRecoveryBanner() {
    try {
        var payload = await API.get("/recovery/sessions");
        var sessions = payload.sessions || [];
        el("recovery-banner").hidden = sessions.length === 0;
        el("recovery-banner-text").textContent = sessions.length ? "最近任务已完成 " + sessions[0].completed + " / " + sessions[0].total + " 条。" : "";
    } catch (error) {
        el("recovery-banner").hidden = true;
    }
}

async function loadHistory() {
    if (state.history.loading) return;
    state.history.loading = true;
    syncHistoryActionState();
    try {
        var results = await Promise.all([API.get("/history/sessions"), API.get("/translate/tasks")]);
        var history = results[0].sessions || [];
        state.history.trashed = results[0].trashed || [];
        var removed = new Set(state.history.trashed.map(function (item) { return historyPathKey(item.file_path); }));
        var tasks = (results[1].tasks || []).filter(function (item) { return !removed.has(historyPathKey(item.file_path)); });
        var recovery = history.filter(function (item) {
            return item.recoverable ?? (item.status === "incomplete" && item.model !== "imported");
        });
        state.history.candidatePaths = new Set(
            history.map(function (item) { return item.file_path; })
                .concat(tasks.map(function (item) { return item.file_path; })).filter(Boolean)
        );
        state.history.projects = mergeHistoryProjects(recovery, history, tasks);
        renderHistoryProjects();
    } catch (error) {
        toast(error.message, "error");
    } finally {
        state.history.loading = false;
        syncHistoryActionState();
    }
}

function mergeHistoryProjects(recovery, checkpoints, tasks) {
    var byPath = new Map();
    function add(item, recoverable) {
        if (!item.file_path) return;
        var key = historyPathKey(item.file_path);
        var previous = byPath.get(key) || {};
        byPath.set(key, Object.assign({}, previous, item, {
            recoverable: Boolean(previous.recoverable || recoverable),
        }));
    }
    checkpoints.forEach(function (item) { add(item, false); });
    recovery.forEach(function (item) { add(item, true); });
    tasks.forEach(function (task) {
        var key = historyPathKey(task.file_path);
        var previous = byPath.get(key) || {};
        // The history endpoint has already reconciled real files and the latest
        // task. A stale completed task must not hide a newer failed attempt.
        if (previous.history_state) return;
        add(Object.assign({}, previous, {
            file_path: task.file_path, file_name: task.file_name || previous.file_name,
            model: task.model || previous.model, status: task.status || previous.status,
            task_id: task.task_id || task.id || "",
            updated_at: task.finished_at || task.started_at || previous.updated_at,
            completed: previous.completed == null ? Number(task.percentage || 0) : previous.completed,
            total: previous.total == null ? 100 : previous.total,
            review_required: previous.review_required == null ? Number((task.review_summary || {}).review_required || 0) : previous.review_required,
            review_queue_size: previous.review_queue_size == null
                ? Number((task.review_summary || {}).review_required || 0) + Number((task.review_summary || {}).translated_needs_review || 0)
                : previous.review_queue_size,
            file_exists: previous.file_exists !== false,
        }), false);
    });
    return Array.from(byPath.values()).map(function (item) {
        item.review_queue_size = Number(item.review_queue_size || 0)
            || Number(item.review_required || 0) + Number(item.translated_needs_review || 0);
        item.active = item.history_state === "active" || ["starting", "running", "paused", "stopping", "finalizing"].includes(item.status);
        item.recoverable = !item.active && Boolean(item.recoverable)
            && !["completed", "done", "exported"].includes(item.status);
        item.finished = !item.active && !item.recoverable && !item.import_only
            && !["damaged", "missing", "interrupted", "conflict"].includes(item.history_state)
            && (["completed", "done", "exported"].includes(item.status) || Boolean(item.total && item.completed >= item.total));
        return item;
    }).sort(function (left, right) {
        if (left.active !== right.active) return left.active ? -1 : 1;
        function timestamp(value) { return typeof value === "number" ? value * 1000 : Date.parse(value) || 0; }
        return timestamp(right.updated_at) - timestamp(left.updated_at);
    });
}

function historyStatus(item) {
    if (item.removal_interrupted) return "删除中断，可恢复剩余文件";
    if (item.history_state === "missing") return "缺少工作副本";
    if (item.history_state === "damaged") return "文件异常";
    if (item.history_state === "conflict") return "译文有差异";
    if (item.interruption) return "已中断";
    if (item.can_rebuild) return "译文待恢复";
    if (item.active) return item.status === "reviewing" ? "检查进行中" : item.status === "paused" ? "已暂停" : "翻译进行中";
    if (item.review_resume) return item.review_resume.quick_retry ? "重试已中断" : "AI 检查已中断";
    if (item.import_only) return "已导入";
    if (item.recoverable) return "可继续翻译";
    if (item.model === "imported") return "已有译文";
    return item.review_queue_size ? "待检查" : item.finished ? "已完成" : "未完成";
}

function historyActions(item) {
    var path = escapeHtml(item.file_path);
    if (state.history.showTrash) {
        return '<button class="btn btn-secondary btn-sm" data-restore-path="' + path + '">恢复项目</button>'
            + (item.can_purge === false ? "" : '<button class="btn btn-danger-ghost btn-sm" data-purge-path="' + path + '">彻底删除</button>');
    }
    var unavailable = item.file_exists === false || item.history_state === "damaged" || item.history_state === "conflict";
    var buttons = [];
    if (item.review_required > 0 && !unavailable && item.output_exists !== false) {
        buttons.push('<button class="btn btn-danger-ghost btn-sm" data-open-path="' + path + '" data-history-filter="required">'
            + Number(item.review_required).toLocaleString("zh-CN") + ' 条失败</button>');
    }
    if (item.history_state === "conflict") {
        buttons.push('<button class="btn btn-primary btn-sm" data-compare-path="' + path + '">比较两个版本</button>');
    } else if (item.can_rebuild) {
        buttons.push('<button class="btn btn-secondary btn-sm" data-rebuild-path="' + path + '">从断点恢复译文</button>');
    } else if (unavailable) {
        if (item.can_view_output) buttons.push('<a class="btn btn-secondary btn-sm" download href="/api/history/session/backup?file_path='
            + encodeURIComponent(item.file_path) + '">取回译文</a>');
        if (item.can_relink) buttons.push('<button class="btn btn-secondary btn-sm" data-relink-path="' + path + '">找回原文件</button>');
    } else if (item.recoverable) {
        if (item.output_exists) buttons.push('<button class="btn btn-secondary btn-sm" data-open-path="' + path + '">查看译文</button>');
        buttons.push('<button class="btn btn-primary btn-sm" data-resume-path="' + path + '">'
            + (item.connection_changed ? "选择新模型" : "继续翻译") + '</button>');
    } else {
        var label = item.active ? "查看进度" : item.import_only ? "打开文件" : item.review_resume ? "查看中断任务" : "查看译文";
        buttons.push('<button class="btn btn-primary btn-sm" data-open-path="' + path + '">' + label + '</button>');
    }
    var details = '<details class="history-more"><summary>更多</summary><div class="button-row">';
    if (!unavailable && !item.active) {
        if (item.temporary_bytes) {
            details += '<button class="btn btn-ghost btn-sm" data-clean-path="' + path
                + '" title="只清理与已保存版本完全相同的临时副本">清理重复临时文件（' + formatSize(item.temporary_bytes) + '）</button>';
        }
        details += '<button class="btn btn-ghost btn-sm" data-rename-history-path="' + path
            + '" data-project-name="' + escapeHtml(item.project_name || "") + '" data-project-display-name="'
            + escapeHtml(item.project_display_name || "") + '">重命名</button>';
    }
    if (!item.active) details += '<button class="btn btn-danger-ghost btn-sm" data-delete-history-path="' + path + '">移至最近删除</button>';
    details += '</div><small class="history-source">' + escapeHtml(item.original_path || item.file_path) + '</small>';
    if (item.size_bytes) details += '<small>项目占用 ' + formatSize(item.size_bytes) + '</small>';
    if (item.usage_totals?.total_tokens) details += '<small>累计翻译用量 ' + Number(item.usage_totals.total_tokens).toLocaleString("zh-CN") + ' Token</small>';
    (item.exports || []).slice().reverse().forEach(function (record) {
        if (!record || typeof record !== "object") return;
        var action = {overwrite: "已覆盖原文件", save: "已另存", download: "已生成下载"}[record.action] || "已导出";
        details += '<small>' + action + '　' + escapeHtml(record.name) + '　' + escapeHtml(formatDate(record.time)) + '</small>';
    });
    details += '</details>';
    return buttons.join("") + details;
}

function renderHistoryProjects() {
    var query = el("history-search").value.trim().normalize("NFKC").toLowerCase();
    var trash = Boolean(state.history.showTrash);
    var filter = trash ? "all" : el("history-status-filter").value || "all";
    var projects = (trash ? state.history.trashed : state.history.projects) || [];
    el("history-status-filter").hidden = trash;
    el("btn-history-trash").textContent = trash ? "返回项目" : "最近删除 (" + (state.history.trashed || []).length + ")";
    el("btn-history-trash").setAttribute("aria-pressed", String(trash));
    el("history-title").textContent = trash ? "最近删除" : "我的项目";
    var rows = projects.filter(function (item) {
        var text = [item.project_display_name, item.project_name, item.file_name, item.original_path, item.session_id,
            item.model, item.version_label, item.history_note, historyStatus(item)].join(" ").normalize("NFKC").toLowerCase();
        if (query && !text.includes(query)) return false;
        if (filter === "unfinished") return !item.finished;
        if (filter === "interrupted") return Boolean(item.recoverable || item.review_resume || ["interrupted", "missing", "damaged", "conflict"].includes(item.history_state));
        if (filter === "review") return item.review_queue_size > 0 || Boolean(item.review_resume);
        if (filter === "completed") return item.finished;
        return true;
    });
    el("history-count").textContent = rows.length + " / " + projects.length;
    if (!rows.length) {
        el("history-list").innerHTML = '<div class="empty-state compact">'
            + (projects.length ? "没有符合筛选条件的项目" : trash ? "最近删除为空" : "导入文件后，项目和进度会保存在这里。") + '</div>';
        return;
    }
    function renderVersion(item) {
        var progress = item.review_resume || item;
        var total = Number(progress.total || 0), current = Number(progress.current ?? progress.completed ?? 0);
        var percent = total ? Math.min(100, Math.round(current * 100 / total)) : 0;
        var label = item.project_display_name || item.project_name || item.file_name || "未命名项目";
        var model = item.model && !["incremental", "imported"].includes(item.model) ? modelLabel(item.model) : "";
        var info = [item.version_label, item.file_name === label ? "" : item.file_name, model, historyStatus(item),
            trash && item.size_bytes ? formatSize(item.size_bytes) : "",
            (trash ? "移除于 " : "") + formatDate(trash ? item.trashed_at : item.updated_at)].filter(Boolean);
        var progressText = current.toLocaleString("zh-CN") + " / " + total.toLocaleString("zh-CN")
            + (item.review_queue_size && !item.review_resume ? " · 待检查 " + item.review_queue_size : "");
        return '<article class="history-item"><div class="history-main"><strong title="' + escapeHtml(item.original_path || item.file_path)
            + '">' + escapeHtml(label) + '</strong><span>' + escapeHtml(info.join(" · ")) + '</span>'
            + (total && !trash ? '<div class="history-progress"><div class="mini-progress"><i style="width:' + percent
                + '%"></i></div><span>' + progressText + '</span></div>' : '')
            + (item.history_note && !trash ? '<small class="history-note">' + escapeHtml(item.history_note) + '</small>' : '')
            + '</div><div class="history-actions">' + historyActions(item) + '</div></article>';
    }
    var families = new Map();
    rows.forEach(function (row) {
        var id = trash ? row.file_path : row.family_id || row.file_path;
        if (!families.has(id)) families.set(id, []);
        families.get(id).push(row);
    });
    el("history-list").innerHTML = Array.from(families.values()).map(function (versions) {
        if (versions.length === 1) return renderVersion(versions[0]);
        var head = versions.find(function (v) { return v.active; })
            || versions.find(function (v) { return !v.version_label || v.version_label === "增量版本"; }) || versions[0];
        return renderVersion(head) + '<details class="version-fold"' + (query || filter !== "all" ? " open" : "") + '>'
            + '<summary>其他版本（' + (versions.length - 1) + '）</summary>'
            + versions.filter(function (v) { return v !== head; }).map(renderVersion).join("") + '</details>';
    }).join("");
    syncHistoryActionState();
}

function initHistoryWorkspace() {
    el("btn-history-trash").addEventListener("click", function () {
        state.history.showTrash = !state.history.showTrash;
        el("history-search").value = "";
        showHistoryFeedback("");
        renderHistoryProjects();
    });
    el("btn-history-undo").addEventListener("click", function () {
        if (state.history.lastRemoved) changeHistoryState(state.history.lastRemoved, "restore");
    });
    el("history-purge").addEventListener("close", function () {
        var path = state.history.purgePath;
        state.history.purgePath = "";
        if (path && this.returnValue === "delete") changeHistoryState(path, "purge");
    });
    el("btn-refresh-history").addEventListener("click", loadHistory);
    el("history-search").addEventListener("input", renderHistoryProjects);
    el("history-status-filter").addEventListener("change", renderHistoryProjects);
    el("history-list").addEventListener("click", function (event) {
        var remove = event.target.closest("[data-delete-history-path]");
        var resume = event.target.closest("[data-resume-path]");
        var open = event.target.closest("[data-open-path]");
        var rename = event.target.closest("[data-rename-history-path]");
        var restore = event.target.closest("[data-restore-path]");
        var purge = event.target.closest("[data-purge-path]");
        var relink = event.target.closest("[data-relink-path]");
        var rebuild = event.target.closest("[data-rebuild-path]");
        var compare = event.target.closest("[data-compare-path]");
        var clean = event.target.closest("[data-clean-path]");
        if (clean) cleanTemporaryCopies(clean.dataset.cleanPath);
        else if (compare) showVersionDifferences(compare.dataset.comparePath, 0);
        else if (restore) changeHistoryState(restore.dataset.restorePath, "restore");
        else if (purge) askToPurgeHistory(purge.dataset.purgePath);
        else if (relink) relinkHistorySource(relink.dataset.relinkPath);
        else if (rebuild) recoverHistoryFile(rebuild.dataset.rebuildPath);
        else if (remove) deleteHistory(remove.dataset.deleteHistoryPath);
        else if (resume) resumeHistory(resume.dataset.resumePath);
        else if (open) adoptHistoryFile(open.dataset.openPath, { filter: open.dataset.historyFilter });
        else if (rename) editHistoryName(rename);
    });
}

async function cleanTemporaryCopies(path) {
    if (historyActionIsBusy()) return;
    state.history.deletingPaths.add(path);
    syncHistoryActionState();
    try {
        var result = await API.post("/history/session/clean-temporary", {file_path: path});
        showHistoryFeedback("已释放 " + formatSize(result.freed) + "，保留所有项目记录。");
        await loadHistory();
    } catch (error) { toast(error.message, "error"); }
    finally { state.history.deletingPaths.delete(path); syncHistoryActionState(); }
}

async function adoptHistoryFile(path, options) {
    options = options || {};
    var project = (state.history.projects || []).find(function (item) { return sameHistoryPath(item.file_path, path); });
    if (activeFilePath() && sameHistoryPath(activeFilePath(), path)) {
        if (options.filter) await openReviewSearch({ query: "", scope: "both", filter: options.filter });
        else if (options.navigate !== false) navigate(project?.import_only || ["starting", "running", "paused", "stopping", "finalizing"].includes(state.taskStatus) ? "translate" : "review");
        return true;
    }
    if (!(await ensureCanReplaceFile())) return false;
    try {
        // Check readability before changing the current workspace. The current
        // project's saved working copy and checkpoint remain in history.
        var request = state.history.openRequest = (state.history.openRequest || 0) + 1;
        var preview = await API.get("/preview?path=" + encodeURIComponent(path) + "&limit=10");
        if (request !== state.history.openRequest || !await ensureCanReplaceFile()) return false;
        var item = (state.history.projects || []).find(function (project) { return sameHistoryPath(project.file_path, path); }) || {};
        resetFile();
        state.filePath = path;
        state.sourceFilePath = path;
        state.originalFilePath = item.original_path || "";
        state.fileName = item.file_name || path.split(/[\\/]/).pop();
        state.sessionId = item.session_id || path.split(/[\\/]/).slice(-2, -1)[0] || "";
        state.preview = preview;
        state.fileSize = preview.file_size || 0;
        state.projectName = item.project_display_name || item.project_name || "";
        state.reviewOnly = item.model === "imported";
        state.incremental = item.model === "incremental";
        state.projectModel = !state.incremental && !state.reviewOnly && item.model || "";
        state.projectConnectionChanged = Boolean(item.connection_changed);
        state.projectFailures = item.review_required || 0;
        state.runMode = state.projectModel ? "saved" : state.incremental ? "remaining" : "";
        state.taskId = item.task_id || "";
        state.reopenedComplete = Boolean(!state.reviewOnly && item.finished);
        var live = item.active && item.status !== "reviewing" && state.taskId;
        if (live) state.taskStatus = item.status;
        if (item.recoverable) state.reopenedPartial = true;
        if (item.output_exists) state.exportReady = true;
        state.totalRows = preview.total_rows || 0;
        state.hasUnexportedResult = Number(item.completed || 0) > 0;
        renderFile();
        if (typeof renderRouteMap === "function") renderRouteMap();
        updateActionStates();
        if (live) startPolling();
        if (options.filter) await openReviewSearch({ query: "", scope: "both", filter: options.filter });
        else if (options.navigate !== false) navigate(live || item.import_only ? "translate" : "review");
        return true;
    } catch (error) { toast(error.message, "error"); return false; }
}

async function resumeHistory(path) {
    if (settingsTaskIsActive()) { toast("请先等待当前任务结束", "error"); return; }
    try {
        if (!(await adoptHistoryFile(path, { navigate: false }))) return;
        navigate("translate");
        var item = state.history.projects.find(function (p) { return sameHistoryPath(p.file_path, path); });
        if (!item || !item.model || item.model === "incremental") return;
        state.projectModel = item.model;
        state.projectConnectionChanged = Boolean(item.connection_changed);
        setRunMode(item.connection_changed ? "remaining" : "saved");
        if (!item.connection_changed) await startTranslation();
    } catch (error) {
        if (sameHistoryPath(activeFilePath(), path)) navigate("translate");
        toast(error.message, "error");
    }
}

function showHistoryFeedback(text, undoPath) {
    state.history.lastRemoved = undoPath || "";
    el("history-feedback").hidden = !text;
    el("history-message").textContent = text;
    el("btn-history-undo").hidden = !undoPath;
}

function askToPurgeHistory(path) {
    var item = (state.history.trashed || []).find(function (entry) { return sameHistoryPath(entry.file_path, path); });
    if (!item || item.can_purge === false || historyActionIsBusy()) return;
    var dialog = el("history-purge");
    state.history.purgePath = path;
    el("purge-project").textContent = item.project_display_name || item.file_name;
    el("purge-impact").textContent = "将删除这个版本的工作副本、译文、术语和进度"
        + (item.size_bytes ? "，约释放 " + formatSize(item.size_bytes) : "")
        + "。其他版本、游戏原文件和另存的译文会保留。";
    dialog.returnValue = "cancel";
    dialog.showModal();
}

async function deleteHistory(path) {
    return changeHistoryState(path, "trash");
}

async function changeHistoryState(path, action) {
    if (historyActionIsBusy()) return;
    var removing = action === "trash";
    var projects = removing ? state.history.projects : state.history.trashed;
    var project = (projects || []).find(function (item) { return sameHistoryPath(item.file_path, path); });
    if (!removing && !project) return;
    var current = sameHistoryPath(activeFilePath(), path);
    if (project?.active || current && (settingsTaskIsActive() || state.exportBusy || state.review?.actionBusy)) {
        toast("请等当前任务结束后再移除", "error");
        return;
    }
    state.history.deletingPaths.add(path);
    syncHistoryActionState();
    try {
        if (current && removing && !await flushReviewDraft()) {
            toast("当前译文尚未保存，项目已保留", "error");
            return;
        }
        if (action === "purge") {
            if (!state.history.showTrash || project.can_purge === false) return;
            await API.delete("/history/session?file_path=" + encodeURIComponent(path) + "&trashed_only=true");
        } else {
            var route = removing ? "/history/session/trash" : "/history/session/restore";
            await API.post(route, {file_path: path});
        }
        if (removing && sameHistoryPath(activeFilePath(), path)) resetFile();
        var label = project?.project_display_name || project?.file_name || "项目";
        showHistoryFeedback(label + (removing ? " 已移至最近删除" : action === "restore" ? " 已恢复" : " 已彻底删除"),
            removing ? path : "");
        await Promise.all([loadHistory(), loadRecoveryBanner()]);
    } catch (error) {
        toast(error.message, "error");
    } finally {
        state.history.deletingPaths.delete(path);
        syncHistoryActionState();
    }
}

function relinkHistorySource(path) {
    var input = document.createElement("input");
    input.type = "file";
    input.accept = ".json,application/json";
    input.addEventListener("change", function () {
        if (input.files[0]) recoverHistoryFile(path, input.files[0]);
    }, { once: true });
    input.click();
}

async function recoverHistoryFile(path, source) {
    if (historyActionIsBusy()) return;
    state.history.deletingPaths.add(path);
    syncHistoryActionState();
    try {
        if (source) {
            var form = new FormData();
            form.append("file_path", path);
            form.append("file", source);
            var response = await fetch("/api/history/session/relink", {method: "POST", body: form});
            if (!response.ok) {
                var error = await response.json().catch(function () { return {}; });
                throw new Error(error.detail || "工作副本恢复失败");
            }
        } else {
            await API.post("/history/session/rebuild", {file_path: path});
        }
        showHistoryFeedback(source ? "原文件匹配，已找回工作副本" : "已从断点恢复译文，未调用模型");
        await Promise.all([loadHistory(), loadRecoveryBanner()]);
        if (sameHistoryPath(path, activeFilePath())) await refreshExportState();
    } catch (error) {
        showHistoryFeedback(error.message);
    } finally {
        state.history.deletingPaths.delete(path);
        syncHistoryActionState();
    }
}

function editHistoryName(button) {
    var article = button.closest(".history-item");
    var title = article.querySelector(".history-main strong");
    if (!title || historyActionIsBusy()) return;
    article.querySelector("details").open = false;
    var form = document.createElement("form");
    form.className = "history-name-editor";
    form.innerHTML = '<input maxlength="80" aria-label="项目名称" placeholder="留空恢复自动名称">'
        + '<button type="submit" class="btn btn-primary btn-sm">保存</button>'
        + '<button type="button" class="btn btn-ghost btn-sm">取消</button>';
    var input = form.querySelector("input");
    input.value = button.dataset.projectName || button.dataset.projectDisplayName || "";
    title.replaceWith(form);
    input.select();
    function cancel() { form.replaceWith(title); }
    form.querySelector('button[type="button"]').onclick = cancel;
    input.onkeydown = function (event) {
        if (event.key === "Escape" && !event.isComposing) { event.preventDefault(); cancel(); }
    };
    form.onsubmit = async function (event) {
        event.preventDefault();
        if (historyActionIsBusy()) return;
        input.disabled = true;
        try { await renameHistoryProject(button.dataset.renameHistoryPath, input.value.trim()); }
        finally { input.disabled = false; }
    };
}

async function renameHistoryProject(path, nextName) {
    if (historyActionIsBusy()) return;
    state.history.loading = true;
    syncHistoryActionState();
    var saved = false;
    try {
        var result = await API.put("/history/session/name", { file_path: path, project_name: nextName });
        saved = true;
        if (sameHistoryPath(activeFilePath(), path)) {
            state.projectName = result.project_display_name || nextName || state.fileName;
        }
        toast(nextName.trim() ? "项目名称已更新" : "已恢复自动项目名称", "success");
    } catch (error) {
        toast(error.message, "error");
    } finally {
        state.history.loading = false;
        if (saved) await loadHistory();
        else syncHistoryActionState();
    }
}
