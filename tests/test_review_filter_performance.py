from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.routes.review import create_router
from app.services import review
from app.services.files import translated_path
from app.services.task_coordinator import default_task_coordinator
from translation import checkpoint
from translation.input import load_json_items
from translation.output import TranslationWriter, write_json_items


def _project(path: str, rows: list[tuple[str, str, str, str]]) -> str:
    write_json_items([(source, "") for source, *_ in rows], path)
    write_json_items([(source, target) for source, target, *_ in rows], translated_path(path))
    checkpoint.init_checkpoint(path, total=len(rows), model_configuration={"model": "test"})
    checkpoint.save_progress_many(path, [
        {
            "row": index, "col": 0, "original": source, "translated": target, "status": status,
            "issues": [{"type": issue, "message": "HTTP 429" if issue.startswith("api_") else issue}] if issue else [],
        }
        for index, (source, target, status, issue) in enumerate(rows) if status
    ])
    return path


@pytest.fixture
def project(tmp_path):
    return _project(str(tmp_path / "manual.json"), [
        ("ＨＰ ５０", "Ｂｏｓｓ　５０", "translated", ""),
        ("ﾊﾟｰﾃｨｰ", "ﾊﾟｰﾃｨｰ", "review_required", "untranslated_japanese"),
        ("値は\\V[1]", "数值", "review_required", "runtime_token_preservation"),
        ("受付", "受付", "review_required", "api_batch_transport_error"),
        ("攻撃", "攻撃", "review_required", "api_batch_response_error"),
        ("魔法使い", "法师", "translated_needs_review", "term_preservation"),
        ("待機", "", "", ""),
        ("", "", "preserved", ""),
    ])


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(create_router(tasks={}))
    with TestClient(app) as session:
        yield session


def test_review_index_matches_width_case_kana_and_preserves_raw_keys(project):
    ctx = review.load_review_context(project)
    match = review.matching_review_rows
    assert match(ctx, "all", "hp 50", "source") == [0]
    assert match(ctx, "all", "boss 50", "target") == [0]
    assert match(ctx, "all", "パーティー", "source") == [1]
    assert match(ctx, "japanese") == [1]
    assert match(ctx, "format") == [2, 4]
    assert match(ctx, "transport") == [3]
    assert match(ctx, "all", "日文残留", "both") == []
    assert match(ctx, "all", "日文残留", "reason") == [1]
    assert match(ctx, "format", "变量", "reason") == [2]
    assert match(ctx, "required", "ａｐｉ＿ＢＡＴＣＨ", "reason") == [3, 4]
    assert review.build_review_row(ctx, 1)["columns"][0]["key"] == "ﾊﾟｰﾃｨｰ"


def test_reason_search_list_counts_jump_and_last_page_are_consistent(project, client):
    params = {"file_path": project, "filter": "required", "query": "http ４２９", "scope": "reason", "limit": 1}
    payload = client.get("/api/review/list", params=params).json()
    assert payload["matched_total"] == payload["retry_total"] == 2
    assert payload["filter_counts"]["all"] == payload["stats"]["total"] == 7
    assert payload["filter_counts"]["required"] == payload["stats"]["required_review"] == 4
    assert payload["filter_counts"]["advisory"] == 1
    assert payload["items"][0]["row"] == 3
    item = client.get("/api/review/jump", params={**params, "row": 4}).json()
    assert item["found"] and item["offset"] == 1
    page = client.get("/api/review/list", params={**params, "offset": 10, "limit": 2}).json()
    assert page["offset"] == 0 and len(page["items"]) == 2
    assert page["items"][1]["columns"][0]["violations"][0]["label"] == "模型返回格式异常"
    assert client.get("/api/review/list", params={"file_path": project, "filter": "advisory"}).json()["retry_total"] == 0


def test_reason_search_only_includes_current_ai_diagnosis(project, monkeypatch):
    from translation.review import ai

    monkeypatch.setattr(ai, "latest_ai_review_by_row", lambda _: {
        1: {"status": "unresolved", "translation": "ﾊﾟｰﾃｨｰ", "message": "模型回复超时"},
        2: {"status": "unresolved", "translation": "此前的译文", "message": "模型回复超时"},
    })
    ctx = review.load_review_context(project)
    assert review.matching_review_rows(ctx, "all", "超时", "reason") == [1]


