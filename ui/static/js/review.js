"use strict";

var reviewDrafts = new Map();
var reviewDraftTimer = null;
var reviewDraftBridgeState = null;
var reviewDraftBridgeInFlight = false;
var reviewDraftStoreReady = false;
var reviewDraftStoreInFlight = false;
var reviewDraftStoreSnapshot = null;
var reviewDraftStoreRestore = null;
var reviewDraftTouched = new Set();

function reviewDraftKey(path, row) { return JSON.stringify([path, Number(row)]); }

function reviewDraftSnapshot() {
    return Array.from(reviewDrafts.values()).map(function (draft) {
        return { path: draft.path, row: draft.row, text: draft.text, original: draft.original, base_text: draft.base_text };
    });
}

function mergeReviewDrafts(cached, requireBaseline) {
    if (!Array.isArray(cached)) return;
    cached.forEach(function (draft) {
        if (!draft || typeof draft.path !== "string" || !Number.isInteger(draft.row)
            || typeof draft.text !== "string" || typeof draft.original !== "string"
            || (requireBaseline && typeof draft.base_text !== "string")) return;
        var key = reviewDraftKey(draft.path, draft.row);
        if (!reviewDrafts.has(key) && !reviewDraftTouched.has(key)) {
            reviewDrafts.set(key, Object.assign({}, draft, { version: 1, recovered: true }));
        }
    });
}

function syncReviewDraftStore() {
    var bridge = window.pywebview && window.pywebview.api;
    if (!reviewDraftStoreReady || reviewDraftStoreInFlight || !bridge
        || typeof bridge.set_workspace_drafts !== "function") return;
    var snapshot = JSON.stringify(reviewDraftSnapshot());
    if (snapshot === reviewDraftStoreSnapshot) return;
    reviewDraftStoreSnapshot = snapshot;
    reviewDraftStoreInFlight = true;
    Promise.resolve().then(function () {
        return bridge.set_workspace_drafts("review", JSON.parse(snapshot));
    }).then(function () {
        reviewDraftStoreInFlight = false;
        syncReviewDraftStore();
    }, function () {
        reviewDraftStoreInFlight = false;
        reviewDraftStoreSnapshot = null;
        if (JSON.stringify(reviewDraftSnapshot()) !== snapshot) syncReviewDraftStore();
    });
}

function restoreReviewDraftStore() {
    var bridge = window.pywebview && window.pywebview.api;
    if (!bridge || typeof bridge.get_workspace_drafts !== "function") return Promise.resolve();
    if (reviewDraftStoreRestore) return reviewDraftStoreRestore;
    reviewDraftStoreReady = false;
    reviewDraftStoreRestore = Promise.resolve().then(function () {
        return bridge.get_workspace_drafts("review");
    }).then(function (cached) {
        mergeReviewDrafts(cached);
        reviewDraftStoreReady = true;
        persistReviewDrafts();
        var draft = reviewDrafts.get(reviewDraftKey(state.review.editorFilePath, state.review.editorRow));
        if (draft && (draft.original !== state.review.editorSource
            || typeof draft.base_text === "string" && draft.base_text !== state.review.editorSavedText)) {
            draft.conflict = true;
        }
        if (draft && !draft.conflict && editorMatchesSavedText()) {
            el("editor-target").value = draft.text;
            reviewSaveNote(typeof draft.base_text === "string" ? "已恢复未保存草稿" : "旧版草稿尚未写回，可点击保存草稿");
        }
        renderDraftRecovery();
    }).catch(function () {
        // Keep both the local copy and unread native drafts when the bridge is unavailable.
    }).finally(function () { reviewDraftStoreRestore = null; });
    return reviewDraftStoreRestore;
}

function syncPendingReviewDraft() {
    var bridge = window.pywebview && window.pywebview.api;
    if (!bridge || typeof bridge.set_pending_review_draft !== "function") return;
    if (reviewDraftBridgeInFlight) return;
    var pending = reviewDrafts.size > 0;
    if (reviewDraftBridgeState === pending) return;
    reviewDraftBridgeState = pending;
    reviewDraftBridgeInFlight = true;
    try {
        Promise.resolve(bridge.set_pending_review_draft(pending)).then(function () {
            reviewDraftBridgeInFlight = false;
            // A fast save can clear the draft while the native "pending" push
            // is still running. Send the latest value only after it completes.
            syncPendingReviewDraft();
        }, function () {
            reviewDraftBridgeInFlight = false;
            reviewDraftBridgeState = null;
            if ((reviewDrafts.size > 0) !== pending) syncPendingReviewDraft();
        });
    } catch (error) { reviewDraftBridgeState = null; reviewDraftBridgeInFlight = false; }
}

function persistReviewDrafts() {
    renderDraftRecovery();
    var snapshot = JSON.stringify(reviewDraftSnapshot());
    try {
        sessionStorage.setItem("lgt.reviewDrafts", snapshot);
    } catch (error) { /* The in-memory draft remains available when browser storage is full. */ }
    try { localStorage.setItem("lgt.reviewDrafts", snapshot); } catch (error) { /* Retain other copies. */ }
    syncPendingReviewDraft();
    syncReviewDraftStore();
}

function reviewSaveNote(message, failed) {
    el("editor-save-note").textContent = message || "";
    el("editor-save-note").className = "hint" + (failed ? " draft-save-error" : "");
}

function editorMatchesSavedText() {
    // Browsers expose textarea newlines as LF. Keep the raw saved text for
    // optimistic concurrency, including CRLF and mixed line endings.
    return el("editor-target").value.replace(/\r\n?/g, "\n")
        === String(state.review.editorSavedText || "").replace(/\r\n?/g, "\n");
}

function captureReviewDraft(fromInput) {
    var path = state.review.editorFilePath, row = state.review.editorRow;
    if (!path || row == null || path !== activeFilePath() || el("review-editor").hidden) return null;
    var text = el("editor-target").value;
    var key = reviewDraftKey(path, row), draft = reviewDrafts.get(key);
    // Inspecting a cached draft after a restart must never write it back
    // before the server's current source and translation have been read.
    if (draft?.conflict || draft?.recovered && fromInput !== true) return null;
    if (draft && fromInput === true) draft.recovered = false;
    if (editorMatchesSavedText() && !draft?.saving) {
        if (draft && !draft.conflict && typeof draft.base_text === "string") {
            reviewDrafts.delete(key);
            reviewDraftTouched.add(key);
            persistReviewDrafts();
        }
        if (!draft || draft.conflict || typeof draft.base_text === "string") return null;
    }
    if (!draft || draft.conflict) draft = { path: path, row: row, original: state.review.editorSource, base_text: state.review.editorSavedText, version: 0 };
    // Restored legacy text has no saved baseline. Reading, blurring or leaving
    // its editor must not turn it into permission to overwrite newer output.
    if (typeof draft.base_text !== "string" && fromInput === true) draft.base_text = state.review.editorSavedText;
    if (draft.text !== text) { draft.text = text; draft.version += 1; draft.error = ""; }
    reviewDrafts.set(key, draft);
    reviewDraftTouched.add(key);
    persistReviewDrafts();
    return draft;
}

