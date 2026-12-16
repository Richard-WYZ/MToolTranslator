from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest


HARNESS = r'''
const assert = require("node:assert/strict"), fs = require("node:fs"), vm = require("node:vm");
const html = fs.readFileSync("ui/templates/index.html", "utf8"), nodes = {};
for (const [, , id] of html.matchAll(/<(\w+)[^>]*\bid="([^"]+)"/g)) {
    nodes[id] = {value: "", listeners: {}, disabled: false,
        addEventListener(event, listener) { this.listeners[event] = listener; }};
}
const requests = [], notices = [], busy = [];
let allowSave = true, failModel = "", failBenchmark = false;
const context = {
    state: {settingsDirty: false, settingsBusy: "", taskStatus: "idle", modelBenchmark: {status: "idle"},
        modelCatalog: {api: [{id: "api:model-a", enabled: true}, {id: "api:model-b", enabled: true}, {id: "api:disabled", enabled: false}]},
        modelAvailability: {}, modelNsfwAvailability: {}},
    el: id => { assert.ok(nodes[id], "Missing element " + id); return nodes[id]; },
    window: {confirm() { throw new Error("A button click must not open a confirmation dialog"); }},
    toast: (message, kind) => notices.push({message, kind}),
    modelLabel: value => value, all: () => [],
    flushSettingsAutosave: async () => allowSave,
    API: {post: async (path, payload) => {
        requests.push({path, payload});
        if (path === "/settings/benchmark/start") {
            if (failBenchmark) throw new Error("benchmark request failed");
            return {status: "running"};
        }
        if (payload.model === failModel) throw new Error("model request failed");
        return {nsfw_supported: true, test_status: {status: "available"}};
    }},
};
vm.createContext(context);
for (const file of ["model-testing", "model-benchmark", "settings"]) {
    vm.runInContext(fs.readFileSync("ui/static/js/" + file + ".js", "utf8"), context);
}
context.currentModelCatalog = () => context.state.modelCatalog.api;
context.currentSettingsProvider = () => "api";
context.settingsTaskIsActive = () => ["starting", "running", "paused", "stopping", "finalizing"].includes(context.state.taskStatus);
context.setSettingsBusy = mode => { context.state.settingsBusy = mode; busy.push(mode); };
context.renderSettingsModelPicker = () => {};
context.renderModelBenchmark = () => {};
context.scheduleBenchmarkPoll = () => {};
context.bindSettingsEvents();
async function settle() { for (let index = 0; index < 12; index++) await Promise.resolve(); }
'''


