"use strict";

function modelTestRecord(store, modelId) {
    var value = store[modelId];
    if (typeof value === "string") return { status: value, tested_at: "", stale: false };
    return value || { status: "untested", tested_at: "", stale: false };
}

function loadPersistedModelStatuses() {
    state.modelAvailability = {};
    state.modelNsfwAvailability = {};
    Object.entries((state.settings || {}).model_test_statuses || {}).forEach(function (entry) {
        if (entry[1].basic) state.modelAvailability[entry[0]] = entry[1].basic;
        if (entry[1].adult) state.modelNsfwAvailability[entry[0]] = entry[1].adult;
    });
}

function modelTestTime(record) {
    if (!record.tested_at) return "";
    var value = new Date(record.tested_at);
    return Number.isNaN(value.getTime()) ? record.tested_at : value.toLocaleString("zh-CN", {
        year: "numeric", month: "2-digit", day: "2-digit",
        hour: "2-digit", minute: "2-digit", hour12: false,
    });
}

function modelTestTimeSummary(basic, adult) {
    var parts = [];
    if (basic.tested_at) parts.push("普通 " + modelTestTime(basic));
    if (adult.tested_at) parts.push("成人 " + modelTestTime(adult));
    if (basic.latency_ms) parts.push("延迟 " + basic.latency_ms + " ms");
    if (basic.http_status) parts.push("HTTP " + basic.http_status);
    if (adult.http_status) parts.push("成人 HTTP " + adult.http_status);
    return parts.join(" · ") || "尚无历史测试";
}

// Keep the last completed records separate from transient queue state.
// Cancelling never erases a previous result or turns a waiting row into a failure.
var activeModelOperation = null;

function newModelOperation(place) {
    if (activeModelOperation) return null;
    var operation = { place: place, stopping: false, request: null, started: Date.now() };
    activeModelOperation = operation;
    return operation;
}

function finishModelOperation(operation) {
    if (operation === activeModelOperation) activeModelOperation = null;
}

function stopModelOperationOnExit() {
    var run = activeModelOperation;
    if (!run) return;
    run.stopping = true;
    var pending = run.request;
    if (pending?.id && navigator.sendBeacon) {
        navigator.sendBeacon("/api/settings/operations/" + pending.id + "/cancel");
    }
    pending?.controller?.abort();
}

function modelOperationId() {
    var bytes = new Uint8Array(16);
    if (typeof crypto === "undefined" || !crypto.getRandomValues) return "";
    crypto.getRandomValues(bytes);
    return Array.from(bytes, function (value) { return value.toString(16).padStart(2, "0"); }).join("");
}

async function requestWithStop(operation, path, payload) {
    if (operation.stopping) return null;
    var id = modelOperationId();
    var controller = typeof AbortController === "function" ? new AbortController() : null;
    operation.request = {id: id, controller: controller};
    try {
        var options = controller ? {signal: controller.signal} : undefined;
        if (payload === undefined) {
            if (id) path += (path.includes("?") ? "&" : "?") + "operation_id=" + id;
            return await API.get(path, options);
        }
        if (id) payload.operation_id = id;
        return await API.post(path, payload, options);
    } catch (error) {
        if (operation.stopping && !error.testStatus) return null;
        throw error;
    } finally {
        operation.request = null;
    }
}

async function stopModelOperation() {
    var operation = activeModelOperation;
    if (!operation || operation.stopping) return;
    operation.stopping = true;
    if (operation.place === "tests" || operation.place === "discovery") {
        renderModelActivity(operation);
        if (operation.place === "tests") renderSettingsModelPicker();
    } else if (operation.place === "review") {
        el("btn-stop-ai-test").disabled = true;
        el("ai-sensitive-test-note").textContent = "正在停止测试…";
    } else if (operation.place === "quick") {
        el("btn-stop-quick-connect").disabled = true;
        el("connection-message").textContent = "正在停止连接…";
    } else if (operation.place === "refresh") {
        el("btn-stop-refresh").disabled = true;
        el("translation-refresh-label").textContent = "正在停止刷新…";
    }
    var pending = operation.request;
    if (!pending) return;
    var abort = function () { if (pending.controller) pending.controller.abort(); };
    if (!pending.id) { abort(); return; }
    // Give the backend a chance to finish a result already being saved. An
    // unresponsive cancellation endpoint must not leave the controls locked.
    var guard = setTimeout(abort, 2000);
    try {
        var result = await API.post("/settings/operations/" + pending.id + "/cancel", {});
        if (result.cancelled) abort();
    } catch (error) { abort(); }
    finally { clearTimeout(guard); }
}

function enabledModelsForCurrentProvider() {
    return currentModelCatalog().filter(function (item) { return item.enabled && !item.nonText; });
}

function requestModelTest(modelId, testKind, operation) {
    return requestWithStop(operation, "/settings/connection-test", {
        provider: modelId.split(":", 1)[0], model: modelId, test_kind: testKind, protocol: "auto",
    });
}

function modelTestsAreBlocked() {
    return Boolean(activeModelOperation || state.settingsBusy)
        || (typeof settingsTaskIsActive === "function" && settingsTaskIsActive())
        || (typeof benchmarkIsActive === "function" && benchmarkIsActive());
}