def test_batch_save_patches_indexes_without_reloading_and_preserves_previous_snapshot(project, client, monkeypatch):
    before = review.load_review_context(project)
    assert review.matching_review_rows(before, "required", "日文", "reason") == [1]
    source = Path(project).read_bytes()
    root = Path(checkpoint.get_checkpoint_path(project))
    previous_root = root.read_bytes()
    edits = [
        {"row": 3, "action": "draft", "text": "前台"},
        {"row": 2, "action": "preserve"},
        {"row": 1, "expected_original": "ﾊﾟｰﾃｨｰ", "expected_translation": "ﾊﾟｰﾃｨｰ", "text": "队伍"},
    ]
    with monkeypatch.context() as patch:
        patch.setattr(review, "_build_review_context", lambda *_: pytest.fail("rebuilt a warm project"))
        patch.setattr(checkpoint, "load_checkpoint", lambda *_args, **_kwargs: pytest.fail("reloaded full checkpoint"))
        response = client.post("/api/review/batch-save", json={"file_path": project, "edits": edits})
        assert response.json()["ok"] and response.json()["saved_count"] == 3
        assert response.json()["filter_counts"]["required"] == 1
        assert response.json()["stats"]["required_review"] == 1
        updated = review.load_review_context(project)
    assert Path(project).read_bytes() == source
    assert root.read_bytes() == previous_root
    assert updated is not before
    assert review.matching_review_rows(before, "required") == [1, 2, 3, 4]
    assert review.matching_review_rows(updated, "required") == [4]
    assert review.matching_review_rows(updated, "required", "日文", "reason") == []
    assert review.matching_review_rows(updated, "manual", "队伍", "target") == [1]
    assert review.matching_review_rows(updated, "draft", "前台", "target") == [3]
    assert review.matching_review_rows(updated, "advisory") == [3, 5]
    assert review.matching_review_rows(updated, "preserved") == [2]
    assert [updated["columns_by_row"][row][0]["manual_action"] for row in (1, 2, 3)] == ["accept", "preserve", "draft"]
    assert review.build_review_row(updated, 2)["neighbors"][1]["translated"] == "队伍"
    review.invalidate_review_cache(project)
    rebuilt = review.load_review_context(project)
    for field in ("columns_by_row", "rows_by_filter", "stats", "search_targets", "search_reasons", "retryable_rows"):
        assert updated[field] == rebuilt[field]


@pytest.mark.parametrize("invalid, status", [
    ({"row": 3, "text": "新版", "expected_original": "旧原文"}, 409),
    ({"row": 3, "text": "新版", "expected_translation": "旧译文"}, 409),
    ({"row": 1, "text": "重复行"}, 400),
    ({"row": 100, "text": "越界"}, 400),
    ({"row": 3}, 400),
])
def test_bad_batch_is_rejected_before_any_valid_row_is_saved(project, client, invalid, status):
    output = Path(translated_path(project))
    journal = Path(checkpoint.get_checkpoint_journal_path(project))
    previous = output.read_bytes(), journal.read_bytes()
    response = client.post("/api/review/batch-save", json={
        "file_path": project, "edits": [{"row": 1, "text": "队伍"}, invalid],
    })
    assert response.status_code == status
    assert (output.read_bytes(), journal.read_bytes()) == previous


def test_manual_edit_refuses_changed_checkpoint_and_misaligned_output(project, client):
    review.load_review_context(project)
    params = {"file_path": project, "row": 1, "col": 0, "text": "手动编辑", "expected_translation": "ﾊﾟｰﾃｨｰ"}
    checkpoint.save_progress(project, 1, 0, "ﾊﾟｰﾃｨｰ", "更新的检查点译文")
    assert client.post("/api/review/save", json=params).status_code == 409
    output = translated_path(project)
    reordered = list(reversed(load_json_items(output)))
    write_json_items(reordered, output)
    params.pop("expected_translation")
    assert client.post("/api/review/save", json=params).status_code == 409
    assert load_json_items(output) == reordered