def run_ui(script: str) -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for model action interaction checks")
    result = subprocess.run(
        [node, "-"], cwd=Path(__file__).resolve().parents[1], input=HARNESS + script,
        text=True, capture_output=True, encoding="utf-8", timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("kind,button,store", [
    ("basic", "btn-test-enabled-models", "modelAvailability"),
    ("adult", "btn-test-enabled-nsfw", "modelNsfwAvailability"),
])
def test_batch_model_test_buttons_request_immediately_without_confirmation(kind, button, store):
    run_ui(f'''
(async () => {{
    nodes[{button!r}].listeners.click();
    await settle();
    assert.equal(requests.length, 2);
    assert.ok(requests.every(request => request.path === "/settings/connection-test"));
    assert.equal(requests[0].payload.model, "api:model-a");
    assert.equal(requests[1].payload.model, "api:model-b");
    assert.ok(requests.every(request => request.payload.test_kind === {kind!r} && request.payload.protocol === "auto"));
    assert.equal(context.state[{store!r}]["api:model-a"].status, "available");
    assert.equal(context.state.settingsBusy, "");
}})().catch(error => {{ console.error(error); process.exitCode = 1; }});
''')


@pytest.mark.parametrize("kind", ["basic", "adult"])
def test_batch_stop_interrupts_only_the_active_model_and_preserves_prior_status(kind):
    run_ui(r'''
(async () => {
    const kind = "__KIND__";
    Object.assign(context, {AbortController, setTimeout, clearTimeout, crypto:require("node:crypto").webcrypto});
    const store = kind === "adult" ? context.state.modelNsfwAvailability : context.state.modelAvailability;
    const catalog = context.state.modelCatalog.api;
    const waiting = {id: "api:third", enabled: true};
    catalog.push(waiting);
    store["api:model-b"] = {status:"available", tested_at:"original"};
    store["api:third"] = {status:"untested"};
    let signal;
    context.API.post = async (path,payload,options) => {
        requests.push({path,payload});
        if (path.endsWith("/cancel")) return {cancelled:true};
        if (payload.model === "api:model-a") return {test_status:{status:"available",tested_at:"updated"}};
        signal = options.signal;
        return new Promise((resolve,reject) => signal.addEventListener("abort",()=>reject(new Error("abort"))));
    };
    const running = context.testEnabledModels(kind);
    await settle();
    assert.equal(requests.length,2);
    assert.notEqual(requests[0].payload.operation_id, requests[1].payload.operation_id);
    assert.match(requests[1].payload.operation_id,/^[a-f0-9]{32}$/);
    assert.equal(context.modelTestStage(catalog[1],kind),"testing");
    assert.equal(context.modelTestStage(waiting,kind),"queued");
    assert.match(nodes["model-activity-label"].textContent,/2 \/ 3/);
    assert.equal(nodes["btn-stop-model-tests"].disabled,false);
    await Promise.all([context.stopModelOperation(),context.stopModelOperation()]);
    await running;
    assert.equal(requests.length,3);
    assert.equal(requests[2].path, "/settings/operations/"+requests[1].payload.operation_id+"/cancel");
    assert.equal(signal.aborted,true);
    assert.equal(store["api:model-a"].tested_at,"updated");
    assert.equal(store["api:model-b"].tested_at,"original");
    assert.equal(store["api:third"].status,"untested");
    assert.equal(context.state.settingsBusy,"");
    assert.match(nodes["model-activity-label"].textContent,/已停止/);
    assert.equal(nodes["model-activity-spinner"].hidden,true);
    assert.equal(context.modelTestsAreBlocked(),false);
})().catch(error=>{console.error(error);process.exitCode=1;});
'''.replace("__KIND__", kind))


def test_retest_only_matching_failures_and_local_outage_does_not_mark_untested_rows():
    run_ui(r'''
(async () => {
    const catalog = context.state.modelCatalog.api;
    catalog.forEach(item => item.name = item.id.slice(4));
    catalog.push({id:"api:video",name:"video",nonText:true,outputs:["video"],enabled:false});
    const store = context.state.modelAvailability;
    store["api:model-a"] = {status:"unavailable", reason_label:"额度用尽", http_status:429};
    store["api:model-b"] = {status:"unavailable", reason_label:"上游 404", http_status:404};
    store["api:disabled"] = {status:"unavailable", reason_label:"上游 404"};
    store["api:video"] = {status:"unavailable", reason_label:"上游 404"};
    nodes["settings-model-filter"].value="failed";
    nodes["settings-model-search"].value="４０４";
    nodes["btn-retest-failed"].listeners.click();
    await settle();
    assert.equal(requests.length,1);
    assert.equal(requests[0].payload.model,"api:model-b");
    assert.equal(store["api:model-b"].status,"available");
    assert.equal(store["api:model-a"].status,"unavailable");
    let offlineCalls=0;
    context.API.post = async()=>{offlineCalls++;throw Object.assign(new Error("offline"),{localServiceUnavailable:true});};
    await context.testEnabledModels("basic");
    assert.equal(offlineCalls,1);
    assert.equal(store["api:model-b"].status,"available");
    assert.equal(store["api:model-a"].reason_label,"额度用尽");
    assert.match(nodes["model-activity-label"].textContent,/已停止/);
    assert.equal(context.state.settingsBusy,"");
})().catch(error=>{console.error(error);process.exitCode=1;});
''')


def test_benchmark_starts_only_explicitly_selected_enabled_models():
    run_ui(r'''
(async () => {
    nodes["benchmark-mode"].value = "deep";
    await nodes["btn-benchmark-start"].listeners.click();
    assert.equal(requests.length, 0, "Enabling models must not opt them all into a paid test");
    nodes["btn-benchmark-all"].listeners.click();
    await nodes["btn-benchmark-start"].listeners.click();
    assert.equal(requests.length, 1);
    assert.equal(requests[0].path, "/settings/benchmark/start");
    assert.equal(requests[0].payload.mode, "deep");
    assert.equal(requests[0].payload.provider, "api");
    assert.equal(Array.from(requests[0].payload.models).join(","), "api:model-a,api:model-b");
    assert.equal(context.state.modelBenchmark.status, "running");
    await nodes["btn-benchmark-start"].listeners.click();
    assert.equal(requests.length, 1, "An active benchmark must not start again");
})().catch(error => { console.error(error); process.exitCode = 1; });
''')


def test_direct_model_actions_keep_running_empty_selection_save_failure_and_request_failure_guards():
    run_ui(r'''
(async () => {
    context.state.taskStatus = "running";
    nodes["btn-test-enabled-models"].listeners.click();
    await nodes["btn-benchmark-start"].listeners.click();
    await settle();
    assert.equal(requests.length, 0);
    context.state.taskStatus = "idle";
    allowSave = false;
    nodes["btn-test-enabled-nsfw"].listeners.click();
    await settle();
    assert.equal(requests.length, 0);
    allowSave = true;
    context.state.modelCatalog.api.forEach(model => model.enabled = false);
    nodes["btn-test-enabled-models"].listeners.click();
    await nodes["btn-benchmark-start"].listeners.click();
    await settle();
    assert.equal(requests.length, 0);
    context.state.modelCatalog.api[0].enabled = true;
    context.state.modelCatalog.api[1].enabled = true;
    failModel = "api:model-a";
    nodes["btn-test-enabled-models"].listeners.click();
    await settle();
    assert.equal(requests.length, 2);
    assert.equal(context.state.modelAvailability["api:model-a"].status, "unavailable");
    assert.equal(context.state.modelAvailability["api:model-b"].status, "available");
    assert.equal(context.state.settingsBusy, "");
    failBenchmark = true;
    nodes["btn-benchmark-all"].listeners.click();
    await nodes["btn-benchmark-start"].listeners.click();
    assert.equal(requests.length, 3);
    assert.ok(notices.some(notice => notice.message === "benchmark request failed" && notice.kind === "error"));
})().catch(error => { console.error(error); process.exitCode = 1; });
''')


def test_benchmark_start_waiting_for_response_cannot_be_submitted_twice():
    run_ui(r'''
(async () => {
    let release;
    context.API.post = async (path, payload) => {
        requests.push({path, payload});
        await new Promise(resolve => { release = resolve; });
        return {status: "running"};
    };
    nodes["btn-benchmark-all"].listeners.click();
    const first = nodes["btn-benchmark-start"].listeners.click();
    const second = nodes["btn-benchmark-start"].listeners.click();
    await settle();
    assert.equal(requests.length, 1);
    release();
    await Promise.all([first, second]);
    assert.equal(context.state.modelBenchmark.status, "running");
})().catch(error => { console.error(error); process.exitCode = 1; });
''')


def test_benchmark_picker_separates_provider_selection_budget_and_mode():
    run_ui(r'''
(async () => {
    nodes["benchmark-mode"].value = "standard";
    context.translationBudget = () => ({max_requests: 5});
    context.renderBenchmarkPicker(false);
    assert.equal(nodes["btn-benchmark-start"].disabled, true);
    nodes["benchmark-add"].listeners.change.call({value: "api:model-b"});
    context.renderBenchmarkPicker(false);
    assert.match(nodes["benchmark-plan"].textContent, /40 条.*2 次请求.*5 次请求/);
    context.state.settings = {active_api_profile: "other"};
    context.renderBenchmarkPicker(false);
    assert.equal(nodes["btn-benchmark-start"].disabled, true);
    nodes["benchmark-add"].listeners.change.call({value: "api:model-a"});
    nodes["benchmark-add"].listeners.change.call({value: "api:disabled"});
    await nodes["btn-benchmark-start"].listeners.click();
    assert.equal(requests.length, 1);
    assert.deepEqual(Array.from(requests[0].payload.models), ["api:model-a"]);
    assert.equal(requests[0].payload.budget.max_requests, 5);
})().catch(error => { console.error(error); process.exitCode = 1; });
''')


def test_benchmark_report_shows_usage_and_hides_unqualified_actions():
    run_ui(r'''
context.escapeHtml = value => value;
context.formatDuration = () => "0s";
const report = context.renderBenchmarkResult({
    mode: "standard",
    token_usage: {budget: {input_price: 10, output_price: 30}},
    results: [{model: "api:model-a", accepted_per_minute: 123, first_pass_rate: .975,
        acceptance_rate: .95, critical_rate: .05, truncated_batches: 1, retry_batches: 1, retried_rows: 2,
        tokens_per_10k: 20000, input_tokens_per_10k: 15000, output_tokens_per_10k: 5000}],
    recommendations: {auto_applicable: false, warning: "暂无推荐", profiles: {}}
}, null, false);
assert.match(report, /123\.0.*97\.5%.*95%.*严重 5%.*2 条补译.*截断 1 批.*20,000 Token.*0\.300/);
assert.doesNotMatch(report, /data-apply-benchmark/);
assert.match(report, /暂无推荐/);
''')


def test_identical_strategy_targets_are_merged_and_applied_selection_stays_visible():
    run_ui(r'''
context.escapeHtml = value => value;
const profile = {primary_model: "api:one", fast_model: "api:one", quality_model: "api:one",
    sensitive_model: "api:one", sensitive_fallback_model: "api:one"};
const recommendations = {profiles: {quality: profile, balanced: profile, efficiency: profile, nsfw: profile}};
const cards = context.benchmarkStrategies(recommendations, {profile, strategy: "quality"}, false);
assert.equal((cards.match(/data-apply-benchmark/g) || []).length, 1);
assert.match(cards, /相同模型分配已合并/);
assert.match(cards, /已应用/);
assert.match(cards, /disabled/);
''')
