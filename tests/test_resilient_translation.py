"""Offline end-to-end checks for interrupted translations and live review edits."""
from __future__ import annotations

import json
import threading
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

import pytest

from translation import checkpoint, usage
from translation.context import TranslationRequest
from translation.review import build_review_summary, write_review_report
from translation.runtime import TranslationInterrupted, TranslationRuntime, preview_translation
from translation.workflow import pipeline as pipeline_module
from translation.workflow.pipeline import TranslationCancelled


WORDS = {"食べる": "吃饭", "走る": "奔跑", "売れる": "能卖", "食べない": "不吃"}


def _options(**overrides):
    return {
        "enabled": True, "protocol": "json", "compact_json_protocol": True,
        "api_parallel_enabled": True, "api_event_driven_enabled": True,
        "api_model_routing_enabled": False, "api_sensitive_routing_enabled": False,
        "api_concurrency": 1, "api_max_retries": 0, "json_batch_size": 1,
        "name_preflight_enabled": False, "mtool_neighbor_context_enabled": False,
        **overrides,
    }


def _game(tmp_path, words=WORDS):
    source = tmp_path / "game.json"
    source.write_text(json.dumps(dict.fromkeys(words, ""), ensure_ascii=False), encoding="utf-8")
    return str(source), tmp_path / "output.json"


def _runtime(source, output, model="api:light", **options):
    return TranslationRuntime(TranslationRequest(
        file_path=source, output_path=str(output), model=model,
        batch_config_override=_options(**options),
    ))


def _run(runtime, callback=None):
    return runtime.translate_file(progress_callback=callback, translate_columns=[1])


def _respond(_model, text, **kwargs):
    return json.dumps([[item[0], WORDS[item[1]]] for item in json.loads(text)])


def _edit_record(action="accept"):
    text = "食べる" if action == "preserve" else "我改的译文"
    return {
        "row": 0, "col": 0, "original": "食べる", "translated": text,
        "status": {"draft": "translated_needs_review", "preserve": "preserved"}.get(action, "translated"),
        "manual_review": {"source": "食べる", "translation": text, "action": action},
    }


@pytest.mark.parametrize("action", ["accept", "draft", "preserve"])
@pytest.mark.parametrize("concurrency", [1, 2])
def test_hand_edit_wins_while_model_is_sending(tmp_path, monkeypatch, action, concurrency):
    source, output = _game(tmp_path, ["食べる"])
    runtime = _runtime(source, output, api_concurrency=concurrency)
    sending = threading.Event()
    release = threading.Event()

    def hold(*args, **kwargs):
        sending.set()
        assert release.wait(10)
        return _respond(*args, **kwargs)

    monkeypatch.setattr(pipeline_module, "translate_once", hold)
    edit = _edit_record(action)
    with ThreadPoolExecutor(1) as executor:
        future = executor.submit(_run, runtime)
        try:
            assert sending.wait(10)
            runtime.flush_writer()
            checkpoint.commit_progress_batch(source, [edit], write_output=lambda: output.write_text(
                json.dumps({"食べる": edit["translated"]}), encoding="utf-8",
            ))
            runtime.update_output_cell(0, 0, edit["translated"])
        finally:
            release.set()
        result = future.result(timeout=10)
    assert result.items[0][1] == edit["translated"]
    assert json.loads(output.read_text(encoding="utf-8"))["食べる"] == edit["translated"]
    assert checkpoint.get_entry(source, 0, 0)["manual_review"] == edit["manual_review"]