async function presentReviewConflict(draft) {
    var key = reviewDraftKey(draft.path, draft.row);
    var review = state.review;
    if (reviewDrafts.has(key) && reviewDrafts.get(key) !== draft) draft = reviewDrafts.get(key);
    draft.recovered = true;
    draft.conflict = true;
    draft.deferred = false;
    draft.needsReload = true;
    reviewDrafts.set(key, draft);
    reviewDraftTouched.add(key);
    persistReviewDrafts();
    try {
        var fresh = await API.get("/review?file_path=" + encodeURIComponent(draft.path) + "&row=" + draft.row);
        if (review !== state.review || draft.path !== activeFilePath() || reviewDrafts.get(key) !== draft) return;
        if (fresh.row !== draft.row || !fresh.columns?.length) throw new Error("条目已变化，请重新加载");
        draft.needsReload = false;
        var index = review.items.findIndex(function (item) { return item.row === draft.row; });
        if (index >= 0) review.items[index] = fresh;
        setReviewRowSelected(draft.row, false);
        renderReviewQueue(true);
        if (review.editorRow === draft.row) {
            renderReviewEditor(fresh);
            el("draft-conflict").scrollIntoView?.({block: "nearest"});
        }
    } catch (error) {
        if (review === state.review) reviewSaveNote("已保留本机草稿，重新打开此条可读取最新译文", true);
    }
}

async function saveReviewDraftEntry(draft) {
    if (typeof draft.base_text !== "string") return true;
    if (draft.saving) return draft.saving;
    draft.saving = (async function () {
        while (reviewDrafts.get(reviewDraftKey(draft.path, draft.row)) === draft) {
            var version = draft.version, text = draft.text;
            if (!text.trim()) {
                draft.error = "译文为空，尚未写回；请继续编辑。";
                if (state.review.editorFilePath === draft.path && state.review.editorRow === draft.row) reviewSaveNote(draft.error, true);
                return false;
            }
            if (state.review.editorFilePath === draft.path && state.review.editorRow === draft.row) reviewSaveNote("正在保存草稿…");
            try {
                var result = await API.post("/review/save", { file_path: draft.path, row: draft.row, col: 0, text: text, action: "draft", expected_original: draft.original, expected_translation: draft.base_text });
                draft.base_text = result.text ?? text;
                var item = state.review.items.find(function (entry) { return entry.row === draft.row; });
                if (activeFilePath() === draft.path && item) {
                    var column = reviewColumn(item);
                    if (column.status === "review_required" && !column.manual_action && !column.derived_review) {
                        state.review.retryTotal = Math.max(0, (state.review.retryTotal || 0) - 1);
                    }
                    column.translated = draft.base_text;
                    column.status = "translated_needs_review";
                    column.manual_confirmed = false;
                    column.manual_action = "draft";
                    state.review.refreshAfterDraft = true;
                    column.violations = result.violations || [];
                    column.review_reasons = [];
                    column.reason_labels = [];
                    column.ai_review = {};
                    if (state.review.editorRow === draft.row) el("editor-sample").hidden = true;
                    column.is_refusal = false;
                    if (state.review.selectedRows.has(draft.row)) state.review.selectedItems.set(draft.row, item);
                    renderReviewQueue(true);
                }
                if (activeFilePath() === draft.path) {
                    state.hasUnexportedResult = true;
                    state.exportReady = true;
                    if ("undo_batch" in result) state.review.undoBatch = result.undo_batch;
                    if (result.stats) renderReviewStats(result.stats);
                    if (result.filter_counts) renderReviewFilters(result.filter_counts);
                    if (typeof updateActionStates === "function") updateActionStates();
                }
                if (state.review.editorFilePath === draft.path && state.review.editorRow === draft.row) state.review.editorSavedText = draft.base_text;
                if (version !== draft.version) { persistReviewDrafts(); continue; }
                reviewDrafts.delete(reviewDraftKey(draft.path, draft.row));
                reviewDraftTouched.add(reviewDraftKey(draft.path, draft.row));
                persistReviewDrafts();
                if (state.review.editorFilePath === draft.path && state.review.editorRow === draft.row) {
                    reviewSaveNote("草稿已保存 · 尚未人工确认");
                    el("editor-status").textContent = "人工草稿";
                    el("editor-status").className = "status-badge warning";
                    el("editor-issues").classList.toggle("danger", false);
                    el("editor-issues").hidden = !result.violations?.length;
                    el("editor-issues").innerHTML = reviewIssuesHtml(result.violations || []);
                    renderRetryControls();
                    if (!result.stats) refreshReviewCount();
                }
                return true;
            } catch (error) {
                if (error.httpStatus === 409) {
                    await presentReviewConflict(draft);
                    return false;
                }
                draft.error = error.message || "保存失败";
                if (state.review.editorFilePath === draft.path && state.review.editorRow === draft.row) {
                    reviewSaveNote("草稿保存失败，编辑仍保留在本机。点击“保存草稿”重试：" + draft.error, true);
                }
                return false;
            }
        }
        return true;
    })();
    try { return await draft.saving; }
    finally { draft.saving = null; }
}

async function flushReviewDraft(explicitKey) {
    clearTimeout(reviewDraftTimer);
    captureReviewDraft();
    var pending = Array.from(reviewDrafts.values()).filter(function (draft) {
        return draft.path === activeFilePath() && !draft.conflict && !draft.recovered && typeof draft.base_text === "string";
    });
    if (!pending.length) return true;
    if (aiReviewIsActive()) { reviewSaveNote("AI 检查期间暂不能保存；本地草稿已保留", true); return false; }
    for (var draft of pending) {
        if (explicitKey === reviewDraftKey(draft.path, draft.row)) {
            if (draft.saving && !await draft.saving) return false;
            continue;
        }
        if (!await saveReviewDraftEntry(draft)) return false;
    }
    return true;
}

function reviewHasPendingDraft() {
    captureReviewDraft();
    return reviewDrafts.size > 0;
}

function scheduleReviewDraft() {
    var draft = captureReviewDraft(true);
    showTargetMatches();
    renderRetryControls();
    clearTimeout(reviewDraftTimer);
    if (!draft) { reviewSaveNote("修改后自动保存草稿"); return; }
    reviewSaveNote("编辑已保留，稍后自动保存草稿…");
    reviewDraftTimer = setTimeout(function () { flushReviewDraft(); }, 700);
}

function reviewSearchParams() {
    return "&query=" + encodeURIComponent(state.review.query || "")
        + "&scope=" + encodeURIComponent(state.review.searchScope || "both");
}

function reviewFold(text) {
    return text.normalize("NFKC").toLowerCase().replace(/ß/g, "ss").replace(/ς/g, "σ");
}

// Keep a mapping to the original grapheme boundaries so "ｶﾞ" highlights
// both source characters for a search for "ガ", without rewriting the source.
function reviewMatches(value, field) {
    var needle = reviewFold(String(state.review.query || "")), scope = state.review.searchScope || "both";
    if (!needle || (scope !== "both" && scope !== field) || (scope === "both" && field === "reason")) return [];
    var folded = reviewFold(value);
    if (!folded.includes(needle)) return [];
    var starts = [], ends = [];
    if (folded.length !== value.length) {
        var pieces = value.match(/.[\p{M}\uFF9E\uFF9F]*/gsu) || [];
        var original = 0;
        folded = "";
        pieces.forEach(function (piece) {
            var part = reviewFold(piece);
            for (var i = 0; i < part.length; i++) { starts.push(original); ends.push(original + piece.length); }
            folded += part;
            original += piece.length;
        });
    }
    var matches = [], pos = 0, index;
    while ((index = folded.indexOf(needle, pos)) !== -1) {
        pos = index + needle.length;
        var left = starts.length ? starts[index] : index;
        var right = ends.length ? ends[pos - 1] : pos;
        if (!matches.length || left >= matches[matches.length - 1][1]) matches.push([left, right]);
    }
    return matches;
}

function reviewHighlighted(text, field) {
    var value = String(text == null ? "" : text), position = 0, result = "";
    reviewMatches(value, field).forEach(function (range) {
        result += escapeHtml(value.slice(position, range[0])) + "<mark>" + escapeHtml(value.slice(range[0], range[1])) + "</mark>";
        position = range[1];
    });
    return result + escapeHtml(value.slice(position));
}

