"""Offline project versions, using the same endpoints as the desktop."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.routes import files, translation_state
from app.services import versions
from app.services.files import (
    export_mtool_json, load_session_metadata, save_mtool_upload, translated_path,
)
from translation import checkpoint
from translation.terminology.store import read_glossary, write_glossary


def upload(root, mapping):
    payload = json.dumps(mapping, ensure_ascii=False).encode()
    return save_mtool_upload(root, "ManualTransFile.json", payload)["saved_path"]


@pytest.fixture
def session(tmp_path, monkeypatch):
    monkeypatch.setattr(checkpoint, "CHECKPOINT_DIR", str(tmp_path / "checkpoints"))
    root = tmp_path / "uploads"
    root.mkdir()
    old = {
        "こんにちは。": "你好。", "残り時間は30分です。": "剩余时间是30分钟。", "今日はいい天気だ。": "今天天气好。",
        "ここに行くの？": "要去这里吗？", "扉を開ける": "打开门", "また明日！": "明天见！",
        "ありがとう！": "谢谢！", "剣を装備する": "装备剑", "城に帰る": "回城",
    }
    path = upload(root, dict.fromkeys(old, ""))
    output = Path(translated_path(path))
    output.write_text(json.dumps(old), encoding="utf-8")
    checkpoint.init_checkpoint(path, total=len(old), model="api:first")
    records = []
    for index, (key, value) in enumerate(old.items()):
        record = dict(row=index, original=key, translated=value, status="translated")
        if index in (0, 2):
            action = "accept" if not index else "draft"
            record.update(manual_review={"source": key, "translation": value, "action": action},
                          status="translated" if not index else "translated_needs_review")
        records.append(record)
    checkpoint.save_progress_many(path, records)
    write_glossary(checkpoint.get_glossary_path(path), {"扉": "门"}, {"城": {"target": "城"}})
    tasks = {}
    api = FastAPI()
    api.include_router(translation_state.create_router(tasks=tasks, batches={}, ai_review_tasks={}, upload_dir=root))
    api.include_router(files.create_router(upload_dir=root, tasks=tasks, get_task_for_file=lambda path: None))
    with TestClient(api) as client:
        yield SimpleNamespace(client=client, root=root, path=path, old=old, output=output, tasks=tasks)


def test_game_update_protects_manual_and_keeps_references(session):
    s = session
    old_bytes = s.output.read_bytes()
    new = dict.fromkeys(s.old, "")
    moved = new.pop("扉を開ける")
    new["扉を開ける"] = moved
    new = {key.replace("30", "45"): text for key, text in new.items()}
    new["城に帰る"] = "返回城堡"
    new["おやすみなさい。"] = ""
    current = upload(s.root, new)
    payload = {"file_path": current, "previous_path": s.path}
    matches = s.client.get("/api/history/matches", params={"file_path": current}).json()["matches"]
    assert matches[0]["likely"] and matches[0]["file_path"] == s.path
    preview = s.client.post("/api/history/compare", json=payload).json()
    assert preview["changed"] == preview["added"] == preview["conflicts"] == preview["terms"] == 1
    assert preview["manual"] == preview["pending"] == 2
    assert preview["reused"] == 7
    assert not Path(translated_path(current)).exists()
    payload["revision"] = preview["revision"]
    response = s.client.post("/api/history/inherit", json=payload)
    assert response.status_code == 200, response.text
    assert s.client.post("/api/history/inherit", json=payload).status_code == 409
    data = checkpoint.load_checkpoint(current)
    assert data["model"] == "incremental" and data["stats"]["completed"] == 8
    assert data["previous_rows"]["1"] == ["残り時間は30分です。", "剩余时间是30分钟。"]
    assert data["entries"]["1_0"]["pending_retranslation"]
    assert data["entries"]["2_0"]["manual_review"]["action"] == "draft"
    assert data["entries"]["0_0"]["manual_review"]["action"] == "accept"
    assert read_glossary(checkpoint.get_glossary_path(current)) == ({"扉": "门"}, {})
    values = json.loads(Path(translated_path(current)).read_text(encoding="utf-8"))
    assert list(values) == list(new)
    assert values["城に帰る"] == "返回城堡" and values["扉を開ける"] == "打开门"
    assert not values["残り時間は45分です。"]
    assert s.output.read_bytes() == old_bytes
    projects = s.client.get("/api/history/sessions").json()["sessions"]
    assert len(projects) == 2 and len({p["family_id"] for p in projects}) == 1


def test_inherit_rejects_stale_or_trashed_version(session):
    s = session
    path = upload(s.root, dict.fromkeys(s.old, ""))
    payload = dict(file_path=path, previous_path=s.path)
    preview = s.client.post("/api/history/compare", json=payload).json()
    payload.update(revision=preview["revision"])
    write_glossary(checkpoint.get_glossary_path(s.path), {"扉": "大门"}, {})
    assert s.client.post("/api/history/inherit", json=payload).status_code == 409
    assert s.client.post("/api/history/session/trash", json={"file_path": s.path}).is_success
    assert s.client.post("/api/history/compare", json=payload).status_code == 409
    assert s.client.get("/api/history/matches", params={"file_path": path}).json()["matches"] == []
    assert not Path(translated_path(path)).exists()


@pytest.mark.parametrize("choice", ["checkpoint", "output"])
def test_conflicting_output_blocks_export_and_preserves_other_version(session, choice):
    s = session
    destination = s.root.parent / "export.json"
    output = {**s.old, "こんにちは。": "外部译文"}
    s.output.write_text(json.dumps(output), encoding="utf-8")
    with pytest.raises(HTTPException, match="差异"):
        export_mtool_json(Path(s.path).parent, s.path, output_path=str(destination))
    params = {"file_path": s.path}
    assert not s.client.get("/api/export/status", params=params).json()["ready"]
    item = s.client.get("/api/history/sessions").json()["sessions"][0]
    assert item["history_state"] == "conflict" and item["conflicts"] == 1
    delta = s.client.get("/api/history/differences", params=params).json()
    assert delta["rows"][0]["checkpoint"] == "你好。"
    payload = dict(**params, revision=delta["revision"], choice=choice)
    result = s.client.post("/api/history/reconcile", json=payload)
    assert result.status_code == 200, result.text
    assert s.client.post("/api/history/reconcile", json=payload).status_code == 409
    other = Path(translated_path(result.json()["archived_path"]))
    expected, previous = (s.old, output) if choice == "checkpoint" else (output, s.old)
    assert json.loads(other.read_text(encoding="utf-8")) == previous
    assert s.client.get("/api/export/status", params=params).json()["ready"]
    export_mtool_json(Path(s.path).parent, s.path, output_path=str(destination))
    assert json.loads(destination.read_text(encoding="utf-8")) == expected
    if choice == "output":
        assert checkpoint.load_checkpoint(s.path)["entries"]["0_0"]["manual_review"]["action"] == "draft"


def test_retranslation_has_independent_backup_and_partial_resume_does_not_duplicate(session):
    s = session
    versions.prepare_run(s.path, "remaining", "api:next")
    assert len(list(s.root.iterdir())) == 1
    versions.prepare_run(s.path, "retranslate", "api:next")
    versions.prepare_run(s.path, "retranslate", "api:next")
    assert len(list(s.root.iterdir())) == 2
    archive_id = load_session_metadata(s.path)["archive_session"]
    other = str(s.root / archive_id / Path(s.path).name)
    assert checkpoint.load_checkpoint(other)["entries"]["2_0"]["manual_review"]["action"] == "draft"
    assert load_session_metadata(other)["original_path"] == ""
    s.output.write_text("{}", encoding="utf-8")
    assert json.loads(Path(translated_path(other)).read_text(encoding="utf-8")) == s.old


def test_version_failure_rolls_back_only_new_work(session, monkeypatch):
    s = session
    path = upload(s.root, dict.fromkeys(s.old, ""))
    args = dict(file_path=path, previous_path=s.path)
    args["revision"] = s.client.post("/api/history/compare", json=args).json()["revision"]
    from app.services import incremental
    monkeypatch.setattr(incremental, "save_session_metadata", lambda *_: (_ for _ in ()).throw(OSError("disk full")))
    assert s.client.post("/api/history/inherit", json=args).status_code == 500
    assert not Path(checkpoint.get_checkpoint_path(path)).exists()
    assert not Path(checkpoint.get_glossary_path(path)).exists()
    assert not Path(translated_path(path)).exists()
    assert Path(path).exists() and s.output.exists()


def test_only_identical_internal_temporary_files_can_be_removed(session):
    s = session
    duplicate = s.output.with_name(".tmp_translation_abc___55.json")
    different = s.output.with_name(".tmp_translation_abc___66.json")
    unknown = s.output.with_name("player.tmp")
    duplicate.write_bytes(s.output.read_bytes())
    different.write_bytes(b'{"partial":"important"}')
    unknown.write_bytes(duplicate.read_bytes())
    size = duplicate.stat().st_size
    item = s.client.get("/api/history/sessions").json()["sessions"][0]
    assert item["temporary_bytes"] == size
    path = "/api/history/session/clean-temporary"
    assert s.client.post(path, json={"file_path": s.path}).json()["freed"] == size
    assert not duplicate.exists()
    assert unknown.read_bytes() == s.output.read_bytes() and different.exists()
    assert s.client.post(path, json={"file_path": s.path}).json()["freed"] == 0
    assert s.client.post(path, json={"file_path": str(unknown)}).status_code >= 400
    assert Path(checkpoint.get_checkpoint_journal_path(s.path)).exists()


def test_short_shared_menus_are_never_suggested_automatically(session):
    s = session
    old = upload(s.root, {"はい": "", "いいえ": ""})
    Path(translated_path(old)).write_text(json.dumps({"はい": "是", "いいえ": "否"}), encoding="utf-8")
    new = upload(s.root, {"いいえ": "", "はい": ""})
    matches = s.client.get("/api/history/matches", params={"file_path": new}).json()["matches"]
    assert matches and not any(row["likely"] for row in matches)


def test_inherited_new_values_with_damaged_syntax_remain_drafts():
    from app.services.incremental import _records

    source = r"消費：\V[1]"
    records, _, counts = _records([(source, "消耗")], [], {})
    assert counts["existing"] == 1
    assert records[0]["translated"] == "消耗"
    assert records[0]["manual_review"]["action"] == "draft"


def test_a_single_family_can_be_trashed_and_restored_by_version(session):
    s = session
    versions.prepare_run(s.path, "retranslate", "api:next")
    archived = str(s.root / load_session_metadata(s.path)["archive_session"] / Path(s.path).name)
    assert s.client.post("/api/history/session/trash", json={"file_path": archived}).is_success
    listing = s.client.get("/api/history/sessions").json()
    assert len(listing["sessions"]) == len(listing["trashed"]) == 1
    assert listing["sessions"][0]["file_path"] == s.path
    assert listing["sessions"][0]["size_bytes"] >= s.output.stat().st_size
    assert s.client.post("/api/history/session/restore", json={"file_path": archived}).is_success
    assert s.output.exists() and Path(translated_path(archived)).exists()


def test_progress_speed_does_not_charge_old_entries_or_paused_time(session, monkeypatch):
    from app.services import translation_tasks

    task = translation_tasks.TranslationTask("abc", session.path, "api:demo", "professional", [1])
    task.status = "running"
    task.started_at = 100
    now = [101]
    monkeypatch.setattr(translation_tasks.time, "time", lambda: now[0])
    task._update_progress(dict(status="resumed", processed=10000, total=10002))
    assert task.get_progress()["eta_seconds"] is None
    task.pause()
    now[0] = 160
    task.resume()
    task.status = "running"
    now[0] = 161
    task._update_progress(dict(status="translated", processed=10001, total=10002))
    view = task.get_progress()
    assert view["entries_per_minute"] == 30 and view["eta_seconds"] == 2
    assert view["processed_this_run"] == 1