function modelTestStage(item, kind) {
    var run = activeModelOperation;
    if (run?.place !== "tests" || run.kind !== kind || run.finished) return "";
    if (run.current === item.id) return run.stopping ? "stopping" : "testing";
    return !run.stopping && run.waiting.has(item.id) ? "queued" : "";
}

function renderModelActivity(run) {
    var active = !run.finished, test = run.place === "tests";
    var group = el("model-activity");
    group.hidden = false;
    group.className = "model-activity " + (active ? "working" : run.stopping ? "stopped" : run.failed ? "attention" : "done");
    el("model-activity-spinner").hidden = !active;
    var stop = el("btn-stop-model-tests");
    stop.hidden = !active;
    stop.disabled = run.stopping;
    stop.textContent = run.stopping ? "正在停止…" : test ? "停止测试" : "停止获取";
    el("btn-dismiss-model-activity").hidden = active;
    el("btn-model-show-failures").hidden = active || !test || !run.failed;
    var progress = el("model-activity-progress");
    progress.hidden = !test || !active || run.total < 2;
    var label = el("model-activity-label"), detail = el("model-activity-detail");
    if (!test) {
        label.textContent = run.stopping ? (active ? "正在停止获取…" : "已停止获取目录") : run.label;
        detail.textContent = run.detail || "";
        return;
    }
    var title = run.kind === "adult" ? "成人内容测试" : "普通连接测试";
    var current = modelLabel(run.current);
    progress.max = run.total;
    progress.value = run.completed;
    label.textContent = active
        ? (run.stopping ? "正在停止" : title + " · " + (run.completed + 1) + " / " + run.total) + "　" + current
        : title + (run.stopping ? "已停止" : "完成") + (run.total === 1 ? " · " + current : "");
    var counts = ["通过 " + run.passed, "未通过 " + run.failed];
    if (run.stopping) counts.push("未完成 " + (run.total - run.completed));
    else if (active) counts.push("等待 " + run.waiting.size);
    if (run.skipped) counts.push("跳过 " + run.skipped + " 个非文本模型");
    if (run.interrupted) {
        detail.textContent = run.interrupted + "，已保留其余模型的测试记录";
    } else if (!active && run.total === 1 && run.last?.reason_detail) {
        detail.textContent = run.last.reason_label + " · " + run.last.reason_detail;
    } else {
        detail.textContent = counts.join("　") + (active ? "" : "　耗时 " + ((Date.now() - run.started) / 1000).toFixed(1) + " 秒");
    }
}

function saveModelTestResult(modelId, kind, record) {
    var store = kind === "adult" ? state.modelNsfwAvailability : state.modelAvailability;
    store[modelId] = record;
    if (state.settings) {
        var statuses = state.settings.model_test_statuses || (state.settings.model_test_statuses = {});
        (statuses[modelId] || (statuses[modelId] = {}))[kind] = record;
    }
}

async function runModelTests(kind, selected) {
    if (modelTestsAreBlocked()) return;
    if (typeof flushSettingsAutosave === "function" && !await flushSettingsAutosave()) return;
    if (modelTestsAreBlocked()) return;
    var allRows = currentModelCatalog();
    var models = selected ? allRows.filter(function (item) {
        return !item.nonText && selected.has(item.id);
    }) : enabledModelsForCurrentProvider();
    if (!models.length) { toast("请选择可用于文字翻译的模型", "error"); return; }
    var run = newModelOperation("tests");
    Object.assign(run, {
        kind: kind, total: models.length, completed: 0, passed: 0, failed: 0,
        skipped: selected ? 0 : allRows.filter(function (item) { return item.nonText; }).length,
        waiting: new Set(models.map(function (item) { return item.id; })),
    });
    setSettingsBusy("testing");
    try {
        for (var item of models) {
            if (run.stopping) break;
            run.waiting.delete(item.id);
            run.current = item.id;
            renderModelActivity(run);
            renderSettingsModelPicker();
            var record;
            try {
                var result = await requestModelTest(item.id, kind, run);
                if (!result) break;
                record = result.test_status || {
                    status: result.ok === false ? "unavailable" : kind === "adult" && !result.nsfw_supported ? "restricted" : "available",
                    tested_at: new Date().toISOString(), stale: false,
                };
            } catch (error) {
                if (!error.testStatus && (error.localServiceUnavailable || [409, 422].includes(error.httpStatus))) {
                    run.stopping = true;
                    run.interrupted = error.message;
                    break;
                }
                record = error.testStatus || {
                    status: kind === "adult" ? "error" : "unavailable", stale: false,
                    tested_at: new Date().toISOString(), reason_label: "测试失败",
                    reason_detail: error.message || "请检查本机翻译服务",
                };
            }
            saveModelTestResult(item.id, kind, record);
            run.last = record;
            run.completed += 1;
            if (record.status === "available") run.passed += 1;
            else run.failed += 1;
        }
    } finally {
        run.finished = true;
        if (run.completed === run.total) run.stopping = false;
        state.lastModelTestKind = kind;
        finishModelOperation(run);
        setSettingsBusy("");
        renderSettingsModelPicker();
        renderModelActivity(run);
    }
}

function testSingleModel(modelId, testKind) {
    return runModelTests(testKind, new Set([modelId]));
}

function testModelAvailability(modelId) {
    return testSingleModel(modelId, "basic");
}

function testModelNsfwAvailability(modelId) {
    return testSingleModel(modelId, "adult");
}

function testEnabledModels(testKind) {
    return runModelTests(testKind);
}