def test_failed_atomic_output_rolls_back_batch_journal(project, client, monkeypatch):
    def fail_write(_writer):
        raise OSError("disk full")

    journal = Path(checkpoint.get_checkpoint_journal_path(project))
    output = Path(translated_path(project))
    previous = journal.read_bytes(), output.read_bytes()
    monkeypatch.setattr(TranslationWriter, "flush", fail_write)
    response = client.post("/api/review/batch-save", json={
        "file_path": project, "edits": [{"row": 1, "text": "队伍"}, {"row": 3, "text": "前台"}],
    })
    assert response.status_code == 500
    assert (journal.read_bytes(), output.read_bytes()) == previous
    assert review.matching_review_rows(review.load_review_context(project), "required") == [1, 2, 3, 4]


def test_manual_syntax_warnings_are_searchable_without_reopening_an_accepted_edit(project, client):
    response = client.post("/api/review/save", json={
        "file_path": project, "row": 0, "col": 0, "text": "生命值 5", "action": "accept",
    }).json()
    assert response["stats"]["required_review"] == 4
    assert response["filter_counts"]["manual"] == 1
    assert "数字不一致" in {issue["label"] for issue in response["violations"]}
    ctx = review.load_review_context(project)
    assert review.matching_review_rows(ctx, "manual", "数字", "reason") == [0]
    assert 0 not in ctx["retryable_rows"]
    assert review.build_review_row(ctx, 0)["columns"][0]["manual_confirmed"]
    draft = client.post("/api/review/save", json={
        "file_path": project, "row": 2, "col": 0, "text": "数值为", "action": "draft",
    }).json()
    assert "runtime_token_preservation" in {issue["type"] for issue in draft["violations"]}
    assert draft["filter_counts"]["draft"] == 1


def test_textarea_line_ending_recovery_keeps_real_changes_visible(tmp_path, client):
    source = "はい\r\nいいえ\r次へ"
    path = _project(str(tmp_path / "breaks.json"), [(source, "是\r\n否\r下一步", "translated", "")])
    params = {"file_path": path, "row": 0, "col": 0, "text": "好的\n取消\n继续", "action": "draft"}
    first = client.post("/api/review/save", json=params).json()
    assert first["text"] == "好的\r\n取消\r继续"
    assert first["violations"] == []
    assert load_json_items(translated_path(path))[0][1] == first["text"]
    second = client.post("/api/review/save", json={
        **params, "text": "好的\n取消", "expected_translation": first["text"],
    }).json()
    assert second["text"] == "好的\n取消"
    assert "line_break_preservation" in {issue["type"] for issue in second["violations"]}


def test_competing_saves_use_the_same_revision_guard_and_task_reservation(project):
    def save(text):
        try:
            review.save_review_edits(project, [
                {"row": 1, "text": text, "expected_translation": "ﾊﾟｰﾃｨｰ"},
            ], tasks={}, ai_review_tasks={})
        except HTTPException as exc:
            return exc.status_code
        return 200

    with default_task_coordinator().cleanup_reservation(project):
        assert save("正在清理") == 409
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(save, ["队伍", "小队"])) == [200, 409]
    assert checkpoint.get_entry(project, 1, 0)["translated"] == load_json_items(translated_path(project))[1][1]