function reviewQueueSnippet(value, field) {
    var text = String(value || ""), hit = reviewMatches(text, field)[0];
    var start = hit ? Math.max(0, hit[0] - 16) : 0;
    var end = Math.max(start + 70, hit ? hit[1] + 16 : 0);
    return (start ? "…" : "") + reviewHighlighted(text.slice(start, end), field) + (text.length > end ? "…" : "");
}

function showTargetMatches() {
    var value = el("editor-target").value;
    var matches = el("editor-target-matches");
    matches.hidden = !reviewMatches(value, "target").length;
    matches.innerHTML = matches.hidden ? "" : reviewQueueSnippet(value, "target");
}

function renderReviewFilters(counts) {
    var extra = "";
    all("#review-filters [data-filter]").forEach(function (button) {
        var active = !state.review.selectionOnly && button.dataset.filter === state.review.filter;
        button.classList.toggle("active", active);
        button.setAttribute("aria-pressed", String(active));
        if (!button.closest("#review-more")) return;
        if (!button.dataset.label) button.dataset.label = button.textContent;
        if (counts) {
            var count = Number(counts[button.dataset.filter] || 0);
            button.innerHTML = escapeHtml(button.dataset.label) + " <b>" + count.toLocaleString("zh-CN") + "</b>";
        }
        if (active) extra = button.dataset.label;
    });
    el("review-more-label").textContent = extra || "更多筛选";
    el("review-more-label").classList.toggle("active", Boolean(extra));
    el("btn-review-search-clear").hidden = !state.review.query;
    el("review-search").placeholder = state.review.searchScope === "reason" ? "如 日文残留、变量、拒译" : "搜索原文或译文（Ctrl + F）";
}

async function setReviewFilter(filter) {
    el("review-more").open = false;
    return openReviewSearch({ filter: filter || "all" });
}

async function openReviewSearch(options) {
    options = options || {};
    clearTimeout(state.review.searchTimer);
    state.review.searchTimer = null;
    var path = activeFilePath();
    var query = String(options.query == null ? el("review-search").value : options.query).trim();
    var scope = options.scope || el("review-search-scope").value || "both";
    if (!await flushReviewDraft() || path !== activeFilePath()) return;
    state.review.selectionOnly = false;
    state.review.query = query;
    state.review.selectionUnverified = Boolean(state.review.selectedRows.size);
    state.review.searchScope = scope;
    if (options.filter) state.review.filter = options.filter;
    state.review.selectedRow = null;
    state.review.offset = 0;
    if (el("review-search").value.trim() !== query || options.query != null) el("review-search").value = query;
    el("review-search-scope").value = scope;
    renderReviewFilters();
    if (state.page !== "review") { navigate("review"); return; }
    try { await loadReviewList(0); }
    catch (error) { toast(error.message, "error"); }
}

function scheduleReviewSearch(event) {
    clearTimeout(state.review.searchTimer);
    if (event.isComposing) return;
    state.review.searchTimer = setTimeout(function () {
        state.review.searchTimer = null;
        if (state.page === "review") openReviewSearch();
    }, 220);
    renderRetryControls();
}

async function moveReviewEntry(direction) {
    if (reviewActionIsBusy() || !await flushReviewDraft()) return;
    var index = state.review.items.findIndex(function (item) { return item.row === state.review.selectedRow; });
    var next = index + direction;
    if (next >= 0 && next < state.review.items.length) { await selectReviewRow(state.review.items[next].row); return; }
    var offset = state.review.offset + (direction > 0 ? state.review.limit : -state.review.limit);
    if (offset < 0 || offset >= state.review.total) return;
    state.review.selectedRow = null;
    await loadReviewList(offset);
    if (direction < 0 && state.review.items.length) await selectReviewRow(state.review.items[state.review.items.length - 1].row);
}

function recoveredDrafts() {
    return Array.from(reviewDrafts.values()).filter(function (draft) {
        return draft.path === activeFilePath() && draft.recovered;
    });
}

function currentReviewConflict() {
    var draft = reviewDrafts.get(reviewDraftKey(activeFilePath(), state.review.editorRow));
    return draft?.conflict ? draft : null;
}

function renderDraftRecovery() {
    var drafts = recoveredDrafts(), current = currentReviewConflict();
    var busy = reviewActionIsBusy() || aiReviewIsActive();
    el("review-recovery").hidden = !drafts.length;
    el("review-recovery-message").textContent = drafts.length + " 份本机草稿待处理，尚未写回项目";
    el("btn-find-draft").hidden = Boolean(drafts.length === 1 && !drafts[0].deferred && drafts[0].row === state.review.editorRow);
    el("draft-conflict").hidden = !current || current.deferred;
    el("draft-conflict-text").textContent = current?.text || "";
    el("draft-conflict-live").textContent = current?.needsReload ? "正在读取项目译文…" : state.review.editorSavedText || "（空）";
    el("draft-conflict-title").textContent = current && current.original !== state.review.editorSource
        ? "原文已变化，请先核对条目" : "译文已变化，你的草稿仍保留在本机";
    el("btn-use-draft").disabled = !current || current.needsReload || current.original !== state.review.editorSource
        || !current.text.trim() || busy;
    el("btn-dismiss-draft").disabled = busy || Boolean(current?.needsReload);
    el("editor-target").readOnly = Boolean(current || busy);
    ["btn-review-accept", "btn-review-draft", "btn-review-preserve"].forEach(function (id) {
        el(id).disabled = Boolean(current || busy);
    });
}

async function resolveDraftConflict(useDraft) {
    if (reviewActionIsBusy() || aiReviewIsActive()) return;
    var key = reviewDraftKey(activeFilePath(), state.review.editorRow);
    var draft = reviewDrafts.get(key);
    if (!draft?.conflict) return;
    if (useDraft) {
        if (draft.needsReload || draft.original !== state.review.editorSource || !draft.text.trim()) return;
        el("editor-target").value = draft.text;
        await saveReview("draft", true);
    } else {
        reviewDrafts.delete(key);
        reviewDraftTouched.add(key);
        persistReviewDrafts();
        renderRetryControls();
        reviewSaveNote("已保留当前译文");
    }
}

function useReferenceDraft(id) {
    if (reviewActionIsBusy() || aiReviewIsActive() || currentReviewConflict()) return;
    var text = el(id).textContent;
    if (!text || !editorMatchesSavedText()) return;
    el("editor-target").value = text;
    el("editor-target").focus();
    scheduleReviewDraft();
}