def test_hand_edit_wins_after_result_buffered_and_failed_edit_does_not_stick(tmp_path, monkeypatch):
    source, output = _game(tmp_path, ["食べる", "走る"])
    runtime = _runtime(source, output, api_concurrency=2, json_batch_size=2)
    monkeypatch.setattr(pipeline_module, "translate_once", _respond)
    original_save = checkpoint.save_progress_many
    edited = False

    def save(path, records):
        nonlocal edited
        if records and not edited:
            edited = True
            checkpoint.commit_progress_batch(path, [_edit_record()])
            other = {"row": 1, "col": 0, "original": "走る", "translated": "快跑",
                     "manual_review": {"source": "走る", "translation": "快跑", "action": "accept"}}
            with pytest.raises(OSError, match="full"):
                checkpoint.commit_progress_batch(
                    path, [other], write_output=lambda: (_ for _ in ()).throw(OSError("disk full")),
                )
        original_save(path, records)

    monkeypatch.setattr(checkpoint, "save_progress_many", save)
    _run(runtime)
    assert edited
    assert json.loads(output.read_text(encoding="utf-8")) == {"食べる": "我改的译文", "走る": "奔跑"}
    assert checkpoint.get_entry(source, 0, 0)["manual_review"]["action"] == "accept"
    assert "manual_review" not in checkpoint.get_entry(source, 1, 0)


@pytest.mark.parametrize(("status", "reason"), [(401, "authentication"), (402, "quota_exhausted"),
                                               (403, "region_restricted"), (404, "model_not_found"),
                                               (503, "service_unavailable")])
@pytest.mark.parametrize("parallel", [False, True])
def test_service_failure_pauses_without_mass_failures_and_resumes(tmp_path, monkeypatch, status, reason, parallel):
    source, output = _game(tmp_path)
    calls = []

    class Failure(OSError):
        status_code = status
        response_body = "unsupported_country_region_territory" if status == 403 else ""

    def fail(model, text, **kwargs):
        calls.append(json.loads(text)[0][1])
        if len(calls) == 2:
            raise Failure("secret response")
        return _respond(model, text, **kwargs)

    options = {"api_concurrency": 2 if parallel else 1, "api_adaptive_concurrency_enabled": True,
               "api_default_inflight_chars_max": 1}
    monkeypatch.setattr(pipeline_module, "translate_once", fail)
    with pytest.raises(TranslationInterrupted) as failure:
        _run(_runtime(source, output, **options))
    assert failure.value.reason_code == reason
    data = checkpoint.load_checkpoint(source)
    assert "secret response" not in repr(data)
    assert data["interruption"]["reason_code"] == reason
    assert data["stats"]["completed"] == 1 and data["stats"]["pending"] == 3
    assert data["stats"]["failed"] == 0 and len(calls) == 2
    assert build_review_summary(source).pending == 3
    report = json.loads(Path(write_review_report(source, str(output))).read_text(encoding="utf-8"))
    assert not report["items"] and report["summary"]["pending"] == 3
    assert report["artifact_validation"]["skipped_pending_rows"] == 3
    assert preview_translation(source, "api:light", _options(**options))["model_bound"] == 3
    result = _run(_runtime(source, output, **options))
    assert dict(result.items) == WORDS
    assert len(calls) == 5 and calls.count("食べる") == 1
    assert "interruption" not in checkpoint.load_checkpoint(source)


def test_drain_slow_successful_request_when_sibling_exhausts_quota(tmp_path, monkeypatch):
    from translation.batching.interruption import interrupted

    source, output = _game(tmp_path)
    both = threading.Barrier(2)
    calls = []

    def fail(model, text, **kwargs):
        key = json.loads(text)[0][1]
        calls.append(key)
        both.wait(5)
        if key == "走る":
            failure = RuntimeError("no quota")
            failure.quota_exhausted = True
            raise failure
        from time import monotonic, sleep
        deadline = monotonic() + 3
        while not interrupted() and monotonic() < deadline:
            sleep(0.005)
        assert interrupted()
        return _respond(model, text)

    monkeypatch.setattr(pipeline_module, "translate_once", fail)
    with pytest.raises(TranslationInterrupted, match="额度"):
        _run(_runtime(source, output, api_concurrency=2))
    assert len(calls) == 2 and checkpoint.get_entry(source, 0, 0)["translated"] == "吃饭"
    assert checkpoint.load_checkpoint(source)["stats"]["pending"] == 3


