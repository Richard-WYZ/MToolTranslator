"""A stop must cover the active sample, queued samples, the last callback and late UI replies."""

from __future__ import annotations

import shutil
import subprocess
import threading
from pathlib import Path

import pytest


def test_benchmark_api_rejects_non_text_output_before_start(monkeypatch):
    from fastapi import HTTPException
    from app.services import model_benchmark as service

    monkeypatch.setattr(service, "public_settings", lambda: {
        "api": {"models": ["chat", "video"], "non_text_outputs": {"video": ["video"]}}
    })
    monkeypatch.setattr(service, "disabled_models", lambda _provider: [])
    monkeypatch.setattr(service, "configured_non_text_outputs", lambda **_: {"chat": ["audio"]})
    for name in ("video", "chat"):
        with pytest.raises(HTTPException, match="非文本") as error:
            service._validate_enabled_models("api", [f"api:{name}"])
        assert error.value.status_code == 400


def test_progress_announces_first_sample_and_cancel_during_final_request_prevents_scoring(monkeypatch):
    from translation.benchmark import runner

    cases, _ = runner.cases_for_mode("quick")
    cancel = threading.Event()
    progress = []
    calls = []

    def sample(model, case, repetition, _classifier):
        assert progress[-1]["completed"] == len(calls)
        assert progress[-1]["case_id"] == case.case_id
        assert progress[-1]["model"] == model
        calls.append(case.case_id)
        if len(calls) == len(cases):
            cancel.set()
        return {}

    monkeypatch.setattr(runner, "_run_sample", sample)
    monkeypatch.setattr(runner, "aggregate_model", lambda *_a, **_kw: pytest.fail("cancelled run scored"))
    with pytest.raises(runner.BenchmarkCancelled):
        runner.run_benchmark("api", ["api:test"], "quick", cancel_event=cancel, progress_callback=progress.append)
    assert calls == [case.case_id for case in cases]
    assert progress[-1]["completed"] == len(cases) - 1


def test_cancellation_in_progress_callback_stops_before_another_request(monkeypatch):
    from translation.benchmark import runner

    cancel = threading.Event()
    calls = []
    monkeypatch.setattr(runner, "_run_sample", lambda model, *_: calls.append(model) or {})

    def progress(item):
        if item["completed"] == 1:
            cancel.set()

    with pytest.raises(runner.BenchmarkCancelled):
        runner.run_benchmark("api", ["api:a", "api:b"], "quick", cancel_event=cancel, progress_callback=progress)
    assert calls == ["api:a"]


@pytest.mark.parametrize("status,kind,message,reason,expected", [
    (429, "rate_limit_error", "no credits remaining", "quota_exhausted", 1),
    (401, "invalid_api_key", "authentication failed", "authentication", 1),
    (404, "model_not_found", "model not found", "model_not_found", 1),
    (403, "RegionError", "unsupported region", "region_restricted", 1),
    (404, "upstream_error", "not found", "upstream_not_found", 6),
    (429, "rate_limit_error", "Retry after 2 seconds", "rate_limited", 6),
    (403, "content_filter", "content policy", "content_restricted", 6),
])
def test_permanent_error_skips_only_that_model_and_redacts_errors(
    monkeypatch, status, kind, message, reason, expected,
):
    import json
    from app.services import model_benchmark as service
    from translation.benchmark import runner

    calls = []
    progress = []

    def sample(model, *_args, **_kwargs):
        calls.append(model)
        if model == "api:working":
            return "示例回答"
        error = RuntimeError("hidden value in exception")
        error.status_code = status
        error.response_body = json.dumps({"error": {"type": kind, "message": message + " hidden value"}})
        raise error

    monkeypatch.setattr(runner, "translate_once", sample)
    monkeypatch.setattr(runner, "_protocol_for_model", lambda _model: "chat_completions")
    result = service.run_benchmark("api", ["api:failing", "api:working"], "quick", progress_callback=progress.append)
    record = next(item for item in result["results"] if item["model"] == "api:failing")
    assert calls.count("api:failing") == expected and calls.count("api:working") == 6
    assert record["reason_code"] == reason
    assert record["http_status"] == status
    assert not record["qualified"]
    assert result["completed"] == progress[-1]["completed"] == 6 + expected
    assert record["skipped_samples"] == result["skipped"] == progress[-1]["skipped"] == 6 - expected
    assert "hidden value" not in json.dumps(result)