function initReviewWorkspace() {
    initReviewDelivery();
    el("btn-use-proposal").addEventListener("click", function () { useReferenceDraft("editor-sample-proposal"); });
    el("btn-use-reference").addEventListener("click", function () { useReferenceDraft("editor-reference-translation"); });
    el("btn-select-visible").addEventListener("click", keepVisibleSelection);
    el("review-selected-count").addEventListener("click", toggleSelectionView);
    el("btn-review-selected").addEventListener("click", toggleSelectionView);
    el("btn-batch-undo").addEventListener("click", undoBatchAccept);
    el("btn-postpone-draft").addEventListener("click", function () {
        var draft = currentReviewConflict();
        if (!draft) return;
        draft.deferred = true;
        renderDraftRecovery();
        reviewSaveNote("草稿已暂存，可从上方定位或切换其他条目");
        if (!el("btn-review-entry-next").disabled) moveReviewEntry(1);
        else if (!el("btn-review-entry-prev").disabled) moveReviewEntry(-1);
    });
    el("btn-use-draft").addEventListener("click", function () { resolveDraftConflict(true); });
    el("btn-dismiss-draft").addEventListener("click", function () { resolveDraftConflict(false); });
    el("btn-find-draft").addEventListener("click", async function () {
        var draft = recoveredDrafts().find(function (item) { return item.row !== state.review.editorRow || item.deferred; });
        if (!draft) return;
        draft.deferred = false;
        await openReviewSearch({query: "", scope: "both", filter: "all"});
        if (draft.path === activeFilePath()) await jumpToReviewRow(draft.row);
    });
    try {
        mergeReviewDrafts(JSON.parse(sessionStorage.getItem("lgt.reviewDrafts") || "[]"));
    } catch (error) { /* Ignore an invalid local draft cache. */ }
    try { mergeReviewDrafts(JSON.parse(localStorage.getItem("lgt.reviewDrafts") || "[]")); } catch (error) { /* Retain other copies. */ }
    // Mirror restored local drafts into this window before it can navigate.
    // Native writes remain gated until its recovery snapshot has been read.
    if (reviewDrafts.size) persistReviewDrafts();
    else syncPendingReviewDraft();
    restoreReviewDraftStore();
    window.addEventListener("pywebviewready", function () {
        reviewDraftBridgeState = null;
        syncPendingReviewDraft();
        restoreReviewDraftStore();
    });
    el("review-search-form").addEventListener("submit", function (event) { event.preventDefault(); openReviewSearch(); });
    el("review-search-scope").addEventListener("change", function () { openReviewSearch(); });
    el("btn-review-search-clear").addEventListener("click", function () { openReviewSearch({ query: "" }); });
    el("review-search").addEventListener("input", scheduleReviewSearch);
    el("review-search").addEventListener("compositionend", scheduleReviewSearch);
    el("review-search").addEventListener("compositionstart", function () { clearTimeout(state.review.searchTimer); });
    document.addEventListener("click", function (event) {
        if (el("review-more").open && !event.target.closest("#review-more")) el("review-more").open = false;
    });
    el("editor-target").addEventListener("input", scheduleReviewDraft);
    el("btn-ai-sensitive-test").addEventListener("click", testAIReviewSensitiveModel);
    el("btn-stop-ai-test").addEventListener("click", function () { stopModelOperation(); });
    el("editor-target").addEventListener("blur", function (event) {
        if (reviewActionIsBusy() || ["btn-review-accept", "btn-review-draft", "btn-review-preserve"].includes(event.relatedTarget?.id)) return;
        flushReviewDraft();
    });
    el("btn-review-entry-prev").addEventListener("click", function () { moveReviewEntry(-1); });
    el("btn-review-entry-next").addEventListener("click", function () { moveReviewEntry(1); });
    el("editor-neighbors").addEventListener("click", async function (event) {
        var button = event.target.closest("[data-review-neighbor]");
        if (!button || !await flushReviewDraft()) return;
        await openReviewSearch({ query: "", filter: "all" });
        await jumpToReviewRow(Number(button.dataset.reviewNeighbor));
    });
    document.addEventListener("keydown", function (event) {
        if (state.page !== "review" || reviewActionIsBusy() || event.isComposing || el("review-workspace").hidden) return;
        if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "f") {
            event.preventDefault(); el("review-search").focus(); el("review-search").select(); return;
        }
        if (event.key === "Escape") {
            if (el("review-more").open) { el("review-more").open = false; el("review-more-label").focus(); }
            else if (event.target === el("review-search")) { event.preventDefault(); openReviewSearch({ query: "" }); }
        }
        if ((event.ctrlKey || event.metaKey) && event.key === "Enter" && event.target.closest("#review-editor")) {
            event.preventDefault(); saveReview("accept");
        }
        else if (event.altKey && ["ArrowLeft", "ArrowRight"].includes(event.key)) {
            event.preventDefault(); moveReviewEntry(event.key === "ArrowLeft" ? -1 : 1);
        }
    });
    window.addEventListener("pagehide", function () {
        captureReviewDraft();
        persistReviewDrafts();
    });
    window.openReviewSearch = openReviewSearch;
}

function reviewActionIsBusy() {
    return Boolean(state.review.actionBusy);
}

function setReviewActionBusy(kind, buttonId) {
    var workspace = el("review-workspace");
    var overlay = el("review-busy-overlay");
    var previousButton = state.review.actionBusyButton ? el(state.review.actionBusyButton) : null;
    if (previousButton) previousButton.classList.remove("is-loading");
    state.review.actionBusy = kind || "";
    state.review.actionBusyButton = kind && buttonId ? buttonId : "";
    var labels = {
        retry: "正在准备重译…",
        ai_start: "正在准备 AI 复核…",
        ai_stop: "正在停止 AI 复核…",
        ai_resume: "正在恢复 AI 复核…",
        ai_rollback: "正在撤销 AI 复核结果…",
        ai_test: "正在测试成人内容兼容性…",
        save: "正在保存当前译文…",
        batch_save: "正在确认所选译文…",
        batch_undo: "正在撤销批量确认…",
        estimate: "正在统计检查用量…",
        export: "正在导出当前结果…",
    };
    workspace.setAttribute("aria-busy", kind ? "true" : "false");
    overlay.hidden = !kind || kind === "ai_test";
    if (kind) el("review-busy-label").textContent = labels[kind] || "正在处理复核操作…";
    el("editor-target").readOnly = Boolean(kind || aiReviewIsActive());
    all("button, input, select", workspace).forEach(function (node) {
        if (node.closest("#review-busy-overlay, #review-permission") || node.id === "btn-stop-ai-test") return;
        if (kind) {
            if (!node.hasAttribute("data-review-busy-disabled")) node.dataset.reviewBusyDisabled = node.disabled ? "1" : "0";
            node.disabled = true;
        } else if (node.hasAttribute("data-review-busy-disabled")) {
            node.disabled = node.dataset.reviewBusyDisabled === "1";
            delete node.dataset.reviewBusyDisabled;
        }
    });
    var currentButton = state.review.actionBusyButton ? el(state.review.actionBusyButton) : null;
    if (currentButton) currentButton.classList.add("is-loading");
    if (!kind) {
        renderAIReviewProgress(state.review.aiProgress);
        updateReviewNavigation();
        if (typeof updateActionStates === "function") updateActionStates();
    }
}

async function refreshReviewCount() {
    var path = activeFilePath(), request = state.review.listRequestId;
    if (!path) return;
    try {
        var stats = await API.get("/review/stats?file_path=" + encodeURIComponent(path));
        if (path === activeFilePath() && request === state.review.listRequestId) renderReviewStats(stats);
    } catch (error) {
        // The next list response also contains the latest counts.
    }
}

async function loadReview() {
    if (!await flushReviewDraft()) return;
    var path = activeFilePath(), requestId = ++state.review.loadRequestId;
    if (!path) {
        el("review-empty").hidden = false;
        el("review-loading").hidden = true;
        el("review-workspace").hidden = true;
        return;
    }
    if (state.review.selectionFilePath !== path) resetReviewSelection(path);
    renderDraftRecovery();
    el("review-empty").hidden = true;
    el("review-loading").hidden = !el("review-workspace").hidden;
    try {
        populateAIReviewModels();
        renderReviewFilters();
        await Promise.all([loadReviewList(state.review.offset), loadCurrentAIReview(), refreshExportState()]);
        if (requestId !== state.review.loadRequestId || path !== activeFilePath()) return;
        el("review-workspace").hidden = false;
        renderAIReviewProgress(state.review.aiProgress);
    } catch (error) {
        if (requestId !== state.review.loadRequestId || path !== activeFilePath()) return;
        el("review-empty").hidden = !el("review-workspace").hidden;
        toast(error.message, "error");
    } finally {
        if (requestId === state.review.loadRequestId) el("review-loading").hidden = true;
    }
}

