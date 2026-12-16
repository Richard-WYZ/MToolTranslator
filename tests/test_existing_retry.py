"""Regression coverage for the short path from an existing export to a reviewed file."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.routes import ai_review, files, review
from app.services import ai_review_tasks as tasks
from app.services.existing_translations import import_for_review
from app.services.files import preview_mtool_json, save_mtool_upload, translated_path
from app.services.review import load_review_context, matching_review_rows, save_review_edits
from translation import checkpoint
from translation.input import load_json_items
from translation.protection.layout import restore_message_field
from translation.review import ai
from translation.review.retry import retry_candidates


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setattr(checkpoint, "CHECKPOINT_DIR", str(tmp_path / "cp"))
    monkeypatch.setattr(tasks, "available_models", lambda: [
        {"name": "api:light"}, {"name": "api:disabled", "enabled": False},
    ])
    items = {
        "今日はいい天気ですね。": "今日はいい天気ですね。",
        "雨が降っています。": "",
        r"\C[2]道具\C[0]": "道具",
        "本を見つけた。": "找到了书。",
        "表示テキスト = \"おはよう！\"": "显示文本 = \"早上好！\"",
        "道具を2個手に入れた。": "获得了3件物品。",
        "EV001": "EV001",
        "またね。\r\n元気でね！": "再见。\r\n保重！",
    }
    raw = json.dumps(items, ensure_ascii=False).encode("utf-8-sig")
    result = save_mtool_upload(tmp_path, "ManualTransFile.json", raw)
    return tmp_path, result["session_id"], result["saved_path"], items


def create_client(root, registry):
    app = FastAPI()
    app.include_router(files.create_router(
        upload_dir=root, tasks={}, ai_review_tasks=registry, get_task_for_file=lambda _: None,
    ))
    app.include_router(review.create_router(tasks={}, ai_review_tasks=registry))
    app.include_router(ai_review.create_router(translation_tasks={}, ai_review_tasks=registry))
    return TestClient(app)


def import_project(project):
    root, session, path, _ = project
    import_for_review(root, session, path)
    return path


def outputs(path):
    return dict(load_json_items(translated_path(path)))


def start_retry(path, translator, rows=None, registry=None):
    task = tasks.start_ai_review_task(
        registry if registry is not None else {}, file_path=path,
        scope="required" if rows is None else "selected", rows=rows, filter_name="required",
        review_model="api:light", verifier_model=None, sensitive_model=None,
        auto_apply=True, auto_retry=False, quick_retry=True, translator=translator,
    )
    task._thread.join(timeout=5)
    assert not task._thread.is_alive()
    return task


def test_import_existing_offline_preserves_every_value_and_is_one_time(project, monkeypatch):
    root, session, path, items = project
    raw = Path(path).read_bytes()
    monkeypatch.setattr(tasks, "available_models", lambda: pytest.fail("import queried a provider"))
    assert preview_mtool_json(path, 1)["existing_translations"] == 5
    with create_client(root, {}) as client:
        payload = {"session_id": session, "file_path": path}
        assert client.post("/api/review/import", json={**payload, "session_id": "invalid"}).status_code == 400
        result = client.post("/api/review/import", json=payload)
        assert result.status_code == 200, result.text
        assert result.json()["review_required"] == 4
        assert result.json()["translated_needs_review"] == 1
        assert client.post("/api/review/import", json=payload).status_code == 409
        assert list(outputs(path).items()) == list(items.items())
        assert Path(path).read_bytes() == raw
        assert client.get("/api/export/status", params={"file_path": path}).json()["ready"]
        assert not checkpoint.list_recovery_sessions()
        assert checkpoint.list_translation_sessions()[0]["model"] == "imported"
        ctx = load_review_context(path)
        assert matching_review_rows(ctx, "format") == [2, 4, 5]
        assert matching_review_rows(ctx, "required", "译文为空", "reason") == [1]
        assert matching_review_rows(ctx, "all", "保重", "target") == [7]


def test_import_rejects_unrelated_paths_existing_output_and_invalid_format(project):
    root, session, path, _ = project
    target = Path(translated_path(path))
    target.write_text("{}", encoding="utf-8")
    with pytest.raises(FileExistsError):
        import_for_review(root, session, path)
    assert target.read_text() == "{}"
    with pytest.raises(HTTPException):
        import_for_review(root / "another", session, path)
    before = set(root.iterdir())
    for name, content in (("../file.json", b"{}"), (".lgt-session.json", b"{}"), ("bad.json", b'{"k":42}')):
        with pytest.raises(HTTPException):
            save_mtool_upload(root, name, content)
    assert before == set(root.iterdir())
    fresh = save_mtool_upload(root, "source.json", json.dumps({"何ですか？": "何ですか？"}).encode())
    with pytest.raises(HTTPException):
        import_for_review(root, fresh["session_id"], fresh["saved_path"])


@pytest.mark.parametrize(("source", "current", "expected"), [
    ('表示テキスト = "はじめよう！"', '显示文本 = "开始吧！"', '表示テキスト = "开始吧！"'),
    ('表示テキスト = "はじめよう！', '表示文本 = "开始吧！"', '表示テキスト = "开始吧！'),
    ('表示テキスト = "はじめよう！"', "显示文本 = 开始吧！", None),
    ('表示テキスト = "はじめよう！"', '说明文 = "开始吧！"', None),
    ('表示テキスト = "はじめよう！"', '显示文本 = "开始"吧！"', None),
    ("変数 = 3", "变量 = 3", None),
])
def test_local_field_repairs_are_unambiguous(source, current, expected):
    assert restore_message_field(source, current) == expected


def test_partial_retry_only_applies_valid_results_and_rolls_back_without_touching_edits(project):
    path = import_project(project)
    calls = []

    def fake(model, text, prompt, options):
        calls.append((model, json.loads(text)))
        return json.dumps([[0, "今天天气很好。"], [2, "丢失了控制符"]])

    task = start_retry(path, fake)
    assert task.status == "completed", task.error
    assert len(calls) == 1 and calls[0][0] == "api:light"
    assert len(calls[0][1]) == 3  # field label repair did not hit the model
    assert task.counts["local"] == 1
    assert task.counts["fixed"] == 2 and task.counts["unresolved"] == 2
    assert list(outputs(path).values())[:5] == [
        "今天天气很好。", "", "道具", "找到了书。", '表示テキスト = "早上好！"',
    ]
    save_review_edits(path, [{"row": 0, "text": "今天天气很好。", "action": "accept"}], tasks={}, ai_review_tasks={})
    result = tasks.rollback_ai_review_task(task)
    assert result["restored"] == 1 and result["skipped"] == 1
    assert not task.progress()["can_rollback"] and task.progress()["rolled_back"]
    assert list(outputs(path).values())[0] == "今天天气很好。"
    assert list(outputs(path).values())[4] == '显示文本 = "早上好！"'
    assert not tasks.persisted_ai_review_progress(path)["can_rollback"]


def test_filtered_retry_endpoint_limits_rows_and_rejects_disabled_model(project, monkeypatch):
    path = import_project(project)
    calls = []
    registry = {}

    def fake(model, text, *_args):
        calls.append((model, json.loads(text)))
        return json.dumps([[0, "正在下雨。"]])

    monkeypatch.setattr(ai, "_translate", fake)
    with create_client(project[0], registry) as client:
        payload = {"file_path": path, "scope": "filter", "filter": "all", "model": "api:light",
                   "query": "译文为空", "search_scope": "reason"}
        assert client.post("/api/review/retry", json={**payload, "model": "api:disabled"}).status_code == 400
        assert client.post("/api/review/retry", json=payload).status_code == 409
        estimate = client.post("/api/review/retry/preflight", json=payload).json()
        assert estimate["requires_confirmation"] and not calls
        response = client.post("/api/review/retry", json={
            **payload, "delivery_id": estimate["delivery_id"], "allow_extra": True,
        })
        assert response.status_code == 200, response.text
        task = registry[response.json()["task_id"]]
        task._thread.join(timeout=5)
        assert task.status == "completed", task.error
        assert len(calls) == len(calls[0][1]) == 1
        assert list(outputs(path).values())[1] == "正在下雨。"
        assert [item["row"] for item in task.items] == [1]
        assert task.items[0]["neighbors"] == []


def test_selected_draft_is_not_retried_or_sent_for_ai_confirmation(project):
    path = import_project(project)
    save_review_edits(path, [{"row": 0, "text": "自己的草稿", "action": "draft"}], tasks={}, ai_review_tasks={})
    for quick in (False, True):
        items = tasks.build_ai_review_items(path, scope="selected", rows=[0, 5, 5], quick_retry=quick)
        assert [i["row"] for i in items] == [5]
    assert not tasks.build_ai_review_items(path, scope="filter", filter_name="advisory", quick_retry=True)


def test_failed_start_releases_file_and_failed_output_does_not_publish_retry(project, monkeypatch):
    path = import_project(project)
    registry = {}

    def fail(*args, **kwargs):
        raise OSError("simulated")

    with monkeypatch.context() as patch:
        patch.setattr(tasks, "begin_ai_review_session", fail)
        with pytest.raises(RuntimeError):
            start_retry(path, fail, [4], registry)
        assert not registry
    original = outputs(path)
    monkeypatch.setattr(ai, "_atomic_write_json_items", fail)
    task = start_retry(path, fail, [4])
    assert task.status == "error"
    assert outputs(path) == original
    assert checkpoint.load_checkpoint(path)["entries"]["4_0"]["translated"] == list(original.values())[4]


def test_retry_saves_partial_batches_and_resumes_without_repeating_successes(monkeypatch):
    from translation.review import retry

    calls = []
    saved = []

    def fake(batch, *_):
        row = batch[0]["row"]
        calls.append(row)
        if row == 1 and len(calls) == 2:
            raise RuntimeError("offline")
        return {row: {"decision": "revise"}}

    monkeypatch.setattr(retry, "local_repair", lambda _: None)
    monkeypatch.setattr(retry, "_retry_batch", fake)
    args = dict(
        items=[{"row": i} for i in range(3)], model="ollama:local", translator=None, check_cancelled=lambda: None,
        restore=None, validate=None, make_batches=lambda items, **_: [[item] for item in items],
        progress=lambda _: None, save=lambda results, complete: saved.append((dict(results), complete)),
    )
    with pytest.raises(RuntimeError):
        retry_candidates(**args, previous={})
    assert saved == [({0: {"decision": "revise"}}, False)]
    result = retry_candidates(**args, previous=saved[0][0])
    assert set(result) == {0, 1, 2} and saved[-1][1] is True
    assert calls == [0, 1, 1, 2]


def test_local_retry_works_without_setup_discards_duplicate_work_and_can_undo(project, monkeypatch):
    path = import_project(project)
    registry = {}
    calls = []
    monkeypatch.setattr(tasks, "available_models", lambda: calls.append("discovery"))
    monkeypatch.setattr(ai, "_translate", lambda *_: calls.append("model"))
    with create_client(project[0], registry) as client:
        response = client.post("/api/review/retry", json={"file_path": path, "model": "deterministic:repair"})
        assert response.status_code == 200
        task = registry[response.json()["task_id"]]
        task._thread.join(timeout=5)
        assert task.status == "completed", task.error
        assert calls == []
        assert task.counts["fixed"] == task.counts["local"] == 1
        assert task.counts["unresolved"] == 3
        session = ai.get_ai_review_session(path, task.task_id)
        assert "work" not in session and "items" not in session["request"]
        summary = tasks.persisted_ai_review_progress(path)
        assert summary["total"] == 4 and summary["quick_retry"] and summary["can_rollback"]
        assert tasks.rollback_ai_review_task(task)["restored"] == 1
        assert outputs(path) == project[3]


def test_resume_requires_the_same_provider_even_for_identically_named_models(project, monkeypatch):
    from translation.models import router

    path = import_project(project)
    state = {"base_url": "https://old.invalid/v1", "profile_id": "first", "api_key": "secret-value"}
    monkeypatch.setattr(router, "third_party_api_config", lambda: state)
    registry = {}

    def offline(*_):
        raise ConnectionError("offline")

    failed = start_retry(path, offline, [1], registry)
    assert failed.status == "error"
    assert "secret-value" not in json.dumps(ai.get_ai_review_session(path, failed.task_id))
    state["profile_id"] = "new-account"
    with pytest.raises(ValueError, match="连接已切换"):
        tasks.resume_ai_review_task(registry, file_path=path, task_id=failed.task_id,
                                    translator=lambda *_: pytest.fail("unexpected call"))


def test_resumed_retry_skips_a_draft_written_while_disconnected(project):
    path = import_project(project)
    registry = {}

    def fail(*args):
        raise ConnectionError("offline")

    stopped = start_retry(path, fail, [0, 1, 4], registry)
    assert stopped.status == "error" and stopped.progress()["can_resume"]
    save_review_edits(path, [{"row": 0, "text": "临时手改", "action": "draft"}], tasks={}, ai_review_tasks=registry)
    calls = []

    def translate(model, text, *_):
        calls.append(json.loads(text))
        return json.dumps([[0, "正在下雨。"]])

    task = tasks.resume_ai_review_task(registry, file_path=path, task_id=stopped.task_id, translator=translate)
    task._thread.join(timeout=5)
    assert task.status == "completed", task.error
    assert len(calls) == len(calls[0]) == 1
    assert task.total == 2 and task.counts["fixed"] == 2
    assert list(outputs(path).values())[:2] == ["临时手改", "正在下雨。"]


def test_missing_working_copy_can_only_be_relinked_to_the_original_bytes(project):
    root, _, name, items = project
    source = Path(import_project(project))
    content = source.read_bytes()
    source.unlink()
    with create_client(root, {}) as client:
        def relink(path, data):
            return client.post("/api/history/session/relink", data={"file_path": str(path)},
                               files={"file": ("ManualTransFile.json", data, "application/json")})

        assert relink(name, b'{"other": "value"}').status_code == 409
        assert not source.exists()
        assert relink(root.parent / "unknown.json", content).status_code in (400, 404, 409)
        assert relink(name, content).status_code == 200
        assert source.read_bytes() == content
        assert outputs(name) == items
        assert relink(name, content).status_code == 409


def test_empty_editor_value_cannot_erase_a_translation(project):
    path = import_project(project)
    before = outputs(path)
    with pytest.raises(HTTPException) as exc:
        save_review_edits(path, [{"row": 3, "text": "  ", "action": "accept"}], tasks={}, ai_review_tasks={})
    assert exc.value.status_code == 400
    assert outputs(path) == before
