"use strict";

var API = {
    async request(method, path, body, requestOptions) {
        var options = { method: method, headers: {} };
        requestOptions = requestOptions || {};
        if (requestOptions.signal) options.signal = requestOptions.signal;
        if (body !== undefined) {
            options.headers["Content-Type"] = "application/json";
            options.body = JSON.stringify(body);
        }
        var response;
        try {
            response = await fetch("/api" + path, options);
        } catch (error) {
            if (error && error.name === "AbortError") throw error;
            var offline = new Error("无法连接到本机翻译服务");
            offline.localServiceUnavailable = true;
            throw offline;
        }
        if (!response.ok) {
            var payload = await response.json().catch(function () { return {}; });
            var detail = payload.detail;
            if (Array.isArray(detail)) detail = detail.map(function (item) { return item.msg; }).join("，");
            var failure = new Error(detail || ("请求失败（HTTP " + response.status + "）"));
            failure.testStatus = payload.test_status;
            failure.httpStatus = response.status;
            throw failure;
        }
        return response.json();
    },
    get: function (path, requestOptions) { return this.request("GET", path, undefined, requestOptions); },
    post: function (path, body, options) { return this.request("POST", path, body, options); },
    put: function (path, body) { return this.request("PUT", path, body); },
    delete: function (path) { return this.request("DELETE", path); },
    upload: async function (file, sourceToken) {
        var data = new FormData();
        data.append("file", file);
        if (sourceToken) data.append("source_token", sourceToken);
        var response = await fetch("/api/import", { method: "POST", body: data });
        if (!response.ok) {
            var payload = await response.json().catch(function () { return {}; });
            throw new Error(payload.detail || "文件导入失败");
        }
        return response.json();
    },
    importLocal: function (sourceToken) {
        return this.post("/import-local", { source_token: sourceToken });
    },
};

var PAGE_META = { translate: "翻译任务", review: "原文与译文", glossary: "术语库", history: "项目历史", settings: "设置" };

var state = {
    page: "translate",
    models: [],
    runtime: null,
    filePath: "",
    sourceFilePath: "",
    originalFilePath: "",
    fileName: "",
    fileSize: 0,
    sessionId: "",
    totalRows: 0,
    preview: null,
    inspectingFile: false,
    reviewOnly: false,
    profile: "quality_first",
    preflight: null,
    taskId: "",
    taskStatus: "idle",
    startPreparing: false,
    pollingTimer: null,
    pollingGeneration: 0,
    pollingFailures: 0,
    workspaceRefreshAt: 0,
    workspaceRefreshKey: "",
    workspaceRefreshBusy: false,
    hasUnexportedResult: false,
    exportReady: false,
    exportBusy: false,
    history: {
        loading: false,
        clearingAll: false,
        deletingPaths: new Set(),
        candidatePaths: new Set(),
    },
    review: initialReviewState(),
    glossary: {
        payload: { terms: {}, candidates: {} },
        filter: "all",
        search: "",
    },
    settings: null,
    settingsDirty: false,
    settingsConnectionDirty: false,
    settingsBusy: "",
    modelCatalog: { api: [], ollama: [] },
    modelAvailability: {},
    modelNsfwAvailability: {},
    modelBenchmark: { status: "idle", result: null, applied: null },
    benchmarkPollingTimer: null,
};

function initialReviewState(previous) {
    return {
        stats: null, filter: "all", query: "", searchScope: "both",
        offset: 0, limit: 30, total: 0, retryTotal: 0, items: [], selectedRow: null,
        selectedRows: new Set(), selectedItems: new Map(), selectionFilePath: "",
        loadRequestId: previous ? previous.loadRequestId + 1 : 0,
        listRequestId: previous ? previous.listRequestId + 1 : 0, listController: null,
        aiTaskId: "", aiTaskStatus: "idle", aiPollingTimer: null,
        aiPollingGeneration: previous ? previous.aiPollingGeneration + 1 : 0,
        aiProgress: null, actionBusy: "", actionBusyButton: "",
    };
}