function renderReviewStats(stats) {
    state.review.stats = stats;
    el("review-count-all").textContent = Number(stats.total || 0).toLocaleString("zh-CN");
    el("review-count-required").textContent = Number(stats.required_review || 0).toLocaleString("zh-CN");
    el("review-count-advisory").textContent = Number(stats.advisory_review || 0).toLocaleString("zh-CN");
    el("review-count-edits").textContent = Number(stats.my_edits || 0).toLocaleString("zh-CN");
    el("review-count-translated").textContent = Number(stats.done ?? stats.confirmed_translation ?? 0).toLocaleString("zh-CN");
    el("nav-review-count").hidden = !stats.required_review;
    el("nav-review-count").textContent = stats.required_review || 0;
    if (!el("result-summary").hidden && typeof renderResultMetrics === "function") {
        renderResultMetrics({ translated: stats.confirmed_translation, preserved: stats.system_preserved,
            translated_needs_review: stats.advisory_review, review_required: stats.required_review });
    }
}

function reviewModelLabel(model) {
    if (model.startsWith("ollama:")) {
        var entry = (state.models || []).find(function (item) { return (item.id || item.name) === model; });
        var cloud = typeof isCloudOllama === "function" && entry ? isCloudOllama(entry) : /[:-]cloud$/i.test(model);
        var kind = cloud ? "Ollama 云端" : "Ollama";
        return kind + " · " + modelLabel(model);
    }
    return (typeof activeApiProviderName === "function" ? activeApiProviderName() : "API") + " · " + modelLabel(model);
}

function populateAIReviewModels() {
    var savedAutoRetry = localStorage.getItem("lgt.aiAutoRetry");
    if (savedAutoRetry !== null) el("ai-auto-retry").checked = savedAutoRetry !== "0";
    var models = (state.models || []).filter(function (item) { return item.enabled !== false; })
        .map(function (item) { return item.id || item.name || ""; }).filter(Boolean);
    var retry = el("retry-model");
    var preferred = state.review.retryModel || (state.projectConnectionChanged || state.reviewOnly
        ? "deterministic:repair" : state.projectModel || selectedModel());
    var options = models.map(function (model) {
        return '<option value="' + escapeHtml(model) + '">' + escapeHtml(reviewModelLabel(model)) + "</option>";
    }).join("");
    retry.innerHTML = '<option value="deterministic:repair">仅本机修复</option>' + options;
    retry.value = models.includes(preferred) ? preferred : "deterministic:repair";
    [
        ["ai-review-model", "优先项目模型"],
        ["ai-verifier-model", "沿用复核模型"],
        ["ai-sensitive-model", "优先已测试的复核模型"],
    ].forEach(function (config) {
        var select = el(config[0]);
        var saved = state.review.modelChoices?.[config[0]] || "auto";
        select.innerHTML = '<option value="auto">' + config[1] + "</option>" + options;
        select.value = models.includes(saved) ? saved : "auto";
    });
    updateReviewDeliveryHint();
    renderRetryControls();
}

function canRefreshReviewList() {
    return state.page === "review" && !reviewActionIsBusy() && !state.review.searchTimer
        && !state.review.refreshAfterDraft && document.activeElement !== el("editor-target")
        && (state.review.editorRow == null || editorMatchesSavedText());
}

async function loadReviewList(offset, background) {
    var path = activeFilePath();
    if (!path) return;
    if (!await flushReviewDraft()) return;
    state.review.offset = Math.max(0, Number(offset || 0));
    var requestedOffset = state.review.offset;
    var requestedFilter = state.review.filter;
    var requestedQuery = state.review.query || "", requestedScope = state.review.searchScope || "both";
    var requestId = ++state.review.listRequestId;
    if (state.review.listController) state.review.listController.abort();
    var controller = new AbortController();
    state.review.listController = controller;
    el("review-queue").setAttribute("aria-busy", "true");
    renderRetryControls();
    el("btn-review-prev").disabled = true;
    el("btn-review-next").disabled = true;
    var payload;
    try {
        var url = "/review/list?file_path=" + encodeURIComponent(path)
            + "&offset=" + requestedOffset
            + "&limit=" + state.review.limit
            + "&filter=" + encodeURIComponent(requestedFilter) + reviewSearchParams();
        var selected = Array.from(state.review.selectedRows);
        if (state.review.selectionOnly && !selected.length) state.review.selectionOnly = false;
        if (state.review.selectionOnly) url += "&selected_only=true";
        payload = selected.length ? await API.post(url, selected, { signal: controller.signal })
            : await API.get(url, { signal: controller.signal });
    } catch (error) {
        if (error && error.name === "AbortError") return;
        throw error;
    } finally {
        if (requestId === state.review.listRequestId) {
            el("review-queue").setAttribute("aria-busy", "false");
            state.review.listController = null;
            renderRetryControls();
        }
    }
    if (requestId !== state.review.listRequestId || path !== activeFilePath() || requestedFilter !== state.review.filter
        || requestedQuery !== (state.review.query || "") || requestedScope !== (state.review.searchScope || "both")) return;
    if (payload.stats) renderReviewStats(payload.stats);
    // Typing or navigating may have started while this automatic request was in flight.
    if (background && !canRefreshReviewList()) return;
    state.review.refreshAfterDraft = false;
    state.review.selectionUnverified = false;
    state.review.undoBatch = payload.undo_batch || "";
    state.review.outsideSelection = new Set(payload.outside_selection || []);
    if (payload.valid_selection) {
        var valid = new Set(payload.valid_selection);
        selected.forEach(function (row) {
            if (valid.has(row)) return;
            state.review.selectedRows.delete(row);
            state.review.selectedItems.delete(row);
        });
    }
    if (state.review.selectionOnly && !state.review.selectedRows.size) {
        state.review.selectionOnly = false;
        return loadReviewList(0);
    }
    renderReviewFilters(payload.filter_counts);
    state.review.retryTotal = Number(payload.retry_total || 0);
    state.review.items = payload.items || [];
    state.review.items.forEach(function (item) {
        if (!state.review.selectedRows.has(item.row)) return;
        if (reviewItemIsSelectable(item)) state.review.selectedItems.set(item.row, item);
        else { state.review.selectedRows.delete(item.row); state.review.selectedItems.delete(item.row); }
    });
    state.review.total = payload.matched_total || 0;
    state.review.offset = payload.offset || 0;
    if (!state.review.items.length && state.review.total && state.review.offset >= state.review.total) {
        return loadReviewList(Math.floor((state.review.total - 1) / state.review.limit) * state.review.limit);
    }
    if (!state.review.total) state.review.offset = 0;
    renderReviewQueue();
    if (state.review.items.length) {
        var selected = state.review.items.find(function (item) { return item.row === state.review.selectedRow; }) || state.review.items[0];
        await selectReviewRow(selected.row);
    } else {
        state.review.selectedRow = null;
        state.review.editorRow = null;
        state.review.editorFilePath = "";
        state.review.editorSavedText = "";
        el("editor-target").value = "";
        el("review-editor-empty").hidden = false;
        el("review-editor").hidden = true;
        el("review-meta").hidden = true;
        el("review-editor-empty").textContent = state.review.filter === "required" && !state.review.query
            ? "没有待处理的失败项" : "调整搜索词或切换筛选条件";
        renderRetryControls();
        renderDraftRecovery();
    }
}

function reviewColumn(item) {
    return item && item.columns && item.columns[0] ? item.columns[0] : {};
}

function reviewItemIsSelectable(item) {
    return !reviewColumn(item).derived_review && ["review_required", "translated_needs_review"].includes(reviewColumn(item).status);
}

