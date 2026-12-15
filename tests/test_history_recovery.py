"""History tests use isolated synthetic projects and never start a model."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routes import translation_state
from app.services import history
from app.services.files import save_mtool_upload, session_metadata_path, translated_path
from app.services.task_coordinator import default_task_coordinator
from translation import checkpoint
from translation.review.ai import ai_review_store_path


def _client(project):
    api = FastAPI()
    api.include_router(translation_state.create_router(
        tasks=project.tasks, batches=project.batches,
        ai_review_tasks=project.reviews, upload_dir=project.root,
    ))
    return TestClient(api)


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setattr(checkpoint, "CHECKPOINT_DIR", str(tmp_path / "checkpoints"))
    root = tmp_path / "uploads"
    root.mkdir()
    original = tmp_path / "ManualTransFile.json"
    original.write_text(json.dumps({"こんにちは": "", "夜です。": ""}), encoding="utf-8")
    file = save_mtool_upload(root, original.name, original.read_bytes(), original_path=str(original))
    source = file["saved_path"]
    return SimpleNamespace(
        root=root, original=original, path=source, output=Path(translated_path(source)),
        cp=Path(checkpoint.get_checkpoint_path(source)),
        tasks={}, reviews={}, batches={}, body={"file_path": source},
    )


def _start(project, *, finish=True, model="api:example"):
    checkpoint.init_checkpoint(project.path, total=2, model=model, task_id="prior", file_type="json")
    checkpoint.save_progress_many(project.path, [{
        "row": 0, "col": 0, "original": "こんにちは", "translated": "你好", "status": "translated",
    }])
    if finish:
        checkpoint.save_progress(project.path, 1, 0, "夜です。", "夜です。", status="review_required")
        project.output.write_text(json.dumps({"こんにちは": "你好", "夜です。": "夜です。"}), encoding="utf-8")


def _history(client):
    return client.get("/api/history/sessions").json()


def _session(client):
    sessions = _history(client)["sessions"]
    assert len(sessions) == 1
    return sessions[0]


def test_restart_and_restore_keep_working_files_and_recovery_progress(project):
    _start(project, finish=False)
    journal = Path(checkpoint.get_checkpoint_journal_path(project.path))
    paths = [project.original, Path(project.path), project.cp, journal, session_metadata_path(project.path)]
    before = [path.read_bytes() for path in paths]
    with _client(project) as client:
        item = _session(client)
        assert item["completed"] == 1 and item["total"] == 2 and item["recoverable"]
        for _ in range(2):
            assert client.post("/api/history/session/trash", json=project.body).status_code == 200
        assert client.post("/api/recovery/resume", json=project.body).status_code == 409
        assert client.get("/api/recovery/sessions").json()["sessions"] == []

    with _client(project) as restarted:
        result = _history(restarted)
        assert result["sessions"] == [] and len(result["trashed"]) == 1
        assert result["trashed"][0]["trashed_at"]
        assert result["trashed"][0]["file_path"] == project.path
        assert restarted.post("/api/history/session/restore", json=project.body).json()["trashed"] is False
        assert _session(restarted)["recoverable"]
        assert len(restarted.get("/api/recovery/sessions").json()["sessions"]) == 1
    assert [path.read_bytes() for path in paths] == before


def test_history_deduplicates_active_and_completed_tasks_and_uses_cached_summaries(project, monkeypatch):
    _start(project)
    project.tasks["old"] = SimpleNamespace(file_path=project.path, status="completed")
    project.tasks["active"] = SimpleNamespace(
        file_path=project.path, status="running", progress={"current": 1, "total": 2}, task_id="active",
    )
    calls = []
    read = history._read_json

    def logged_read(path):
        if path in {project.cp, Path(project.path), project.output}:
            calls.append(path)
        return read(path)

    monkeypatch.setattr(history, "_read_json", logged_read)
    with _client(project) as client:
        assert _session(client)["history_state"] == "active"
        project.tasks.pop("active")
        item = _session(client)
        assert item["review_required"] == 1 and item["history_state"] == "review"
        assert item["status"] == "completed" and not item["recoverable"]
        assert _session(client)["review_queue_size"] == 1
        assert calls.count(project.cp) == calls.count(Path(project.path)) == calls.count(project.output) == 1
        checkpoint.save_progress(project.path, 1, 0, "夜です。", "天黑了。", status="translated")
        project.output.write_text(json.dumps({"こんにちは": "你好", "夜です。": "天黑了。"}), encoding="utf-8")
        assert _session(client)["history_state"] == "completed"
        assert calls.count(project.cp) == calls.count(project.output) == 2


@pytest.mark.parametrize("registry", ["tasks", "reviews", "batches", "saving", "writer"])
def test_busy_work_never_disappears(project, registry):
    from contextlib import nullcontext

    _start(project)
    lock = nullcontext()
    if registry == "saving":
        lock = default_task_coordinator().cleanup_reservation(project.path)
    elif registry == "batches":
        project.batches["batch"] = SimpleNamespace(status="running", file_paths=[project.path])
    elif registry == "writer":
        project.tasks["done"] = SimpleNamespace(
            file_path=project.path, status="completed", wait_for_stop=lambda timeout: False,
        )
    else:
        getattr(project, registry)["active"] = SimpleNamespace(
            file_path=project.path, status="paused" if registry == "tasks" else "applying",
        )
    with _client(project) as client, lock:
        assert client.post("/api/history/session/trash", json=project.body).status_code == 409
        assert client.delete("/api/history/session", params=project.body).status_code == 409
        assert not _history(client)["trashed"]
    assert project.output.is_file() and project.cp.is_file()


def test_failed_trash_marker_is_atomic_and_original_project_is_visible(project, monkeypatch):
    _start(project)
    before = project.output.read_bytes()

    def failed_replace(*args):
        raise OSError("disk full")

    monkeypatch.setattr(history.os, "replace", failed_replace)
    with _client(project) as client:
        assert client.post("/api/history/session/trash", json=project.body).status_code == 500
        assert _session(client)["file_path"] == project.path
        assert not _history(client)["trashed"]
    assert project.output.read_bytes() == before
    assert not list((project.cp.parent / "trash").glob("*.tmp"))


@pytest.mark.parametrize("when", ["staging", "partial", "conflict"])
def test_purge_can_recover_remaining_files_after_interruption(project, monkeypatch, when):
    _start(project)
    history.set_trashed(project.path, True)
    original = project.original.read_bytes()
    expected = {p: p.read_bytes() for p in (Path(project.path), project.output, project.cp, session_metadata_path(project.path))}
    replace, unlink = history.os.replace, Path.unlink

    class AbruptExit(BaseException):
        pass

    def stage(source, destination):
        replace(source, destination)
        if Path(source) == project.cp and when != "partial":
            raise AbruptExit()

    def remove(path, *args, **kwargs):
        unlink(path, *args, **kwargs)
        if path.suffix == ".removing" and when == "partial":
            raise AbruptExit()

    with monkeypatch.context() as interrupted:
        interrupted.setattr(history.os, "replace", stage)
        interrupted.setattr(Path, "unlink", remove)
        with pytest.raises(AbruptExit):
            history.purge_history_files(project.path, project.root, purge_working_source=True)
    with _client(project) as restarted:
        removed = _history(restarted)["trashed"][0]
        assert removed["removal_interrupted"] and removed["can_purge"]
        if when == "conflict":
            project.output.write_text("new user content", encoding="utf-8")
            assert restarted.post("/api/history/session/restore", json=project.body).status_code == 409
            assert project.output.read_text(encoding="utf-8") == "new user content"
            assert _history(restarted)["trashed"]
            return
        assert restarted.post("/api/history/session/restore", json=project.body).status_code == 200
        for path, content in expected.items():
            if when == "partial" and path == Path(project.path):
                assert not path.exists()
                assert _session(restarted)["can_relink"]
            else:
                assert path.read_bytes() == content
        assert not list(project.root.parent.rglob("*.removing"))
        assert project.original.read_bytes() == original


def test_purge_failing_on_late_locked_file_preserves_all_project_data(project, monkeypatch):
    _start(project)
    paths = (project.original, Path(project.path), project.output, project.cp, session_metadata_path(project.path))
    before = [path.read_bytes() for path in paths]
    replace = history.os.replace

    def locked(source, target):
        if Path(source) == project.cp:
            raise PermissionError("checkpoint open in another program")
        replace(source, target)

    with _client(project) as client:
        client.post("/api/history/session/trash", json=project.body)
        monkeypatch.setattr(history.os, "replace", locked)
        response = client.delete("/api/history/session", params={**project.body, "trashed_only": True})
        assert response.status_code == 409
        assert [path.read_bytes() for path in paths] == before
        assert _history(client)["trashed"][0]["file_path"] == project.path
        assert client.post("/api/history/session/restore", json=project.body).status_code == 200
        assert _session(client)["history_state"] == "review"
        assert not list(project.root.rglob("*.removing"))


def test_damaged_snapshot_and_missing_working_copy_never_look_finished(project):
    _start(project)
    with _client(project) as client:
        project.output.write_text("{", encoding="utf-8")
        assert _session(client)["history_state"] == "damaged"
        project.output.unlink()
        item = _session(client)
        assert item["history_state"] == "interrupted" and item["recoverable"]
        Path(project.path).unlink()
        assert _session(client)["history_state"] == "missing"
        assert client.post("/api/recovery/resume", json=project.body).status_code == 409
        assert client.post("/api/history/session/trash", json=project.body).status_code == 200
        assert client.post("/api/history/session/restore", json=project.body).status_code == 200
        assert _session(client)["history_state"] == "missing"
        assert project.original.exists()


def test_malformed_checkpoint_does_not_hide_other_records_and_truncated_journal_can_resume(project, monkeypatch):
    _start(project, finish=False)
    other = save_mtool_upload(project.root, "another.json", project.original.read_bytes())["saved_path"]
    Path(checkpoint.get_checkpoint_path(other)).write_text("{", encoding="utf-8")
    with open(checkpoint.get_checkpoint_journal_path(project.path), "ab") as stream:
        stream.write(b'{"key":"1_0","entry":')
    calls = []
    monkeypatch.setattr(translation_state, "start_translation_task", lambda *a, **kw: calls.append(kw) or {"ok": True})
    with _client(project) as client:
        sessions = {row["file_path"]: row for row in _history(client)["sessions"]}
        assert sessions[project.path]["completed"] == 1 and sessions[project.path]["recoverable"]
        assert sessions[other]["history_state"] == "damaged"
        assert client.post("/api/recovery/resume", json={"file_path": other}).status_code == 409
        assert client.post("/api/recovery/resume", json=project.body).status_code == 200
    assert len(calls) == 1 and calls[0]["model"] == "api:example"


@pytest.mark.parametrize("quick", [False, True])
def test_interrupted_checks_are_distinct_from_an_incomplete_translation(project, quick):
    _start(project, model="imported")
    task = {
        "task_id": "unfinished", "status": "reviewing", "models": {"review": "api:stub"},
        "request": {"quick_retry": quick, "items": [{"row": 0}, {"row": 1}]},
        "work": {"primary": {"0": {"decision": "revise"}}},
    }
    store = Path(ai_review_store_path(project.path))
    store.write_text(json.dumps({"sessions": [task]}), encoding="utf-8")
    with _client(project) as client:
        item = _session(client)
        assert item["history_state"] == "interrupted" and not item["recoverable"]
        assert item["review_resume"] == {
            "task_id": "unfinished", "quick_retry": quick, "current": 1, "total": 2, "status": "interrupted",
        }
        assert client.get("/api/recovery/sessions").json()["sessions"] == []
        assert client.post("/api/recovery/resume", json=project.body).status_code == 409


def test_permanent_delete_after_trash_removes_only_managed_files(project):
    _start(project)
    original = project.original.read_bytes()
    arbitrary = Path(project.path).parent / "keep.json"
    arbitrary.write_text("{}", encoding="utf-8")
    with _client(project) as client:
        assert client.post("/api/history/session/trash", json=project.body).status_code == 200
        assert client.delete("/api/history/session", params=project.body).status_code == 200
        assert _history(client) == {"sessions": [], "trashed": []}
    assert arbitrary.is_file() and project.original.read_bytes() == original
    assert not Path(project.path).exists() and not project.output.exists() and not project.cp.exists()


def test_unknown_paths_and_registered_external_checkpoints_cannot_delete_player_files(project):
    _start(project)
    external = str(project.original)
    external_output = Path(translated_path(external))
    external_output.write_bytes(project.output.read_bytes())
    checkpoint.init_checkpoint(external, total=2, model="api:sample", file_type="json")
    fake = project.root / "other" / "unrelated.json"
    fake.parent.mkdir()
    fake.write_text("{}", encoding="utf-8")
    with _client(project) as client:
        for file_path in (
            str(fake), external, str(session_metadata_path(project.path)), str(project.output),
            str(project.root / "other" / ".." / "file.json"), "relative.json",
        ):
            assert client.delete("/api/history/session", params={"file_path": file_path}).status_code in (400, 404, 409)
            assert client.post("/api/translation/cleanup", json={"file_path": file_path}).status_code in (400, 404, 409)
    assert all(p.is_file() for p in [fake, project.original, external_output, project.output, Path(project.path)])


def test_another_window_restoring_an_item_cancels_a_stale_permanent_delete(project):
    _start(project)
    with _client(project) as first, _client(project) as other:
        assert first.post("/api/history/session/trash", json=project.body).status_code == 200
        assert _history(first)["trashed"][0]["can_purge"] is True
        assert other.post("/api/history/session/restore", json=project.body).status_code == 200
        purge = {**project.body, "trashed_only": True}
        assert first.delete("/api/history/session", params=purge).status_code == 409
        assert project.output.exists() and project.cp.exists() and Path(project.path).exists()
        assert first.post("/api/history/session/trash", json=project.body).status_code == 200
        assert first.delete("/api/history/session", params=purge).status_code == 200
        assert _history(other) == {"sessions": [], "trashed": []}


def test_broken_checkpoint_allows_readonly_retrieval_of_matching_output(project):
    _start(project)
    project.cp.write_bytes(b'{"broken":')
    expected = project.output.read_bytes()
    with _client(project) as client:
        item = _session(client)
        assert item["history_state"] == "damaged" and item["can_view_output"]
        response = client.get("/api/history/session/backup", params=project.body)
        assert response.status_code == 200 and response.content == expected
        assert "attachment" in response.headers["content-disposition"]
        assert project.cp.read_bytes() == b'{"broken":' and project.output.read_bytes() == expected
        with default_task_coordinator().cleanup_reservation(project.path):
            assert client.get("/api/history/session/backup", params=project.body).status_code == 409
        client.post("/api/history/session/trash", json=project.body)
        assert client.get("/api/history/session/backup", params=project.body).status_code == 409
        client.post("/api/history/session/restore", json=project.body)
        project.output.write_text(json.dumps({"夜です。": "夜", "こんにちは": "你好"}), encoding="utf-8")
        assert not _session(client)["can_view_output"]
        assert client.get("/api/history/session/backup", params=project.body).status_code == 409


def test_external_project_can_be_hidden_but_never_downloaded_or_purged(project):
    external = str(project.original)
    checkpoint.init_checkpoint(external, total=2, model="api:example", file_type="json")
    before = project.original.read_bytes()
    output = Path(translated_path(external))
    output.write_bytes(before)
    body = {"file_path": external}
    with _client(project) as client:
        assert client.get("/api/history/session/backup", params=body).status_code == 400
        assert client.post("/api/history/session/trash", json=body).status_code == 200
        assert not _history(client)["trashed"][0]["can_purge"]
        assert client.delete("/api/history/session", params={**body, "trashed_only": True}).status_code == 400
        assert project.original.read_bytes() == output.read_bytes() == before


@pytest.mark.parametrize("model", ["api:example", "imported"])
def test_rebuild_completed_checkpoint_is_offline_and_preserves_manual_entries(project, model, monkeypatch):
    _start(project, model=model)
    monkeypatch.setattr(translation_state, "start_translation_task", lambda *a, **kw: pytest.fail("Unexpected inference"))
    project.output.unlink()
    texts = {"こんにちは": "手改译文\r\n保留第二行", "夜です。": "草稿保留。"}
    checkpoint.save_progress_many(project.path, [
        {
            "row": row, "col": 0, "original": key, "translated": text,
            "status": "translated_needs_review" if row else "translated",
            "manual_review": {"action": "draft" if row else "accept", "source": key, "translation": text},
        }
        for row, (key, text) in enumerate(texts.items())
    ])
    before = checkpoint.load_checkpoint(project.path)
    with _client(project) as client:
        item = _session(client)
        assert item["can_rebuild"] and item["history_state"] == "interrupted"
        with default_task_coordinator().cleanup_reservation(project.path):
            assert client.post("/api/history/session/rebuild", json=project.body).status_code == 409
        response = client.post("/api/history/session/rebuild", json=project.body)
        assert response.status_code == 200, response.text
        assert list(json.loads(project.output.read_bytes()).items()) == list(texts.items())
        assert not _session(client)["can_rebuild"]
        assert client.post("/api/history/session/rebuild", json=project.body).status_code == 409
        assert checkpoint.load_checkpoint(project.path) == before


def test_rebuild_rejects_partial_misaligned_or_racing_output(project, monkeypatch):
    import app.services.existing_translations as existing

    _start(project, finish=False)
    with _client(project) as client:
        assert not _session(client)["can_rebuild"]
        assert client.post("/api/history/session/rebuild", json=project.body).status_code == 409
        checkpoint.save_progress(project.path, 1, 0, "違う行", "不同的内容", status="translated")
        assert client.post("/api/history/session/rebuild", json=project.body).status_code == 409
        assert not project.output.exists()
        checkpoint.save_progress(project.path, 1, 0, "夜です。", "天黑了。", status="translated")
        publish = existing._publish_copy
        original = project.original.read_bytes()

        def somebody_else_saved(target, items):
            target.write_bytes(original)
            publish(target, items)

        monkeypatch.setattr(existing, "_publish_copy", somebody_else_saved)
        assert client.post("/api/history/session/rebuild", json=project.body).status_code == 409
        assert project.output.read_bytes() == original


def test_missing_working_copy_needs_verified_import_digest_to_offer_relink(project):
    _start(project)
    metadata = session_metadata_path(project.path)
    Path(project.path).unlink()
    with _client(project) as client:
        assert _session(client)["can_relink"]
        data = json.loads(metadata.read_bytes())
        data["original_import_sha256"] = ""
        metadata.write_text(json.dumps(data), encoding="utf-8")
        assert not _session(client)["can_relink"]
        data["original_import_sha256"] = "a" * 64
        data["session_id"] = "unrelated"
        metadata.write_text(json.dumps(data), encoding="utf-8")
        assert not _session(client)["can_relink"]


def test_legacy_pair_without_metadata_or_checkpoint_survives_restart(project):
    session_metadata_path(project.path).unlink()
    project.output.write_bytes(project.original.read_bytes())
    with _client(project) as client:
        item = _session(client)
        assert item["history_state"] == "review" and not item["recoverable"]
        assert client.post("/api/history/session/trash", json=project.body).status_code == 200
    with _client(project) as restarted:
        assert _history(restarted)["trashed"][0]["can_purge"]
        assert restarted.post("/api/history/session/restore", json=project.body).status_code == 200
        assert _session(restarted)["file_path"] == project.path


def test_malformed_review_record_leaves_verified_output_retrievable(project):
    _start(project)
    Path(ai_review_store_path(project.path)).write_text('{"sessions":[', encoding="utf-8")
    with _client(project) as client:
        item = _session(client)
        assert item["history_state"] == "damaged" and item["can_view_output"]
        assert client.get("/api/history/session/backup", params=project.body).content == project.output.read_bytes()


@pytest.mark.skipif(os.name != "nt", reason="Windows checkpoint aliases")
def test_legacy_case_aliases_are_one_history_item_and_do_not_return_after_purge(project):
    _start(project)
    alias = project.path[:-5] + ".JSON"
    checkpoint.init_checkpoint(alias, total=2, model="api:example")
    checkpoint.save_progress(alias, 0, 0, "こんにちは", "你好")
    with _client(project) as client:
        assert _session(client)["file_path"].lower() == project.path.lower()
        assert client.post("/api/history/session/trash", json={"file_path": alias}).status_code == 200
        assert len(_history(client)["trashed"]) == 1 and not _history(client)["sessions"]
        assert client.delete("/api/history/session", params={**project.body, "trashed_only": True}).status_code == 200
        assert _history(client) == {"sessions": [], "trashed": []}
    assert not project.cp.exists() and not Path(checkpoint.get_checkpoint_path(alias)).exists()