@pytest.mark.parametrize("model", ["api:light", "ollama:light"])
def test_budget_pause_still_keeps_the_completed_subset(tmp_path, monkeypatch, model):
    source, output = _game(tmp_path)
    sent = []

    def budgeted(provider, text, **kwargs):
        with usage.inference(provider, "light", {"text": text}) as receipt:
            sent.append(text)
            receipt({"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13})
            return _respond(provider, text)

    monkeypatch.setattr(pipeline_module, "translate_once", budgeted)
    with pytest.raises(TranslationInterrupted) as caught:
        _run(_runtime(source, output, model, usage_budget={"max_requests": 1}))
    assert caught.value.reason_code == "budget_exceeded" and len(sent) == 1
    cp = checkpoint.load_checkpoint(source)
    assert cp["stats"]["pending"] == 3 and cp["token_usage"]["budget"]["blocked"]
    _run(_runtime(source, output, model))
    assert len(sent) == 4 and json.loads(output.read_text(encoding="utf-8")) == WORDS
    after = checkpoint.load_checkpoint(source)
    assert after["token_usage"]["total_tokens"] == 39
    assert after["usage_totals"]["total_tokens"] == 52 and after["usage_totals"]["request_calls"] == 4
    _run(_runtime(source, output, model))
    final = checkpoint.load_checkpoint(source)
    assert final["token_usage"]["total_tokens"] == 0
    assert final["usage_totals"] == after["usage_totals"]


def test_incremental_remaining_keeps_imported_values_and_rebinds_for_auto(tmp_path, monkeypatch):
    source, output = _game(tmp_path)
    records = [
        _edit_record("draft"),
        {"original": "走る", "translated": "冲刺", "status": "translated"},
        {"original": "売れる", "translated": "", "status": "review_required", "pending_retranslation": True},
        {"original": "食べない", "translated": "不进食", "status": "translated_needs_review"},
    ]
    refs = {"2": ["売った", "已售出"]}
    checkpoint.initialize_import(
        source, records, model="incremental", previous_rows=refs, write_output=lambda: None,
    )
    preview = preview_translation(source, "api:light", _options(), resume_mode="remaining")
    assert preview == dict(total=4, manual=1, reusable=3, pending=1, model_bound=1, retranslate=0, local=0)
    sent = []

    def translate(model, text, **kwargs):
        sent.append(json.loads(text)[0][1])
        return _respond(model, text)

    monkeypatch.setattr(pipeline_module, "translate_once", translate)
    result = _run(_runtime(source, output, resume_mode="remaining"))
    assert list(dict(result.items).values()) == ["我改的译文", "冲刺", "能卖", "不进食"]
    assert preview_translation(source, "api:light", _options())["model_bound"] == 0
    _run(_runtime(source, output))
    assert sent == ["売れる"]
    assert checkpoint.load_checkpoint(source)["previous_rows"] == refs


def test_cancelled_retranslation_retains_previous_values_and_resumes_only_unfinished(tmp_path, monkeypatch):
    source, output = _game(tmp_path)
    monkeypatch.setattr(pipeline_module, "translate_once", _respond)
    _run(_runtime(source, output))
    assert preview_translation(source, "api:other", _options())["retranslate"] == 4
    second = _runtime(source, output, "api:other", resume_mode="retranslate")
    sent = []

    def change(model, text, **kwargs):
        key = json.loads(text)[0][1]
        sent.append(key)
        if len(sent) == 1:
            second.cancel()
        return json.dumps([[0, "新" + WORDS[key]]])

    monkeypatch.setattr(pipeline_module, "translate_once", change)
    with pytest.raises(TranslationCancelled):
        _run(second)
    after = checkpoint.load_checkpoint(source)
    assert after["stats"]["pending"] == 3
    assert not checkpoint.is_translated(source, 1, 0)
    assert json.loads(output.read_text(encoding="utf-8")) == {**WORDS, "食べる": "新吃饭"}
    assert preview_translation(source, "api:other", _options())["model_bound"] == 3
    result = _run(_runtime(source, output, "api:other"))
    assert sent == list(WORDS)
    assert dict(result.items) == {k: "新" + v for k, v in WORDS.items()}


def test_failed_retranslation_does_not_displace_good_text(tmp_path, monkeypatch):
    source, output = _game(tmp_path, ["食べる"])
    monkeypatch.setattr(pipeline_module, "translate_once", _respond)
    _run(_runtime(source, output))
    monkeypatch.setattr(pipeline_module, "translate_once", lambda *_a, **_k: '[[0,"かな"]]')
    result = _run(_runtime(source, output, resume_mode="retranslate"))
    entry = checkpoint.get_entry(source, 0, 0)
    assert dict(result.items)["食べる"] == entry["translated"] == "吃饭"
    assert entry["status"] == "review_required" and entry["retained_previous"]
    assert any(issue["type"] == "retranslation_failed" for issue in entry["issues"])
    assert result.review_summary["review_required"] == 1


def test_unrelated_catalog_and_concurrency_never_change_the_reuse_decision(tmp_path, monkeypatch):
    from translation.models import router

    source, output = _game(tmp_path)
    config = {"model_protocols": {"light": "responses", "other": "chat"},
              "model_endpoints": {"light": ["responses"], "other": ["chat"]}}
    monkeypatch.setattr(router, "third_party_api_config", lambda: config)
    monkeypatch.setattr(pipeline_module, "translate_once", _respond)
    _run(_runtime(source, output, api_adaptive_default_maximum=2))
    config["model_endpoints"]["new-model"] = ["responses"]
    config["model_protocols"]["other"] = "messages"
    tuned = _options(api_concurrency=8, api_adaptive_default_maximum=8)
    assert preview_translation(source, "api:light", tuned)["reusable"] == len(WORDS)
    monkeypatch.setattr(pipeline_module, "translate_once", lambda *_a, **_k: pytest.fail("unexpected call"))
    _run(_runtime(source, output, **tuned))
    assert checkpoint.load_checkpoint(source)["scheduling"]["api_concurrency"] == 8
    config["model_protocols"]["light"] = "messages"
    assert preview_translation(source, "api:light", tuned)["retranslate"] == len(WORDS)


def test_inherited_labels_and_independent_parent_skip_name_check_and_model(tmp_path, monkeypatch):
    from translation.workflow import json_flow

    originals = ["はい", "いいえ", "はい\nいいえ"]
    source, output = _game(tmp_path, originals)
    targets = ["确定", "取消", "继续\n返回"]
    records = [
        {"original": src, "translated": target, "status": "translated"}
        for src, target in zip(originals, targets)
    ]
    checkpoint.initialize_import(source, records, model="incremental", write_output=lambda: None)
    before = checkpoint.load_checkpoint(source, share_model_configuration=True)
    analysis = {}
    options = _options(api_model_routing_enabled=True, api_quality_model="api:check",
                       name_preflight_enabled=True, resume_mode="remaining")
    preview = preview_translation(source, "api:light", options, checkpoint_data=before, analysis=analysis)
    assert preview["reusable"] == 3 and preview["model_bound"] == 0
    assert analysis == {"total_items": 3, "nonempty": 3, "classes": {"reusable": 3}}
    assert before["model"] == "incremental" and "adopted_translation" not in before["entries"]["0_0"]

    def unexpected(*_args, **_kwargs):
        pytest.fail("reusing confirmed text must not start a new paid request")

    monkeypatch.setattr(json_flow, "run_name_preflight", unexpected)
    monkeypatch.setattr(pipeline_module, "translate_once", unexpected)
    for mode in ("remaining", "auto"):
        options["resume_mode"] = mode
        result = _run(_runtime(source, output, **options))
        assert list(dict(result.items).values()) == targets


def test_explicit_profile_never_dispatches_unselected_models(monkeypatch):
    from translation.models import router
    from translation.models.transport import ModelConfigurationError

    sent = []
    monkeypatch.setattr(router.api_client, "translate_once",
                        lambda model, *_a, **_k: sent.append(model) or "翻译")
    options = _options(api_quality_model="api:extra", api_sensitive_model="api:extra")
    with router.selected_profile("ollama:local", options):
        for sending in (router.translate, router.translate_once):
            with pytest.raises(ModelConfigurationError, match="未启用"):
                sending("api:extra", "食べる")
    assert not sent
    with router.selected_profile("api:light", {**options, "api_model_routing_enabled": True}):
        assert router.translate_once("api:extra", "走る") == "翻译"
    assert sent == ["extra"]


def test_delivery_failure_after_partial_response_keeps_all_good_rows(tmp_path, monkeypatch):
    source, output = _game(tmp_path)
    calls = []

    def translate(model, text, **kwargs):
        calls.append(text)
        if len(calls) == 1:
            return '[[0,"吃饭"],[1,"奔跑"],[2,'
        raise ConnectionError("unavailable")

    monkeypatch.setattr(pipeline_module, "translate_once", translate)
    with pytest.raises(TranslationInterrupted, match="暂时不可用"):
        _run(_runtime(source, output, json_batch_size=4))
    assert len(calls) == 2
    assert json.loads(output.read_text(encoding="utf-8")) == {
        "食べる": "吃饭", "走る": "奔跑", "売れる": "", "食べない": "",
    }
    assert checkpoint.load_checkpoint(source)["stats"]["pending"] == 2


def test_legacy_transport_failure_retries_but_tuning_does_not_rebill_successes(tmp_path, monkeypatch):
    source, output = _game(tmp_path)
    monkeypatch.setattr(pipeline_module, "translate_once", _respond)
    _run(_runtime(source, output))
    data = checkpoint.load_checkpoint(source, share_model_configuration=True)
    data["model_configuration"]["batch_translation"]["api_adaptive_default_maximum"] = 1
    data["model_configuration"]["model_endpoints"]["other"] = ["responses"]
    data["entries"]["2_0"].update(
        status="review_required", translated="売れる", issues=[{"type": "api_quota_exhausted"}],
    )
    data["token_usage"] = {"total_tokens": 100}
    data.pop("usage_before_run")
    data.pop("usage_totals")
    checkpoint.save_checkpoint(source, data)
    assert preview_translation(source, "api:light", _options())["model_bound"] == 1
    sent = []

    def repair(model, text, **kwargs):
        sent.append(json.loads(text)[0][1])
        usage.record("api", model, {"total_tokens": 20})
        return _respond(model, text)

    monkeypatch.setattr(pipeline_module, "translate_once", repair)
    _run(_runtime(source, output))
    assert sent == ["売れる"]
    assert checkpoint.load_checkpoint(source)["usage_totals"]["total_tokens"] == 120


def test_partial_report_omits_pending_review_rows_and_survives_a_failed_write(tmp_path, monkeypatch):
    from translation.review import report as reporting

    source, output = _game(tmp_path, ["食べる", "走る"])
    records = [
        {"original": "食べる", "translated": "食べる", "status": "review_required"},
        {"original": "走る", "translated": "", "status": "review_required", "pending_retranslation": True},
    ]
    checkpoint.initialize_import(source, records, model="incremental", write_output=lambda: output.write_text(
        json.dumps({"食べる": "食べる", "走る": ""}), encoding="utf-8",
    ))
    report_path = Path(write_review_report(source, str(output)))
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["summary"]["pending"] == 1
    assert report["summary"]["review_queue_size"] == report["summary"]["raw_review_queue_size"] == 1
    assert [item["row"] for item in report["items"]] == [0]
    before = report_path.read_bytes()

    def fail(*_args):
        raise OSError("full disk")

    monkeypatch.setattr(reporting.os, "replace", fail)
    with pytest.raises(OSError, match="full disk"):
        write_review_report(source, str(output))
    assert before == report_path.read_bytes()
    assert not list(tmp_path.glob(".review-*.tmp"))