function resetReviewSelection(filePath) {
    state.review.selectedRows.clear();
    state.review.selectedItems.clear();
    state.review.selectionUnverified = false;
    state.review.selectionOnly = false;
    state.review.outsideSelection = new Set();
    state.review.undoBatch = "";
    state.review.modelChoices = {};
    state.review.selectionFilePath = filePath || "";
    el("review-delivery").hidden = true;
    renderReviewSelectionControls();
}

function setReviewRowSelected(row, selected, item) {
    if (selected && (!item || !reviewItemIsSelectable(item))) return;
    if (selected) {
        state.review.selectedRows.add(row);
        if (item) state.review.selectedItems.set(row, item);
    } else {
        state.review.selectedRows.delete(row);
        state.review.selectedItems.delete(row);
    }
    renderReviewSelectionControls();
}

function toggleCurrentReviewPage(selected) {
    if (reviewActionIsBusy() || aiReviewIsActive()) return;
    state.review.items.filter(reviewItemIsSelectable).forEach(function (item) {
        if (selected) { state.review.selectedRows.add(item.row); state.review.selectedItems.set(item.row, item); }
        else { state.review.selectedRows.delete(item.row); state.review.selectedItems.delete(item.row); }
    });
    all("[data-review-check]:not(:disabled)").forEach(function (node) { node.checked = selected; });
    renderReviewSelectionControls();
}

function clearReviewSelection() {
    state.review.selectedRows.clear();
    state.review.selectedItems.clear();
    state.review.outsideSelection = new Set();
    state.review.selectionUnverified = false;
    var showing = state.review.selectionOnly;
    state.review.selectionOnly = false;
    if (showing && !reviewActionIsBusy()) loadReviewList(0).catch(function (error) { toast(error.message, "error"); });
    all("[data-review-check]").forEach(function (node) { node.checked = false; });
    renderReviewSelectionControls();
}

function hiddenReviewSelection() {
    if (state.review.selectionOnly) return 0;
    var count = 0;
    state.review.outsideSelection?.forEach(function (row) { if (state.review.selectedRows.has(row)) count++; });
    return count;
}

function selectionIsBlocked() {
    return Boolean(state.review.selectionUnverified || hiddenReviewSelection() || state.review.listController || state.review.searchTimer);
}

function keepVisibleSelection() {
    if (reviewActionIsBusy() || aiReviewIsActive()) return;
    state.review.outsideSelection?.forEach(function (row) {
        state.review.selectedRows.delete(row);
        state.review.selectedItems.delete(row);
    });
    state.review.outsideSelection = new Set();
    renderReviewSelectionControls();
}

async function toggleSelectionView() {
    if (reviewActionIsBusy() || state.review.listController || !await flushReviewDraft()) return;
    state.review.selectionOnly = !state.review.selectionOnly && state.review.selectedRows.size > 0;
    try { await loadReviewList(0); }
    catch (error) { toast(error.message, "error"); }
}

function renderReviewSelectionControls() {
    var rows = state.review.items.filter(reviewItemIsSelectable).map(function (item) { return item.row; });
    var selectedOnPage = rows.filter(function (row) { return state.review.selectedRows.has(row); }).length;
    var selectPage = el("review-select-page");
    if (!selectPage) return;
    var locked = reviewActionIsBusy() || aiReviewIsActive();
    selectPage.disabled = !rows.length || locked;
    selectPage.checked = Boolean(rows.length) && selectedOnPage === rows.length;
    selectPage.indeterminate = selectedOnPage > 0 && selectedOnPage < rows.length;
    var outside = hiddenReviewSelection();
    el("selection-warning").hidden = !outside;
    el("selection-warning-note").textContent = outside + " 项在当前结果外，请先选择操作范围";
    el("review-selected-count").textContent = state.review.selectionOnly ? "返回筛选结果" : "已选 " + state.review.selectedRows.size.toLocaleString("zh-CN") + " 项";
    el("review-selected-count").setAttribute("aria-pressed", String(Boolean(state.review.selectionOnly)));
    el("review-selected-count").disabled = locked;
    el("btn-review-clear-selection").disabled = state.review.selectedRows.size === 0 || locked;
    el("btn-accept-selected").disabled = state.review.selectedRows.size === 0 || locked || selectionIsBlocked();
    el("btn-ai-review-selected").disabled = state.review.selectedRows.size === 0 || locked || translationInProgress() || selectionIsBlocked();
    el("btn-batch-undo").hidden = !state.review.undoBatch;
    el("btn-batch-undo").disabled = locked || translationInProgress();
    el("btn-review-clear-selection").hidden = el("btn-accept-selected").hidden = !state.review.selectedRows.size;
    el("review-selected-count").hidden = !state.review.selectedRows.size;
    renderRetryControls();
}

function renderReviewQueue(keepPosition) {
    var queue = el("review-queue"), scroll = keepPosition ? queue.scrollTop : 0;
    el("review-queue-count").textContent = state.review.total.toLocaleString("zh-CN") + " 项";
    el("review-search-count").textContent = (state.review.selectionOnly ? "仅看所选 " : state.review.query ? "全文搜索命中 " : "当前筛选 ")
        + state.review.total.toLocaleString("zh-CN") + " 条";
    if (!state.review.items.length) {
        queue.innerHTML = '<div class="empty-state compact">当前筛选下没有条目</div>';
    } else {
        queue.innerHTML = state.review.items.map(function (item) {
            var column = reviewColumn(item);
            var risk = column.is_refusal || column.status === "review_required" ? "danger" : column.status === "translated_needs_review" ? "warning" : "";
            var checked = state.review.selectedRows.has(item.row) ? " checked" : "";
            var selectable = reviewItemIsSelectable(item) && !reviewActionIsBusy() && !aiReviewIsActive();
            var aiStatus = (column.ai_review || {}).status || "";
            var aiLabel = { suggested: "抽检有建议", reclassified: "系统已校正", fixed: "AI 已修复", confirmed: "AI 检查通过", unresolved: "AI 未解决", conflict: "AI 冲突" }[aiStatus] || "";
            if (column.ai_review?.quick_retry && aiStatus === "fixed") aiLabel = "重试成功";
            var reason = column.violations?.[0]?.label || column.reason_labels?.[0];
            return '<div class="queue-item' + (item.row === state.review.selectedRow ? " selected" : "") + '" data-review-row="' + item.row + '">'
                + '<input type="checkbox" data-review-check="' + item.row + '"' + checked + (selectable ? "" : " disabled") + ' aria-label="选择第 ' + (item.row + 1) + ' 行">'
                + '<button type="button" class="queue-copy"><span class="queue-meta"><span><i class="risk-dot ' + risk + '"></i>第 ' + (item.row + 1) + ' 行' + (aiLabel ? '<i class="queue-ai-badge">' + aiLabel + "</i>" : "") + '</span><span>' + (reason && risk ? reviewHighlighted(reason, "reason") : escapeHtml(reviewColumnLabel(column))) + "</span></span>"
                + '<span class="snippet" lang="ja">' + reviewQueueSnippet(column.original, "source") + "</span>"
                + '<span class="snippet target">' + (reviewQueueSnippet(column.translated, "target") || (column.status === "pending" ? "翻译中 / 尚未处理" : "尚无译文")) + "</span></button></div>";
        }).join("");
    }
    queue.scrollTop = scroll;
    updateReviewNavigation();
    renderReviewSelectionControls();
}

function updateReviewNavigation() {
    var page = Math.floor(state.review.offset / state.review.limit) + 1;
    var pages = Math.max(1, Math.ceil(state.review.total / state.review.limit));
    el("review-page-label").textContent = page + " / " + pages;
    el("btn-review-prev").disabled = state.review.offset <= 0;
    el("btn-review-next").disabled = state.review.offset + state.review.limit >= state.review.total;
    var index = state.review.items.findIndex(function (item) { return item.row === state.review.selectedRow; });
    var position = state.review.offset + index;
    el("btn-review-entry-prev").disabled = index < 0 || position <= 0;
    el("btn-review-entry-next").disabled = index < 0 || position + 1 >= state.review.total;
}

