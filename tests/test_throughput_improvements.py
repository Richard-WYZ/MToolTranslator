"""Offline checks for MTool batch cost, recovery and edit safety."""
from __future__ import annotations

import json

import pytest

from translation import checkpoint
from translation.batching import (
    BatchJob,
    BatchTranslationError,
    ModelAdmissionPolicy,
    build_batch_payload,
    parse_batch_response,
    resolve_json_batch_protocol_for_items,
    run_concurrent_batches,
    run_dynamic_batches,
    translate_candidate_batch_raw,
    translate_candidates_with_split,
)
from translation.runtime import TranslationInterrupted
from translation.terminology import Glossary, backfill_confirmed_terms_to_outputs
from translation.workflow import pipeline as pipeline_module
from translation.workflow.pipeline import TranslationPipeline


@pytest.mark.parametrize("protocol", ["json", "line"])
def test_fixed_protocol_skips_duplicate_full_file_scan(protocol):
    def unexpected(*args):
        pytest.fail("fixed protocols need no classification pass")

    assert resolve_json_batch_protocol_for_items(
        protocol, translated_items=[("読む", "")], mtool=True, completed={},
        source_text=unexpected, is_completed_entry=unexpected,
        deterministic_translation=unexpected, looks_like_short_label=unexpected,
    ) == protocol


def test_compact_payload_removes_only_json_whitespace():
    item = {"i": 0, "text": " まだ 待つ ", "contexts": [{"text": "元 の文", "line": 1}]}
    payload = build_batch_payload([item], compact=True)
    assert payload == '{"contexts":[[0,"元 の文"]],"items":[[0," まだ 待つ ",[],{"context_refs":[[0,1]]}]]}'


@pytest.mark.parametrize("reply", [
    '[[0,"甲"],[2,"丙"]]', '[[0,"甲"],[1," "],[2,"丙"]]', '[[0,"甲"],[1,null],[2,"丙"]]',
])
def test_missing_or_empty_json_ids_keep_aligned_results(reply):
    with pytest.raises(BatchTranslationError) as raised:
        parse_batch_response(reply, {0, 1, 2})
    assert raised.value.partial_results == {0: "甲", 2: "丙"}
    assert raised.value.retry_indexes == {1}


@pytest.mark.parametrize("reply", [
    '[[0,"甲"],[0,"乙"]]', '[[true,"甲"]]', '[[0,"甲"],[9,"外"]]',
    '{"items":[{"i":0,"index":1,"t":"乙"}]}',
    '{"contexts":[[0,"只读上下文"]],"items":',
    '{"items":[{"metadata":[[0,"元数据"]]},[1,"',
])
def test_ambiguous_ids_are_not_salvaged(reply):
    with pytest.raises(BatchTranslationError) as raised:
        parse_batch_response(reply, {0, 1})
    assert raised.value.partial_results == {}


def test_partial_response_with_markdown_keeps_only_whole_records():
    with pytest.raises(BatchTranslationError) as raised:
        parse_batch_response('```json\n{"items":[{"i":0,"t":"甲"},{"i":1,"t":"', {0, 1})
    assert raised.value.partial_results == {0: "甲"}
    assert raised.value.retry_indexes == {1}


def test_truncated_response_stops_recovery_at_the_first_unknown_id():
    with pytest.raises(BatchTranslationError) as failure:
        parse_batch_response('[[0,"甲"],[9,"错位"],[1,"不可信"],[2,"', {0, 1, 2})
    assert failure.value.partial_results == {0: "甲"}
    assert failure.value.retry_indexes == {1, 2}


def test_complete_unique_ids_survive_a_missing_outer_closing_delimiter():
    assert parse_batch_response('[[0,"甲"],[1,"乙"]', {0, 1}) == {0: "甲", 1: "乙"}
    with pytest.raises(BatchTranslationError):
        parse_batch_response('[[0,"甲"],[1,"乙"]][[0,"丙"]]', {0, 1})
    with pytest.raises(BatchTranslationError):
        parse_batch_response('[[0,"甲"],[1,"乙"],[2,"越界"]', {0, 1})


