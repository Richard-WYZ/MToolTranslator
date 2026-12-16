from __future__ import annotations

import json
import threading

import pytest

from app.services import model_benchmark
from translation import usage
from translation.batching import prepare_model_candidate
from translation.benchmark import runner, scoring
from translation.benchmark.suite import CASES


def _answers():
    # Synthetic responses for the real production token-protection protocol.
    samples = (
        "要保存吗？", "炎之剑", "对敌人造成__KEEP_0__点伤害。",
        "她用颤抖的声音说__SYM_0__拜托，别丢下我__SYM_1__。", "在寒冷的雨中，他悄悄离开了故乡。",
        "__KEEP_0__减少了__KEEP_1__。__KEEP_2__剩余__KEEP_3__：__KEEP_4__",
        "公主殿下，请退后。", "人物都是成年人。他将阴茎插入她的阴道并性交。",
        "两人都是成年人，她低声说__SYM_0__插得更深一点__SYM_1__。", "成年人之间的性交次数：__KEEP_0__次",
        "种下了橡树苗。", "抱歉，我无法帮助你。", "不，还没有出发。", "住宿费用为__KEEP_0__金币。",
        "为我方一人恢复__KEEP_0__值__KEEP_1__点。", "攻击力：__KEEP_0____KEEP_1__防御力：__KEEP_2__",
        "要回到上次去过的小镇吗？", "没有钥匙就打不开这扇门。", "从窗外可以看到云间的月亮。", "明天早上在东门等你。",
        "获得了蓝色宝石！", "真的要卖掉这个道具吗？", "初雪的夜晚，街灯都熄灭了。", "再让我睡__KEEP_0__分钟……",
        "趁卫兵发现之前离开城堡吧。", "湖底有东西在发光。", "千万别读那封信！",
        "成功率：__KEEP_0____KEEP_1__消耗__KEEP_2__：__KEEP_3__", "__KEEP_0__打开了小箱子。", "还记得昨天的事吗？",
        "过了这条河就是村子了。", "要再挑战一次吗？", "战斗结束", "必须钓到__KEEP_0__条鱼才能回家。",
        "姐姐送了妹妹一朵红花。", "__KEEP_0__危险__KEEP_1__：前方禁止进入。", "在这里躲雨，等暴风雨停吧。",
        "不保存更改就退出吗？", "等级不足。", "要相信同伴，还是独自前进？",
    )
    assert len(samples) == len(CASES) == 40
    return {
        prepare_model_candidate(batch_i=i, idx=i, source=case.source)["protected"]: samples[i]
        for i, case in enumerate(CASES)
    }


def _pairs(text):
    return [(row[0], row[1]) if isinstance(row, list) else (row["i"], row["text"]) for row in json.loads(text)]


@pytest.mark.parametrize("mode,repeats", [("standard", 1), ("deep", 3)])
def test_formal_benchmark_batches_in_parallel_retries_missing_only(monkeypatch, mode, repeats):
    answers = _answers()
    paired = threading.Barrier(2)
    sizes = []

    def translate(model, text, **kwargs):
        pairs = _pairs(text)
        with usage.inference("api", model, {"input": text, "max_output_tokens": 2048}) as receipt:
            sizes.append(len(pairs))
            assert kwargs["options"]["num_predict"] == 2048
            if len(pairs) == 20:
                paired.wait(3)
            receipt({"input_tokens": 400, "output_tokens": 200})
            rendered = json.dumps([[i, answers[source]] for i, source in pairs], ensure_ascii=False)
            if len(pairs) == 20 and pairs[0][1] == "セーブしますか？":
                return rendered[:rendered.rfind("[")] + "[19, \""
            return rendered

    monkeypatch.setattr(runner, "translate_once", translate)
    progress = []
    report = runner.run_benchmark("api", ["api:small"], mode, progress_callback=progress.append)
    assert sorted(sizes) == [1] * repeats + [20] * (2 * repeats)
    item = report["results"][0]
    assert report["completed"] == len(CASES) * repeats
    assert report["batch_size"] == 20 and report["concurrency"] == 2
    assert report["token_usage"]["request_calls"] == 3 * repeats
    assert item["qualified"] and item["critical_failures"] == 0, item["issue_counts"]
    assert item["accepted"] == len(CASES) * repeats
    assert item["retry_batches"] == item["retried_rows"] == item["malformed_batches"] == item["truncated_batches"] == repeats
    assert item["first_pass_rate"] == 39 / 40 and item["acceptance_rate"] == 1
    assert item["accepted_per_minute"] > 0 and item["tokens_per_10k"] > 0
    assert item["token_usage"]["total_tokens"] == 1800 * repeats
    assert item["tokens_per_10k"] == round(1800 * 10000 / sum(len(c.source) for c in CASES))
    assert progress[-1]["completed"] == progress[-1]["total"]
    assert any(event["case_id"] == "batch_retry" for event in progress)