function updatePageContext() {
    var label = state.page === "translate" ? "日语 → 简体中文"
        : ["review", "glossary"].includes(state.page) ? state.projectName || state.fileName : "";
    el("page-context").textContent = label;
    el("page-context").title = label;
    el("page-context").hidden = !label;
}

function el(id) { return document.getElementById(id); }
function all(selector, root) { return Array.from((root || document).querySelectorAll(selector)); }
function escapeHtml(value) {
    return String(value == null ? "" : value)
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#039;");
}
function truncate(value, length) {
    var text = String(value || "").replace(/\s+/g, " ").trim();
    return text.length > length ? text.slice(0, length) + "…" : text;
}
function formatSize(bytes) {
    if (!bytes) return "0 KB";
    if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + " KB";
    return (bytes / 1024 / 1024).toFixed(1) + " MB";
}
function formatDuration(seconds) {
    if (seconds == null || !isFinite(seconds)) return "—";
    if (seconds > 0 && seconds < 1) return "< 1 秒";
    seconds = Math.max(0, Math.round(seconds));
    var hours = Math.floor(seconds / 3600);
    var minutes = Math.floor((seconds % 3600) / 60);
    var remain = seconds % 60;
    if (hours) return hours + "时 " + minutes + "分";
    if (minutes) return minutes + "分 " + remain + "秒";
    return remain + "秒";
}
function formatDate(value) {
    if (!value) return "时间未知";
    var date = typeof value === "number" ? new Date(value * 1000) : new Date(value);
    return isNaN(date.getTime()) ? String(value) : date.toLocaleString("zh-CN", { hour12: false });
}
function modelLabel(modelId) {
    return String(modelId || "").replace(/^api:/, "").replace(/^ollama:/, "");
}
function activeFilePath() {
    return state.sourceFilePath || state.filePath;
}
function toast(message, type) {
    var region = el("toast-region");
    // Success messages quickly supersede one another during repeated edits.
    if (type === "success") region.querySelectorAll(".toast.success").forEach(function (item) { item.remove(); });
    var node = document.createElement("div");
    node.className = "toast " + (type || "");
    node.textContent = message;
    region.appendChild(node);
    setTimeout(function () { node.remove(); }, type === "success" ? 2400 : 4200);
}

function navigate(page) {
    if (!Object.hasOwn(PAGE_META, page)) page = "translate";
    if (location.hash !== "#" + page) location.hash = page;
    showPage(page);
}

function showPage(page) {
    if (!Object.hasOwn(PAGE_META, page)) page = "translate";
    if (state.page === "glossary" && page !== "glossary" && typeof confirmGlossaryLeave === "function") {
        if (!confirmGlossaryLeave()) { location.hash = "#glossary"; return; }
        closeGlossaryDetail(true);
    }
    state.page = page;
    all(".page").forEach(function (node) { node.classList.toggle("active", node.id === "page-" + page); });
    all(".nav-list a").forEach(function (node) {
        var current = node.dataset.page === page;
        node.classList.toggle("active", current);
        if (current) node.setAttribute("aria-current", "page");
        else node.removeAttribute("aria-current");
    });
    document.querySelector(".main").dataset.page = page;
    el("page-title").textContent = PAGE_META[page];
    el("top-provider").hidden = page === "review";
    updatePageContext();
    if (page === "review") loadReview();
    if (page === "glossary") loadGlossary();
    if (page === "history") loadHistory();
    if (page === "settings" && !state.settings) loadSettings();
}

async function checkServer() {
    try {
        var response = await fetch("/health");
        if (!response.ok) throw new Error();
        el("server-dot").className = "status-dot online";
        el("server-status").textContent = "翻译服务运行中";
    } catch (error) {
        el("server-dot").className = "status-dot offline";
        el("server-status").textContent = "翻译服务不可用";
    }
}