def test_old_benchmark_details_are_not_sent_to_the_browser(monkeypatch):
    from app.services import model_benchmark as service

    sample = {"model": "api:example", "sample_results": [{"output": "unwanted output"}],
              "errors": ["insufficient_quota unwanted secret"]}
    monkeypatch.setattr(service, "_TASK", None)
    monkeypatch.setattr(service, "load_benchmark", lambda: {"result": {"results": [sample]}})
    result = service.benchmark_status()
    assert "unwanted" not in repr(result)
    assert result["result"]["results"][0]["reason_label"] == "额度用尽"
    assert "sample_results" in sample and "errors" in sample


def test_late_benchmark_response_cannot_replace_report_or_stop_successor(monkeypatch):
    from app.services import model_benchmark as service

    started = threading.Event()
    release = threading.Event()
    saved = []
    previous = {"mode": "quick"}
    monkeypatch.setattr(service, "_TASK", None)
    monkeypatch.setattr(service, "_validate_enabled_models", lambda *_: None)
    monkeypatch.setattr(service, "load_benchmark", lambda: {"result": previous, "applied": None})
    monkeypatch.setattr(service, "save_benchmark", lambda data: saved.append(data) or True)

    def run(*_args, progress_callback, **kwargs):
        progress_callback({"completed": 5, "total": 6, "model": "api:test", "case_id": "runtime_tokens"})
        started.set()
        assert release.wait(4)
        return {"mode": "standard"}

    monkeypatch.setattr(service, "run_benchmark", run)
    first = service.start_benchmark("api", ["api:test"], "quick", {})
    task = service._TASK
    try:
        assert started.wait(2)
        assert service.benchmark_status()["completed"] == 5
        other_id = "a" * 32
        service.cancel_benchmark(task_id=other_id)
        assert task.progress()["status"] == "running"
        service.cancel_benchmark(task_id=first["task_id"])
        assert task.progress()["status"] == "stopping"
        assert service.benchmark_active()
    finally:
        release.set()
        task._thread.join(2)
    assert not task._thread.is_alive()
    assert saved == []
    state = service.benchmark_status()
    assert state["status"] == "cancelled" and state["result"] == previous
    assert state["completed"] == 5 and state["total"] == 6


def test_stop_arriving_before_start_sends_no_model_request(monkeypatch):
    from app.services import model_benchmark as service

    task_id = "1" * 32
    monkeypatch.setattr(service, "_TASK", None)
    monkeypatch.setattr(service, "_validate_enabled_models", lambda *_: None)
    seen = []
    monkeypatch.setattr(service, "run_benchmark", lambda *_a, **_kw: seen.append("called"))
    assert service.cancel_benchmark(task_id=task_id)["status"] == "cancelled"
    service.start_benchmark("api", ["api:test"], "quick", {}, task_id=task_id)
    task = service._TASK
    task._thread.join(2)
    assert task.progress()["status"] == "cancelled" and seen == []