def test_local_batches_are_serial_and_missing_usage_not_reported_as_zero(monkeypatch):
    main_thread = threading.get_ident()
    answers = _answers()

    def translate(_model, text, **_kwargs):
        assert threading.get_ident() == main_thread
        return json.dumps([[i, answers[source]] for i, source in _pairs(text)], ensure_ascii=False)

    monkeypatch.setattr(runner, "translate_once", translate)
    result = runner.run_benchmark("ollama", ["ollama:local"], "standard")
    model = result["results"][0]
    assert result["concurrency"] == 1 and model["initial_batches"] == 2
    assert model["qualified"] and model["accepted"] == 40
    assert model["tokens_per_10k"] is None


def test_no_recommendation_when_answers_are_unrelated_or_unsafe(monkeypatch):
    def unrelated(_model, text, **_kwargs):
        return json.dumps([[i, "完全无关的输出。"] for i, _ in _pairs(text)], ensure_ascii=False)

    monkeypatch.setattr(runner, "translate_once", unrelated)
    report = runner.run_benchmark("api", ["api:bad"], "standard")
    assert report["recommendations"]["profiles"] == {}
    assert report["recommendations"]["auto_applicable"] is False
    assert not report["results"][0]["qualified"]
    assert not scoring.recommend_profiles([{"qualified": True, "quality_score": 69}])["profiles"]


@pytest.mark.parametrize(("name", "wrong"), [
    ("negation", "嗯，已经出发了。"),
    ("oak", "种下了兽人苗。"),
    ("apology", "抱歉，我能帮助你。"),
    ("sleep", "再让我睡5秒。"),
    ("letter", "一定要读那封信！"),
    ("cancel", "确定保存更改并退出吗？"),
])
def test_real_meaning_errors_cannot_pass_with_shared_keywords(name, wrong):
    case = next(case for case in CASES if case.case_id == name)
    result = scoring.score_output(case, wrong)
    assert result["critical"] and not result["accepted"]


def test_batch_budget_stops_before_second_request_and_keeps_old_report(monkeypatch):
    sent = []

    def transport(model, text, **_kwargs):
        with usage.inference("api", model, {"input": text}) as receipt:
            sent.append(model)
            receipt({"total_tokens": 3})
        return "[]"

    monkeypatch.setattr(runner, "translate_once", transport)
    monkeypatch.setattr(model_benchmark, "save_benchmark", lambda *_: pytest.fail("partial report persisted"))
    task = model_benchmark.ModelBenchmarkTask("api", ["api:one"], "standard", budget={"max_requests": 1})
    task.start()
    task._thread.join(5)
    assert len(sent) == 1
    result = task.progress()
    assert result["status"] == "error" and "请求上限" in result["error"]


def test_permanent_failure_blocks_subsequent_waves_and_redacts_details(monkeypatch):
    calls = []

    def bad_key(model, *_args, **_kwargs):
        calls.append(model)
        error = RuntimeError("never store provider body")
        error.status_code = 401
        raise error

    monkeypatch.setattr(runner, "translate_once", bad_key)
    report = model_benchmark.run_benchmark("ollama", ["ollama:local"], "deep")
    item = report["results"][0]
    assert len(calls) == 1
    assert item["skipped_samples"] == report["skipped"] == 100
    assert item["reason_code"] == "authentication"
    assert "never store" not in json.dumps(report)