def test_distinct_repair_instructions_cannot_share_a_template():
    rows = [
        {"i": 0, "text": "同じ", "quality_retry": {"issues": ["untranslated_japanese"]}},
        {"i": 1, "text": "同じ", "quality_retry": {"issues": ["numeric_preservation"]}},
    ]

    def translate(model, payload, *_):
        assert len(json.loads(payload)) == 2
        return '[[0,"相同"],[1,"一样"]]'

    assert translate_candidate_batch_raw(
        "test", rows, translator=translate, options={"compact_json_protocol": True},
    ) == {0: "相同", 1: "一样"}


def test_local_partial_recovery_reindexes_only_missing_templates():
    calls = []

    def translate(_model, payload, *_args):
        items = json.loads(payload)
        calls.append(items)
        return '[[0,"译甲"],[2,"译丙"]]' if len(calls) == 1 else '[[0,"译乙"]]'

    def raw(batch, options, protocol, model):
        return translate_candidate_batch_raw(
            model, batch, translator=translate, options=options, protocol=protocol,
        )

    candidates = [{"idx": i + 5, "text": text} for i, text in enumerate("甲甲乙丙")]
    results = translate_candidates_with_split(
        candidates, batch_options={"compact_json_protocol": True},
        batch_protocol="json", model="ollama:test", translate_raw=raw,
        finish_candidate=lambda item, text: (text, "translated", []),
        fallback_candidate=lambda *_: pytest.fail("unexpected fallback"),
    )
    assert calls == [[[0, "甲"], [1, "乙"], [2, "丙"]], [[0, "乙"]]]
    assert [results[i][0] for i in range(5, 9)] == ["译甲", "译甲", "译乙", "译丙"]


class QuotaExceeded(RuntimeError):
    quota_exhausted = True
    retryable = False


def test_persistent_truncation_subdivides_instead_of_repeating_near_full_batches():
    sizes = []

    def truncated(batch, *_):
        sizes.append(len(batch))
        first = {0: f"译{batch[0]['idx']}"}
        if len(batch) > 1:
            raise BatchTranslationError("truncated", partial_results=first)
        return first

    count = 40
    outputs = translate_candidates_with_split(
        [{"idx": i} for i in range(count)],
        batch_options={}, batch_protocol="json", model="ollama:offline", translate_raw=truncated,
        finish_candidate=lambda candidate, value: (value, "translated", []),
        fallback_candidate=lambda *_: pytest.fail("unexpected fallback"),
    )
    assert [outputs[i][0] for i in range(count)] == [f"译{i}" for i in range(count)]
    assert sum(sizes) <= count * count.bit_length()


def test_quota_failure_never_bisects_or_falls_back_to_cells():
    calls = []

    def fail(*args):
        calls.append(args)
        raise QuotaExceeded("exhausted")

    results = translate_candidates_with_split(
        [{"idx": i, "source": f"元{i}"} for i in range(40)],
        batch_options={}, batch_protocol="json", model="api:test", translate_raw=fail,
        finish_candidate=lambda *_: pytest.fail("unexpected result"),
        fallback_candidate=lambda *_: pytest.fail("unexpected fallback"),
    )
    assert len(calls) == 1 and len(results) == 40
    for i, (text, status, issues) in results.items():
        assert text == f"元{i}" and status == "review_required"
        assert issues[0]["type"] == "api_quota_exhausted"