async function selectReviewRow(row) {
    var item = state.review.items.find(function (entry) { return entry.row === Number(row); });
    if (!item) return;
    var selectionRequest = (state.review.selectionRequest || 0) + 1;
    state.review.selectionRequest = selectionRequest;
    if (!await flushReviewDraft() || selectionRequest !== state.review.selectionRequest) return;
    if (state.review.refreshAfterDraft && state.review.selectedRow !== item.row) {
        state.review.selectedRow = item.row;
        return loadReviewList(state.review.offset);
    }
    state.review.selectedRow = item.row;
    all(".queue-item").forEach(function (node) {
        var active = Number(node.dataset.reviewRow) === item.row;
        node.classList.toggle("selected", active);
        node.querySelector(".queue-copy").setAttribute("aria-current", String(active));
        if (!active) return;
        var queue = el("review-queue"), list = queue.getBoundingClientRect(), bounds = node.getBoundingClientRect();
        if (bounds.top < list.top) queue.scrollTop -= list.top - bounds.top;
        if (bounds.bottom > list.bottom) queue.scrollTop += bounds.bottom - list.bottom;
    });
    renderReviewEditor(item);
}

function reviewColumnLabel(column) {
    if (column.manual_confirmed) return "人工已确认";
    if (column.pending_retranslation) return "待重译，显示旧译";
    if (column.manual_action === "draft") return "人工草稿";
    if (column.derived_review) return "关联行待处理";
    return statusLabel(column.status);
}

function reviewIssuesHtml(issues) {
    return issues.map(function (issue) {
        var label = issue.label || issue.message || issue.type;
        var detail = issue.message && label !== issue.message ? issue.message : "";
        var caption = reviewHighlighted(label, "reason");
        if (!detail) return '<span class="issue-chip">' + caption + '</span>';
        var open = reviewMatches(detail, "reason").length ? " open" : "";
        return '<details class="issue-chip"' + open + '><summary>' + caption + '</summary>'
            + reviewHighlighted(detail, "reason") + '</details>';
    }).join("");
}

function renderReviewEditor(item) {
    var column = reviewColumn(item);
    el("review-editor-empty").hidden = true;
    el("review-editor").hidden = false;
    el("editor-row").textContent = "第 " + (item.row + 1) + " 行";
    el("editor-status").textContent = reviewColumnLabel(column);
    el("review-meta").hidden = false;
    el("editor-source").innerHTML = reviewHighlighted(column.original || "", "source");
    state.review.editorFilePath = activeFilePath();
    state.review.editorRow = item.row;
    state.review.editorSavedText = column.translated || "";
    state.review.editorSource = column.original || "";
    var draft = reviewDrafts.get(reviewDraftKey(activeFilePath(), item.row));
    if (draft && (draft.conflict || draft.original !== state.review.editorSource
        || typeof draft.base_text === "string" && draft.base_text !== state.review.editorSavedText)) {
        draft.recovered = true;
        draft.needsReload = false;
        draft.deferred = false;
        draft.conflict = true;
        draft = null;
    }
    el("editor-target").value = draft ? draft.text : column.translated || "";
    el("editor-reference").hidden = !column.previous_source;
    el("editor-reference-source").textContent = column.previous_source || "";
    el("editor-reference-translation").textContent = column.previous_translation || "";
    el("btn-use-reference").hidden = !column.previous_translation;
    var sample = column.ai_review || {};
    el("editor-sample").hidden = !sample.sampled || Boolean(column.manual_action);
    el("editor-sample-note").textContent = "抽检 · " + (sample.sample_reasons || []).join("、")
        + (sample.suggestion ? "，建议核对以下译文" : sample.status === "confirmed" ? "，检查通过" : "，请人工核对");
    el("editor-sample-proposal").textContent = sample.suggestion || "";
    el("btn-use-proposal").hidden = !sample.suggestion;
    renderDraftRecovery();
    showTargetMatches();
    renderRetryControls();
    var index = state.review.items.findIndex(function (entry) { return entry.row === item.row; });
    var position = state.review.offset + index;
    el("review-entry-position").textContent = (position + 1).toLocaleString("zh-CN") + " / " + state.review.total.toLocaleString("zh-CN")
        + (state.review.query ? " 条搜索结果" : " 条");
    el("btn-review-entry-prev").disabled = position <= 0;
    el("btn-review-entry-next").disabled = position + 1 >= state.review.total;
    var issues = (column.violations || []).slice();
    if (!issues.length && column.review_reasons?.length) {
        issues = column.review_reasons.map(function (reason, index) {
            return { type: reason, label: column.reason_labels?.[index], message: String(reason) };
        });
    }
    if (column.ai_review?.message) issues.unshift({ message: column.ai_review.message });
    var risky = column.status === "review_required" || column.is_refusal;
    if (!issues.length && risky) issues.push({ message: "重译此条或手动修改译文后确认" });
    el("editor-status").className = "status-badge " + (risky ? "danger" : column.status === "translated_needs_review" ? "warning"
        : column.status === "translated" ? "success" : "neutral");
    el("editor-issues").hidden = !issues.length;
    el("editor-issues").classList.toggle("danger", risky);
    el("editor-issues").innerHTML = reviewIssuesHtml(issues);
    el("editor-neighbors").innerHTML = (item.neighbors || []).length
        ? item.neighbors.map(function (neighbor) {
            return '<details class="neighbor"><summary>' + (neighbor.position === "before" ? "前文" : "后文") + " · 第 " + (neighbor.row + 1) + ' 行</summary><p>' + reviewHighlighted(neighbor.original, "source") + "</p>"
                + (neighbor.translated ? "<p>译：" + reviewHighlighted(neighbor.translated, "target") + "</p>" : "")
                + '<button class="btn btn-ghost btn-sm" data-review-neighbor="' + neighbor.row + '">定位此条</button></details>';
        }).join("")
        : '<p class="hint">没有可用的相邻文本</p>';
    var terms = column.glossary_hits || [];
    el("editor-term-block").hidden = !terms.length;
    el("editor-terms").innerHTML = terms.length
        ? terms.map(function (term) { return '<div class="term-chip">' + escapeHtml(term.source) + " → <b>" + escapeHtml(term.target) + "</b></div>"; }).join("")
        : '<p class="hint">没有命中已确认术语</p>';
    var meta = [
        ["模型", modelLabel(column.model_identifier) || "规则处理 / 未记录"],
        ["分类", column.entry_classification || "未记录"],
        ["批次", column.batch_id || "未记录"],
        ["重试", String(column.retry_count || 0)],
        ["更新时间", formatDate(column.updated_at)],
    ];
    if (column.ai_review && column.ai_review.status) {
        meta.push(["AI复核", { reclassified: "系统确定性校正", fixed: "已修复", confirmed: "确认原译文", unresolved: "仍无法确认", conflict: "写入冲突" }[column.ai_review.status] || column.ai_review.status]);
        meta.push(["复核模型", modelLabel(column.ai_review.review_model) || "未记录"]);
        meta.push(["验证模型", modelLabel(column.ai_review.verifier_model) || "未记录"]);
    }
    el("editor-generation").innerHTML = meta.map(function (entry) {
        return "<div><dt>" + escapeHtml(entry[0]) + "</dt><dd>" + escapeHtml(entry[1]) + "</dd></div>";
    }).join("");
    reviewSaveNote(currentReviewConflict() ? "已有新版本，请比较两份译文后再选择"
        : draft && typeof draft.base_text !== "string" ? "旧版草稿尚未写回，可点击保存草稿"
        : draft ? "有尚未写回的本地草稿" + (draft.error ? "：" + draft.error : "")
        : column.manual_confirmed ? "此译文已由人工确认" : "修改后自动保存草稿", Boolean(draft && draft.error));
}