def test_stop_route_reaches_running_sample_and_releases_controls(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routes import settings
    from app.services import model_benchmark as service
    from translation.benchmark import runner
    from translation.models.transport import check_cancelled

    started = threading.Event()
    cancel_seen = threading.Event()
    finished = threading.Event()
    calls = []

    def waiting_for_response(*_args, **_kwargs):
        calls.append("requested")
        started.set()
        try:
            for _ in range(200):
                if finished.wait(.01):
                    return ""
                check_cancelled()
            return ""
        finally:
            cancel_seen.set()

    monkeypatch.setattr(service, "_TASK", None)
    monkeypatch.setattr(service, "_validate_enabled_models", lambda *_: None)
    monkeypatch.setattr(service, "load_benchmark", lambda: {})
    monkeypatch.setattr(service, "save_benchmark", lambda *_: pytest.fail("saved a cancelled report"))
    monkeypatch.setattr(runner, "translate_once", waiting_for_response)
    app = FastAPI()
    app.include_router(settings.create_router(tasks={}))
    task_id = "b" * 32
    suffix = "?task_id=" + task_id
    path = "/api/settings/benchmark"
    with TestClient(app) as client:
        payload = {"models": ["api:a", "api:b"], "provider": "api", "mode": "quick"}
        result = client.post(path + "/start" + suffix, json=payload)
        assert result.status_code == 200 and result.json()["task_id"] == task_id
        try:
            assert started.wait(1)
            status = client.get(path).json()
            assert status["current_model"] == "api:a" and status["completed"] == 0 and status["total"] == 12
            assert client.post(path + "/cancel?task_id=wrong").status_code == 422
            assert client.post(path + "/cancel" + suffix).status_code == 200
            assert cancel_seen.wait(1)
            service._TASK._thread.join(1)
            assert client.get(path).json()["status"] == "cancelled"
            assert not service.benchmark_active()
            assert calls == ["requested"]
        finally:
            finished.set()
            service._TASK._thread.join(2)


def test_benchmark_ui_start_stop_and_late_poll_are_scoped():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for benchmark interface checks")
    script = r'''
const assert = require("node:assert/strict"), vm = require("node:vm"), fs = require("node:fs");
const timers = new Map(), requests = [], nodes = {};
for (const [, id] of fs.readFileSync("ui/templates/index.html", "utf8").matchAll(/\bid="([^"]+)"/g)) {
    nodes[id] = {hidden: false, disabled: false, style: {}, value: "", textContent: ""};
}
let serial = 0, finishStart, finishPoll, notifications = [];
const uuid = "12345678-1234-1234-1234-123456789abc";
const id = uuid.replaceAll("-", "");
const context = {
    state: {settings: {}, settingsBusy: "", settingsDirty: false, modelBenchmark: {status: "idle"}},
    el: name => nodes[name], currentSettingsProvider: () => "api",
    currentModelCatalog: () => [{id: "api:quick", enabled: true}],
    window: {crypto: {randomUUID: () => uuid}}, modelLabel: value => value.replace("api:", ""),
    settingsTaskIsActive: () => false, updateSettingsControls() {},
    setTimeout(fn, delay) {const key = ++serial; timers.set(key, {fn, delay}); return key;},
    clearTimeout(key) {timers.delete(key);}, toast(message) {notifications.push(message);},
    API: {
        post: async (url) => {
            requests.push(url);
            if (url.includes("/start")) return new Promise(resolve => {finishStart = resolve;});
            return {task_id: id, status: "cancelled", completed: 0, total: 6};
        },
        get: async () => new Promise(resolve => {finishPoll = resolve;}),
    },
};
vm.createContext(context);
vm.runInContext(fs.readFileSync("ui/static/js/model-benchmark.js", "utf8"), context);
(async () => {
    nodes["benchmark-mode"].value = "quick";
    const start = context.startModelBenchmark();
    assert.equal(nodes["benchmark-progress"].hidden, false);
    assert.match(nodes["benchmark-progress-label"].textContent, /准备/);
    assert.equal(nodes["btn-benchmark-cancel"].disabled, false);
    const cancelling = context.cancelModelBenchmark();
    assert.equal(nodes["btn-benchmark-cancel"].disabled, true);
    assert.match(nodes["benchmark-progress-label"].textContent, /停止/);
    await cancelling;
    assert.equal(requests[0], "/settings/benchmark/start?task_id="+id);
    assert.equal(requests[1], "/settings/benchmark/cancel?task_id="+id);
    finishStart({task_id: id, status: "running"});
    await start;
    assert.equal(context.state.modelBenchmark.status, "cancelled");
    assert.match(nodes["benchmark-empty"].textContent, /已停止/);
    assert.equal(nodes["btn-benchmark-start"].disabled, false);
    context.state.modelBenchmark = {status: "running", task_id: id, current_model: "api:quick",
        current_case: "ui_save", completed: 3, total: 6, percentage: 50};
    context.renderModelBenchmark();
    assert.match(nodes["benchmark-progress-label"].textContent, /quick.*界面提示/);
    assert.match(nodes["benchmark-progress-value"].textContent, /3 \/ 6/);
    const stale = context.loadModelBenchmark();
    await context.cancelModelBenchmark();
    finishPoll({status: "running", task_id: id});
    await stale;
    assert.equal(context.state.modelBenchmark.status, "cancelled");
    assert.equal(timers.size, 0);
    context.state.modelBenchmark = {status: "running", task_id: id};
    context.API.get = async () => { throw Error("temporary network failure"); };
    await context.loadModelBenchmark();
    assert.match(nodes["benchmark-progress-label"].textContent, /重试/);
    assert.equal(nodes["btn-benchmark-cancel"].disabled, false);
    assert.equal(timers.size, 1);
    context.API.get = async () => ({status: "completed", task_id: id});
    await [...timers.values()][0].fn();
    assert.equal(nodes["benchmark-progress"].hidden, true);
    assert.equal(nodes["btn-benchmark-start"].disabled, false);
})().catch(err => { console.error(err); process.exitCode = 1; });
'''
    result = subprocess.run(
        [node, "-"], input=script, cwd=Path(__file__).resolve().parents[1],
        capture_output=True, text=True, encoding="utf-8", timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