@pytest.mark.parametrize("dynamic", [False, True])
def test_exhausted_route_is_skipped_only_for_the_current_run(dynamic):
    calls = []

    def translate(job):
        calls.append(job.model)
        if job.model == "blocked":
            raise QuotaExceeded()
        return {0: "完成"}

    def run():
        jobs = [BatchJob(str(i), [], "json", model="blocked") for i in range(10)]
        jobs.append(BatchJob("ok", [], "json", model="working"))
        if dynamic:
            return run_dynamic_batches(jobs, 1, translate, lambda *_: ())
        return list(run_concurrent_batches(jobs, 1, translate))

    for _ in range(2):
        results = run()
        assert len(results) == 11
        assert sum(isinstance(result.error, QuotaExceeded) for result in results) == 10
        assert results[-1].translations == {0: "完成"}
    assert calls == ["blocked", "working"] * 2


def test_waiting_retry_can_be_cancelled_without_more_requests(monkeypatch):
    from translation.batching import scheduler

    calls, waits = [], []
    monkeypatch.setattr(scheduler.time, "sleep", waits.append)

    def check():
        if waits:
            raise InterruptedError("cancelled")

    def translate(job):
        calls.append(job.batch_id)
        raise TimeoutError()

    with pytest.raises(InterruptedError, match="cancelled"):
        list(run_concurrent_batches(
            [BatchJob("job", [], "json")], 1, translate,
            retry_backoff_seconds=[60], check_stop=check,
        ))
    assert calls == ["job"]
    assert sum(waits) <= 0.25


@pytest.mark.parametrize("window,max_chars", [(1, 40000), (4, 5)])
def test_saturated_model_skips_its_queue_and_preserves_global_priority(window, max_chars):
    class CountingPolicy(ModelAdmissionPolicy):
        checks = 0

        def can_submit(self, job):
            self.checks += 1
            return super().can_submit(job)

    policy = CountingPolicy(
        default_initial=window, default_maximum=4, increase_every=1000,
        default_maximum_inflight_chars=max_chars,
    )
    jobs = [BatchJob(str(i), [{"text": "1234"}], "json", model="slow") for i in range(250)]
    jobs.append(BatchJob("fast", [], "json", model="fast"))
    completed = run_dynamic_batches(
        jobs, 4, lambda _: {}, lambda *_: (), admission_policy=policy,
    )
    assert sorted(result.batch_id for result in completed) == sorted(job.batch_id for job in jobs)
    assert policy.checks <= 2 * len(jobs)