function statusLabel(status) {
    return {
        translated: "已翻译",
        translated_needs_review: "建议复核",
        review_required: "翻译失败",
        preserved: "保留原文",
        pending: "尚未处理",
        failed_refusal: "模型拒答",
        failed_untranslated: "日文残留",
        done: "已确认",
    }[status] || status || "待复核";
}

async function saveReview(action, resolving) {
    if (reviewActionIsBusy() || aiReviewIsActive() || currentReviewConflict() && !resolving) return;
    var row = state.review.selectedRow;
    if (row == null) return;
    var requestedPath = activeFilePath();
    var keepFocus = document.activeElement === el("editor-target");
    var text = el("editor-target").value;
    if (action !== "preserve" && !text.trim()) {
        toast("译文不能为空", "error");
        return;
    }
    var buttonId = { accept: "btn-review-accept", draft: "btn-review-draft", preserve: "btn-review-preserve" }[action];
    var index = state.review.items.findIndex(function (item) { return item.row === row; });
    var nextRow = action === "accept" && state.review.items[index + 1] ? state.review.items[index + 1].row : null;
    setReviewActionBusy("save", buttonId);
    try {
        if (!await flushReviewDraft(reviewDraftKey(requestedPath, row))
            || requestedPath !== activeFilePath() || row !== state.review.selectedRow) return;
        var result = await API.post("/review/save", {
            file_path: requestedPath, row: row, col: 0, text: text, action: action,
            expected_original: state.review.editorSource,
            expected_translation: state.review.editorSavedText,
        });
        if (requestedPath !== activeFilePath()) return;
        state.review.editorSavedText = result.text == null ? text : result.text;
        el("editor-target").value = state.review.editorSavedText;
        reviewDrafts.delete(reviewDraftKey(requestedPath, row));
        reviewDraftTouched.add(reviewDraftKey(requestedPath, row));
        persistReviewDrafts();
        el("editor-save-note").textContent = action === "accept" ? "人工确认已保存" : action === "draft" ? "草稿已保存，尚未人工确认" : "已标记为保留原文";
        if (action !== "accept") toast(el("editor-save-note").textContent, "success");
        state.hasUnexportedResult = true;
        state.exportReady = true;
        setReviewRowSelected(row, false);
        if (nextRow != null) state.review.selectedRow = nextRow;
        else if (action === "accept") state.review.selectedRow = row;
        await refreshReviewAfterEdit();
        if (action === "accept" && nextRow == null && state.review.items.some(function (item) { return item.row === row; })
            && state.review.offset + state.review.items.length < state.review.total) {
            await loadReviewList(state.review.offset + state.review.limit);
        }
        else if (action === "accept" && nextRow == null && state.review.items.length
            && !state.review.items.some(function (item) { return item.row === row; })) {
            await selectReviewRow(state.review.items[Math.min(index, state.review.items.length - 1)].row);
        }
        if (result.violations && result.violations.length) toast("保存后仍检测到 " + result.violations.length + " 个约束问题", "error");
    } catch (error) {
        if (error.httpStatus === 409 && requestedPath === activeFilePath()) {
            await presentReviewConflict({
                path: requestedPath, row: row, text: action === "preserve" ? state.review.editorSource : text,
                original: state.review.editorSource, base_text: state.review.editorSavedText, version: 1,
            });
        } else toast(error.message, "error");
    }
    finally {
        setReviewActionBusy();
        if (keepFocus && !el("review-editor").hidden && state.page === "review") {
            el("editor-target").focus({ preventScroll: true });
            if (state.review.selectedRow !== row) el("editor-target").select();
        }
    }
}

async function acceptSelected() {
    if (reviewActionIsBusy() || aiReviewIsActive() || selectionIsBlocked()) return;
    if (!await flushReviewDraft()) return;
    var edits = [];
    state.review.selectedItems.forEach(function (item, row) {
        if (!state.review.selectedRows.has(row)) return;
        var column = reviewColumn(item);
        if (!(column.translated || "").trim()) return;
        edits.push({ row: row, col: 0, text: column.translated, action: "accept",
            expected_original: column.original, expected_translation: column.translated });
    });
    if (edits.length !== state.review.selectedRows.size) { toast("所选条目中还有空译文，请先重试或补充译文", "error"); return; }
    if (!edits.length) return;
    setReviewActionBusy("batch_save", "btn-accept-selected");
    try {
        var result = await API.post("/review/batch-save", { file_path: activeFilePath(), edits: edits });
        toast("已确认 " + result.saved_count + " 个条目", "success");
        state.hasUnexportedResult = result.saved_count > 0 || state.hasUnexportedResult;
        state.exportReady = true;
        clearReviewSelection();
        await refreshReviewAfterEdit();
    } catch (error) {
        if (error.httpStatus === 409) {
            state.review.selectionUnverified = true;
            await refreshReviewAfterEdit().catch(function () {});
        }
        toast(error.message, "error");
    }
    finally { setReviewActionBusy(); }
}

async function undoBatchAccept() {
    var id = state.review.undoBatch, path = activeFilePath();
    if (!id || !path || reviewActionIsBusy() || aiReviewIsActive() || translationInProgress()) return;
    if (!await flushReviewDraft() || path !== activeFilePath()) return;
    setReviewActionBusy("batch_undo", "btn-batch-undo");
    try {
        var result = await API.post("/review/batch-undo", {file_path: path, batch_id: id});
        toast("已恢复 " + result.saved_count + " 条，跳过 " + result.skipped + " 条", "success");
        state.hasUnexportedResult = Boolean(result.saved_count || state.hasUnexportedResult);
        await refreshReviewAfterEdit();
    } catch (error) { toast(error.message, "error"); }
    finally { setReviewActionBusy(); }
}

async function refreshReviewAfterEdit() {
    await loadReviewList(state.review.offset);
}

async function jumpReview() {
    var row = Number(el("review-jump").value) - 1;
    if (!Number.isInteger(row) || row < 0) {
        toast("请输入有效行号", "error");
        return;
    }
    await jumpToReviewRow(row);
}

async function jumpToReviewRow(row) {
    var review = state.review, path = activeFilePath();
    var request = review.jumpRequest = (review.jumpRequest || 0) + 1;
    if (!await flushReviewDraft()) return;
    if (review !== state.review || request !== review.jumpRequest || path !== activeFilePath()) return;
    review.selectionOnly = false;
    var listRequest = review.listRequestId;
    try {
        var result = await API.get(
            "/review/jump?file_path=" + encodeURIComponent(path)
            + "&row=" + row + "&limit=" + state.review.limit
            + "&filter=" + encodeURIComponent(state.review.filter) + reviewSearchParams()
        );
        if (review !== state.review || request !== review.jumpRequest || path !== activeFilePath()
            || listRequest !== review.listRequestId || review.searchTimer) return;
        if (!result.found) {
            if (result.all_offset == null) { toast("这条记录暂时无法定位", "error"); return; }
            review.filter = "all";
            review.query = "";
            review.searchScope = "both";
            el("review-search").value = "";
            el("review-search-scope").value = "both";
            renderReviewFilters();
            toast("已切换到全部条目，定位第 " + (row + 1) + " 行");
        }
        state.review.selectedRow = row;
        await loadReviewList(result.found ? result.offset : result.all_offset);
    } catch (error) { toast(error.message, "error"); }
}