def test_edit_recomposes_only_machine_generated_parents(tmp_path, client):
    path = _project(str(tmp_path / "composition.json"), [
        ("赤い花", "红花", "translated", ""),
        ("青い空", "蓝天", "translated", ""),
        ("赤い花\r\n青い空", "红花\r\n蓝天", "translated", ""),
    ])
    checkpoint.save_progress(path, 2, 0, "赤い花\r\n青い空", "红花\r\n蓝天", entry_classification="composed_multiline")
    batch = {"file_path": path, "edits": [{"row": 0, "text": "红色的花"}]}
    assert client.post("/api/review/batch-save", json=batch).json()["saved_count"] == 1
    assert checkpoint.get_entry(path, 2, 0)["translated"] == "红色的花\r\n蓝天"
    assert review.matching_review_rows(review.load_review_context(path), "all", "红色", "target") == [0, 2]
    batch["edits"] = [{"row": 0, "text": "小红花"}, {"row": 2, "text": "独立人工译文"}]
    assert client.post("/api/review/batch-save", json=batch).json()["saved_count"] == 2
    batch["edits"] = [{"row": 1, "text": "蓝色的天空"}]
    assert client.post("/api/review/batch-save", json=batch).status_code == 200
    assert load_json_items(translated_path(path))[2][1] == "独立人工译文"


def _record(row, **extra):
    return {"row": row, "col": 0, "original": f"名前{row}", "translated": f"名字{row}", **extra}


def test_compact_model_identity_survives_switch_and_old_explicit_entries(tmp_path):
    path = str(tmp_path / "identity.json")
    original = {"provider": "api", "profile": "a", "batch": {"think": False}}
    different_type = {"provider": "api", "profile": "a", "batch": {"think": 0}}
    other = {"provider": "ollama", "model": "small"}
    checkpoint.init_checkpoint(path, total=4, model_configuration=original)
    checkpoint.save_progress_many(path, [
        _record(0), _record(1), _record(2, model_configuration=different_type), _record(3, model_configuration=other),
    ])
    journal_path = Path(checkpoint.get_checkpoint_journal_path(path))
    journal = [json.loads(line)["entry"] for line in journal_path.read_text(encoding="utf-8").splitlines()]
    assert "model_configuration" not in journal[0]
    assert type(journal[2]["model_configuration"]["batch"]["think"]) is int
    assert journal[3]["model_configuration"] == other
    full = checkpoint.load_checkpoint(path)
    full["entries"]["0_0"]["model_configuration"]["batch"]["think"] = True
    assert full["entries"]["1_0"]["model_configuration"]["batch"]["think"] is False
    assert full["model_configuration"] == original

    checkpoint.save_checkpoint(path, checkpoint.load_checkpoint(path))
    raw = json.loads(Path(checkpoint.get_checkpoint_path(path)).read_text(encoding="utf-8"))
    assert "model_configuration" not in raw["entries"]["1_0"]
    assert raw["entries"]["3_0"]["model_configuration"] == other
    checkpoint.init_checkpoint(path, model_configuration=other)
    loaded = checkpoint.load_checkpoint(path)
    assert loaded["model_configuration"] == other
    assert loaded["entries"]["0_0"]["model_configuration"] == original
    assert type(loaded["entries"]["2_0"]["model_configuration"]["batch"]["think"]) is int
    assert loaded["entries"]["3_0"]["model_configuration"] == other


def test_partial_utf8_journal_does_not_swallow_next_edit(tmp_path):
    path = str(tmp_path / "journal.json")
    checkpoint.save_progress_many(path, [_record(0, model_configuration={"model": "explicit"})])
    journal = Path(checkpoint.get_checkpoint_journal_path(path))
    with journal.open("ab") as stream:
        stream.write(b'{"entry":"\xe3\x81')
    checkpoint.save_progress_many(path, [_record(1)])
    restored = checkpoint.load_checkpoint(path)
    assert restored["entries"]["0_0"]["model_configuration"]["model"] == "explicit"
    assert restored["entries"]["1_0"]["translated"] == "名字1"