def _translate(tmp_path, monkeypatch, translate_once, sources, **overrides):
    path = tmp_path / "game.json"
    path.write_text(json.dumps({text: text for text in sources}, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(pipeline_module, "translate_once", translate_once)
    batch = {
        "enabled": True, "protocol": "json", "compact_json_protocol": True,
        "api_parallel_enabled": True, "api_event_driven_enabled": True,
        "api_model_routing_enabled": False, "api_sensitive_routing_enabled": False,
        "api_concurrency": 2, "api_adaptive_concurrency_enabled": True,
        "api_retry_backoff_seconds": [0], "json_batch_size": 2,
        "name_preflight_enabled": False, **overrides,
    }
    result = TranslationPipeline(
        model="api:single", batch_config_override=batch,
        glossary=Glossary(file_path=str(tmp_path / "glossary.json")),
    ).translate_file(str(path))
    assert list(dict(result)) == sources
    return dict(result), checkpoint.load_progress(str(path))


def test_small_single_model_batches_share_a_request_without_mixing_routes_or_exceeding_budget():
    from translation.batching import pack_api_candidate_batches

    candidates = [
        {"source": "買う", "text": "買う", "short_label": True},
        {"source": "これを買う前に\nよく考えてね。", "text": "これを買う前に\nよく考えてね。", "short_label": False},
    ]

    def pack(limit=256, **options):
        return pack_api_candidate_batches(
            candidates, batch_size=20, max_batch_chars=limit,
            batch_cfg={"api_merge_small_batches": True, **options},
        )

    mixed = pack()
    assert len(mixed) == 1
    assert [item["entry_classification"] for item in mixed[0]] == ["short_label", "multiline"]
    assert len(pack(limit=12)) == len(pack(protocol="line")) == 2
    assert len(pack(api_model_routing_enabled=True)) == len(pack(api_sensitive_routing_enabled=True)) == 2


@pytest.mark.parametrize("mode", ["ok", "short", "invalid", "missing", "shift"])
def test_joint_translation_reuses_only_individually_checked_standalone_lines(tmp_path, monkeypatch, mode):
    first, second = "森の奥にある小さな池で", "青い魚を見つけました。"
    parent = first + "\r\n" + second
    left, right = "在森林深处的小池塘里", "发现了一条蓝色的鱼。"
    calls = []

    def translate(model, payload, **kwargs):
        items = json.loads(payload)
        called = [item[1] for item in items]
        calls.extend(called)
        answers = []
        for i, source, *more in items:
            if source in (first, second):
                answers.append([i, left if source == first else right])
                continue
            if mode == "missing" and len(calls) == 1:
                return "[]"
            expected = left + "__KEEP_0__" + right
            if mode == "short":
                expected = "池__KEEP_0__" + right
            elif mode == "invalid":
                expected = left + "__KEEP_0__" + second
            elif mode == "shift":
                expected = left + right
            answers.append([i, expected])
        return json.dumps(answers, ensure_ascii=False)

    output, entries = _translate(
        tmp_path, monkeypatch, translate, [parent, first, second],
        mtool_aligned_lines_enabled=True, mtool_composition_enabled=True, mtool_neighbor_context_enabled=False,
    )
    assert output[first] == left and output[second] == right
    assert len(entries) == 3
    if mode in ("missing", "ok"):
        assert output[parent] == left + "\r\n" + right
        assert len(calls) == (2 if mode == "missing" else 1)
        assert all(entries[row, 0]["entry_classification"] == "aligned_line" for row in (1, 2))
    elif mode == "short":
        assert calls.count(first) == 1 and second not in calls
    else:
        assert calls.count(first) == calls.count(second) == 1


def test_aligned_lines_require_a_unique_consecutive_group_and_untouched_plain_text():
    from translation.workflow.aligned_lines import defer_aligned_lines

    first, last = "お腹がすいているなら、", "一緒に朝ご飯を食べよう。"
    parent = first + "\n" + last
    third = "となりの店に行こうよ。"

    def plan(keys, *exclude):
        candidates = [
            {"idx": row, "source": key, "protected": key}
            for row, key in enumerate(keys) if row not in exclude
        ]
        return defer_aligned_lines([(key, "") for key in keys], candidates)

    assert not plan([parent, first, last], 1)[1]  # already translated or manually edited
    assert not plan([parent, first, last], 0)[1]
    assert not plan([parent, first, third, last])[1]
    assert not plan([parent, last, first])[1]
    assert not plan([parent, first, last, first + "\n" + third])[1]
    assert not plan([parent, first, last, " " + last])[1]
    numbered = "この街で3つの宝物を"
    kept, groups = plan([numbered + "\n" + last, numbered, last])
    assert [item["idx"] for item in kept] == [0, 1]
    assert [item["idx"] for _, item in groups[0]] == [2]


@pytest.mark.parametrize("repair_result", ["success", "timeout", "bad_json", "still_bad"])
def test_single_model_coalesces_hard_failures_into_one_bounded_repair(tmp_path, monkeypatch, repair_result):
    sources = ["食べる", "走る", "売れる", "食べない"]
    translations = dict(zip(sources, ["吃饭", "奔跑", "能卖", "不吃"]))
    failures = {"食べる", "売れる"}
    calls = []

    def translate(model, payload, **kwargs):
        items = json.loads(payload)
        calls.append((model, items))
        if len(items[0]) > 3:
            if repair_result == "timeout":
                raise TimeoutError()
            if repair_result == "bad_json":
                return "malformed"
            if repair_result == "still_bad":
                return json.dumps([[item[0], "かな"] for item in items])
            return json.dumps([[item[0], translations[item[1]]] for item in items])
        return json.dumps([[i, source if source in failures else translations[source]] for i, source in items])

    out, entries = _translate(tmp_path, monkeypatch, translate, sources)
    assert [model for model, _ in calls] == ["api:single"] * 3
    assert {item[1] for item in calls[-1][1]} == failures
    for row, source in enumerate(sources):
        entry = entries[row, 0]
        failed = source in failures and repair_result != "success"
        assert out[source] == (source if failed else translations[source])
        assert entry["status"] == ("review_required" if failed else "translated")
        assert entry["retry_count"] == int(source in failures)


def test_event_tail_flush_after_a_truncated_batch(tmp_path, monkeypatch):
    calls = []
    sources = ["食べる", "走る", "売れる"]

    def translate(model, payload, **kwargs):
        calls.append(json.loads(payload))
        return ['[[0,"吃饭"],[1,"奔跑"],[2,"', '[[0,"売れる"]]', '[[0,"能卖"]]'][len(calls) - 1]

    out, entries = _translate(tmp_path, monkeypatch, translate, sources, json_batch_size=3)
    assert list(out.values()) == ["吃饭", "奔跑", "能卖"]
    assert [len(items) for items in calls] == [3, 1, 1]
    assert calls[1] == [[0, "売れる"]]
    assert [entries[i, 0]["retry_count"] for i in range(3)] == [0, 0, 2]


def test_unparseable_json_does_not_trigger_per_cell_api_requests(tmp_path, monkeypatch):
    calls = []
    sources = ["食べる", "走る", "売れる", "食べない"]

    def translate(model, payload, **kwargs):
        calls.append(json.loads(payload))
        return "invalid"

    out, entries = _translate(tmp_path, monkeypatch, translate, sources, json_batch_size=40)
    assert list(out.values()) == sources
    assert [len(items) for items in calls] == [4, 2, 2]
    for row in range(4):
        entry = entries[row, 0]
        assert entry["retry_count"] == 1
        assert entry["status"] == "review_required"
        assert entry["issues"][0]["type"] == "api_batch_response_error"


@pytest.mark.parametrize("protocol", ["json", "line"])
def test_invalid_single_response_has_one_scheduled_json_retry(tmp_path, monkeypatch, protocol):
    calls = []

    def translate(model, payload, **kwargs):
        calls.append(payload)
        return "invalid"

    out, entries = _translate(tmp_path, monkeypatch, translate, ["走る"], protocol=protocol)
    assert len(calls) == 2
    assert json.loads(calls[1]) == [[0, "走る"]]
    if protocol == "line":
        assert calls[0] == "0\t走る"
    assert out["走る"] == "走る"
    assert entries[0, 0]["retry_count"] == 1
    assert entries[0, 0]["issues"][0]["type"] == "api_batch_response_error"


def test_quota_blocked_repairs_do_not_increment_attempts(tmp_path, monkeypatch):
    calls = []

    def translate(model, payload, **kwargs):
        calls.append(payload)
        if len(calls) == 1:
            return '[[0,"食べる"],[1,"奔跑"]]'
        raise QuotaExceeded()

    with pytest.raises(TranslationInterrupted, match="额度"):
        _translate(
            tmp_path, monkeypatch, translate, ["食べる", "走る", "売れる", "食べない"],
            api_default_inflight_chars_max=1,
        )
    path = str(tmp_path / "game.json")
    entries = checkpoint.load_progress(path)
    assert len(calls) == 2
    assert entries[0, 0]["retry_count"] == 0
    assert entries[0, 0]["status"] == "review_required"
    assert (2, 0) not in entries and (3, 0) not in entries
    assert checkpoint.load_checkpoint(path)["stats"]["pending"] == 2


def test_configuration_errors_fail_fast_for_both_transports(monkeypatch):
    import requests
    from translation.models import api_client, ollama_client
    from translation.models.transport import ModelConfigurationError

    calls = []

    def missing(*args, **kwargs):
        calls.append(args[0])
        response = requests.Response()
        response.status_code = 404
        return response

    monkeypatch.setattr(ollama_client, "transport_request", missing)
    monkeypatch.setattr(ollama_client, "_host", lambda: "http://test.invalid")
    with pytest.raises(ModelConfigurationError, match="模型不存在"):
        ollama_client.translate("absent", "テスト")
    assert calls == ["ollama"]
    monkeypatch.setattr(api_client, "_api_config", lambda: {"base_url": "https://test.invalid"})
    monkeypatch.setattr(api_client, "_api_key", lambda _: "")
    with pytest.raises(ModelConfigurationError, match="API key"):
        api_client.translate("absent", "テスト")


@pytest.mark.parametrize("status", [401, 402, 429, 503])
def test_legacy_protocol_selection_leaves_transport_retries_to_scheduler(monkeypatch, status):
    from translation.models import api_client

    calls = []

    class Failure(Exception):
        status_code = status

    def fail(*args, **kwargs):
        calls.append(args[0])
        raise Failure()

    monkeypatch.setattr(api_client, "_api_config", lambda: {
        "api_key": "test", "base_url": "https://test.invalid", "style": "opencode_go",
        "protocol_mode": "legacy",
    })
    monkeypatch.setattr(api_client, "_stored_thinking_mode", lambda _: "")
    monkeypatch.setattr(api_client, "_translate_with_protocol", fail)
    with pytest.raises(Failure):
        api_client.translate_once("test", "テスト")
    assert len(calls) == 1


@pytest.mark.parametrize("enabled", [False, True])
def test_resume_protects_manual_edits_even_when_model_changes(tmp_path, monkeypatch, enabled):
    path = str(tmp_path / "game.json")
    edits = [
        ("セーブ", "写入存档", "accept"),
        ("ロード", "载入存档", "draft"),
        ("食べる", "食べる", "preserve"),
        ("セーブ\nロード", "存盘\n继续", "accept"),
    ]
    for row, (source, target, action) in enumerate(edits):
        checkpoint.save_progress(
            path, row, 0, source, target, status="preserved" if action == "preserve" else "translated",
            manual_review={"source": source, "translation": target, "action": action},
        )
    out, entries = _translate(
        tmp_path, monkeypatch, lambda *_a, **_kw: pytest.fail("unexpected request"),
        [source for source, _, _ in edits], enabled=enabled,
    )
    assert list(out.values()) == [target for _, target, _ in edits]
    assert all(entries[i, 0]["manual_review"]["action"] == edit[2] for i, edit in enumerate(edits))
    assert backfill_confirmed_terms_to_outputs(
        path, [{"source": "セーブ", "target": "保存", "aliases": ["写入存档"]}],
    ) == 0


def test_local_resource_only_translation_uses_bounded_journal_batches(tmp_path, monkeypatch):
    source = tmp_path / "resources.json"
    items = {f"EV{i:04}": "" for i in range(2105)}
    source.write_text(json.dumps(items), encoding="utf-8")
    chunks = []
    save_many = checkpoint.save_progress_many

    def record(path, rows):
        if rows:
            chunks.append(len(rows))
        save_many(path, rows)

    def unexpected(*args, **kwargs):
        pytest.fail("resource labels require neither inference nor per-row checkpoint rewrites")

    monkeypatch.setattr(checkpoint, "save_progress", unexpected)
    monkeypatch.setattr(checkpoint, "save_progress_many", record)
    pipeline = TranslationPipeline(
        model="ollama:offline", glossary=Glossary(file_path=str(tmp_path / "terms.json")),
        batch_config_override={"enabled": True, "api_parallel_enabled": False, "name_preflight_enabled": False},
    )
    monkeypatch.setattr(pipeline, "_batch_translate_call", unexpected)
    output = pipeline.translate_file(str(source))
    assert output == [(key, key) for key in items]
    assert chunks == [1000, 1000, 105]
    stored = checkpoint.load_checkpoint(str(source))
    assert stored["stats"]["completed"] == len(items)
    assert stored["token_usage"] == pipeline.token_usage()