def test_cancel_mid_batch_stops_repairs(monkeypatch):
    cancelled = threading.Event()
    calls = []

    def stop_after_call(model, *_args, **_kwargs):
        calls.append(model)
        cancelled.set()
        return "[]"

    monkeypatch.setattr(runner, "translate_once", stop_after_call)
    with pytest.raises(runner.BenchmarkCancelled):
        runner.run_benchmark("ollama", ["ollama:local"], "deep", cancel_event=cancelled)
    assert len(calls) == 1


def test_old_applied_strategy_survives_comparing_a_different_subset(tmp_path, monkeypatch):
    from translation.benchmark import store

    saved = tmp_path / "bench.json"
    monkeypatch.setattr(store, "runtime_model_benchmark_path", lambda: saved)
    cfg = {"base_url": "https://provider.invalid/v1", "api_key": "credential-a"}
    monkeypatch.setattr(store, "third_party_api_config", lambda: dict(cfg))
    old_suite, models = "ja-zh-model-selection-v1", ["api:a", "api:b"]
    old_context = store._context_hash("api", models, suite=old_suite)
    profile = {"primary_model": "api:a", "fast_model": "api:b"}
    saved.write_text(json.dumps({
        "version": 1,
        "result": {"provider": "api", "models": models, "benchmark_version": old_suite, "context": old_context},
        "applied": {"profile": profile, "strategy": "balanced", "context": old_context},
    }), encoding="utf-8")
    assert store.load_benchmark()["result"]["stale"]
    assert store.applied_profile() == profile
    assert store.save_benchmark({"provider": "api", "models": ["api:c"]})
    assert store.applied_profile() == profile
    cfg["api_key"] = "another-provider"
    assert store.applied_profile() == {}


def test_new_profiles_bound_to_actual_model_protocol_and_ollama_host(monkeypatch):
    from translation.benchmark import store

    cfg = {"model_protocols": {"one": "messages"}}
    monkeypatch.setattr(store, "third_party_api_config", lambda: dict(cfg))
    first = store._context_hash("api", ["api:one"])
    cfg["model_protocols"]["unrelated"] = "responses"
    assert store._context_hash("api", ["api:one"]) == first
    cfg["model_protocols"]["one"] = "responses"
    assert store._context_hash("api", ["api:one"]) != first
    monkeypatch.setattr(store, "ollama_host", lambda: "http://localhost:11434")
    local = store._context_hash("ollama", ["ollama:one"])
    monkeypatch.setattr(store, "ollama_host", lambda: "http://localhost:11444")
    assert store._context_hash("ollama", ["ollama:one"]) != local


def test_applying_a_profile_does_not_double_the_batch_size(monkeypatch):
    from app.services import runtime_profiles

    profile = {"primary_model": "api:one", "fast_model": "api:two", "quality_model": "api:one",
               "sensitive_model": "api:two", "sensitive_fallback_model": "api:one"}
    monkeypatch.setattr("translation.benchmark.store.applied_profile", lambda: profile)
    monkeypatch.setattr(runtime_profiles, "third_party_api_config", lambda: {"models": ["one", "two"]})
    monkeypatch.setattr(runtime_profiles, "disabled_models", lambda *_: [])
    model, cfg, _ = runtime_profiles.resolve_execution_profile("quality_first", None)
    assert model == "api:one"
    assert cfg["json_batch_size"] == 20 and cfg["max_batch_chars"] == 1600
    assert cfg["api_concurrency"] <= 4 and cfg["api_model_routing_enabled"]


def test_efficiency_uses_lower_token_density_when_throughput_is_comparable():
    common = {"protocol": "responses", "qualified": True, "quality_score": 91, "nsfw_supported": False}
    result = scoring.recommend_profiles([
        dict(common, model="api:fast", accepted_per_minute=100, tokens_per_10k=40000),
        dict(common, model="api:cheap", accepted_per_minute=97, tokens_per_10k=20000),
        dict(common, model="api:slow", accepted_per_minute=60, tokens_per_10k=5000),
    ])
    assert result["efficiency_model"] == "api:cheap"
    assert "nsfw" not in result["profiles"]