def test_read_only_resume_reuses_only_exact_model_identity_and_combines_final_stats(tmp_path):
    path = str(tmp_path / "readonly.json")
    model = {"provider": "api", "model": "fast", "profile": "source"}
    checkpoint.init_checkpoint(path, model_configuration=model)
    checkpoint.save_progress_many(path, [_record(0), _record(1, glossary_pending_sources=["名前"])])
    same = model.copy()
    resumed = checkpoint.init_checkpoint(path, model_configuration=same, share_model_configuration=True)
    assert resumed["entries"]["0_0"]["model_configuration"] is same
    other = dict(model, profile="different")
    checkpoint.init_checkpoint(path, model_configuration=other, share_model_configuration=True)
    checkpoint.save_progress_many(path, [_record(2)])
    checkpoint.set_glossary_version(path, "new", update_entries=True, token_usage={"total_tokens": 40})
    saved = checkpoint.load_checkpoint(path)
    assert saved["token_usage"]["total_tokens"] == 40
    assert saved["entries"]["0_0"]["model_configuration"] == model
    assert saved["entries"]["2_0"]["model_configuration"] == other
    assert saved["entries"]["0_0"]["glossary_version"] == "new"
    assert saved["entries"]["1_0"]["glossary_version"] == "0"


def test_legacy_failure_codes_remain_searchable(project):
    checkpoint.save_progress(project, 0, 0, "ＨＰ ５０", "ＨＰ ５０", status="failed_refusal")
    checkpoint.save_progress_many(project, [{
        "row": 6, "col": 0, "original": "待機", "translated": "待機", "status": "failed_untranslated",
    }])
    ctx = review.load_review_context(project)
    assert review.matching_review_rows(ctx, "refusal", "拒译", "reason") == [0]
    assert review.matching_review_rows(ctx, "japanese") == [1, 6]


def test_import_callback_failure_removes_new_checkpoint_and_allows_retry(tmp_path):
    path = str(tmp_path / "import.json")
    records = [_record(0), _record(1, status="review_required")]
    items = [(item["original"], item["translated"]) for item in records]
    write_json_items(items, path)
    root = Path(checkpoint.get_checkpoint_path(path))
    journal = Path(checkpoint.get_checkpoint_journal_path(path))

    def fail():
        raise OSError("disk full")

    with pytest.raises(OSError, match="disk full"):
        checkpoint.initialize_import(path, records, write_output=fail)
    assert not root.exists() and not journal.exists()
    writer = TranslationWriter("json", items, translated_path(path), periodic_enabled=False)
    created = checkpoint.initialize_import(path, records, write_output=writer.flush)
    assert created["model"] == "imported" and created["model_configuration"] == {"model": "imported"}
    assert created["stats"]["total"] == created["stats"]["completed"] == 2
    assert created["stats"]["failed"] == 1
    assert checkpoint.load_checkpoint(path) == created
    assert load_json_items(translated_path(path)) == items
    assert not journal.exists()
    previous = root.read_bytes()
    with pytest.raises(FileExistsError):
        checkpoint.initialize_import(path, records, write_output=lambda: pytest.fail("replaced an existing project"))
    assert root.read_bytes() == previous


def test_import_rejects_an_existing_progress_journal(tmp_path):
    path = str(tmp_path / "partial.json")
    checkpoint.save_progress_many(path, [_record(0)])
    journal = Path(checkpoint.get_checkpoint_journal_path(path))
    previous = journal.read_bytes()
    with pytest.raises(FileExistsError):
        checkpoint.initialize_import(path, [_record(1)], write_output=lambda: pytest.fail("overwrote progress"))
    assert journal.read_bytes() == previous
    assert not Path(checkpoint.get_checkpoint_path(path)).exists()


def test_review_only_import_stays_in_history_but_out_of_recovery(tmp_path):
    path = str(tmp_path / "review-only.json")
    checkpoint.init_checkpoint(path, model="imported", total=3)
    checkpoint.save_progress_many(path, [_record(0)])
    assert any(item["file_path"] == path for item in checkpoint.list_translation_sessions())
    assert all(item["file_path"] != path for item in checkpoint.list_recovery_sessions())


def test_concurrent_imports_publish_one_matching_checkpoint_and_output(tmp_path):
    path = str(tmp_path / "concurrent.json")

    def initialize(text):
        try:
            checkpoint.initialize_import(path, [_record(0, translated=text)], write_output=lambda: write_json_items(
                [("名前0", text)], translated_path(path),
            ))
        except FileExistsError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(initialize, ["第一个版本", "第二个版本"])) == 1
    assert checkpoint.get_entry(path, 0, 0)["translated"] == load_json_items(translated_path(path))[0][1]
