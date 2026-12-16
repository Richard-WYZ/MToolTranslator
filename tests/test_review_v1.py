"""Desktop review safety, model destination, interruption and spot-check workflows."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routes import ai_review, review
from app.services import ai_review_tasks as tasks
from app.services.files import translated_path
from app.services.review import invalidate_review_cache, load_review_context, save_review_edits
from translation import checkpoint
from translation.models import router, transport
from translation.review import ai
from translation.review.sample import sample_rows
from translation.review.stage import run_stage
from translation.usage import BudgetExceeded


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    monkeypatch.setattr(checkpoint, "CHECKPOINT_DIR", str(tmp_path / "cp"))
    monkeypatch.setattr(router, "ollama_host", lambda: "http://127.0.0.1:11434")
    monkeypatch.setattr(router, "third_party_api_config", lambda: {
        "base_url": "https://models.invalid/v1", "profile_id": "primary", "api_key": "private",
    })
    ids = ["api:light", "api:verify", "ollama:local", "ollama:online-cloud"]
    monkeypatch.setattr(tasks, "available_models", lambda: [{"name": name} for name in ids])
    monkeypatch.setattr(tasks, "public_model_statuses", lambda: {
        name: {"basic": {"status": "available"}, "adult": {"status": "available"}} for name in ids
    })
    path = str(tmp_path / "game.json")
    entries = [
        ("いい天気ですね。", "いい天気ですね。", "review_required"),
        ("窓の外は雨だ。", "窓の外は雨だ。", "review_required"),
        ("弟は来ていません。", "弟弟来了。", "translated"),
        ("部屋に入るなら靴を脱ぐ。", "进屋要脱鞋。", "translated"),
        ("お金を300円拾った。", "捡到了300元。", "translated"),
        ("表示テキスト = \"おはよう！\"", "显示文本 = \"早上好！\"", "review_required"),
        ("変わった台詞だ。", "这句话真奇怪。", "translated"),
    ]
    Path(path).write_text(json.dumps({s: "" for s, _, _ in entries}), encoding="utf-8")
    Path(translated_path(path)).write_text(json.dumps({s: t for s, t, _ in entries}), encoding="utf-8")
    cp = checkpoint.init_checkpoint(
        path, total=len(entries), model="ollama:local", model_configuration=router.model_configuration("ollama:local"),
    )
    cp["previous_rows"] = {"6": ["古い台詞だ。", "这是旧台词。"]}
    checkpoint.save_checkpoint(path, cp)
    checkpoint.save_progress_many(path, [
        {"row": row, "col": 0, "original": source, "translated": target, "status": status,
         "issues": [{"type": "untranslated_japanese"}] if status == "review_required" else [],
         "pending_retranslation": row == 6}
        for row, (source, target, status) in enumerate(entries)
    ])
    registry = {}
    app = FastAPI()
    app.include_router(review.create_router(tasks={}, ai_review_tasks=registry))
    app.include_router(ai_review.create_router(translation_tasks={}, ai_review_tasks=registry))
    with TestClient(app) as client:
        yield path, client, registry


def test_model_route_defaults_to_project_and_detects_external_changes(fixture, monkeypatch):
    path, client, registry = fixture
    data = {"file_path": path, "scope": "selected", "rows": [1]}
    plan = client.post("/api/review/ai/preflight", json=data).json()
    assert set(plan["models"].values()) == {"ollama:local"}
    assert not plan["requires_confirmation"] and plan["recipients"][0]["local"]
    assert 1 <= plan["context_limit"] <= 4 and plan["estimated_requests"] >= 2
    more = {**data, "verifier_model": "api:verify"}
    quote = client.post("/api/review/ai/preflight", json=more).json()
    assert quote["requires_confirmation"] and "private" not in json.dumps(quote)
    assert {r["model"] for r in quote["recipients"]} == {"ollama:local", "api:verify"}
    assert client.post("/api/review/ai/start", json=more).status_code == 409
    consent = {**more, "allow_extra": True, "delivery_id": quote["delivery_id"]}
    assert client.post("/api/review/ai/start", json={**consent, "rows": [0]}).status_code == 409
    monkeypatch.setattr(router, "third_party_api_config", lambda: {"base_url": "https://next.invalid/v1"})
    assert client.post("/api/review/ai/start", json=consent).status_code == 409
    assert not registry


def test_automatic_local_review_stays_offline_and_cloud_ollama_requires_consent(fixture, monkeypatch):
    path, client, _ = fixture
    monkeypatch.setattr(tasks, "available_models", lambda: [{"name": "ollama:online-cloud"}, {"name": "api:light"}])
    payload = {"file_path": path, "scope": "selected", "rows": [1]}
    response = client.post("/api/review/ai/preflight", json=payload)
    assert response.status_code == 400 and "本机" in response.json()["detail"]
    quote = client.post("/api/review/retry/preflight", json={**payload, "model": "ollama:online-cloud"}).json()
    assert quote["requires_confirmation"] and not quote["recipients"][0]["local"]
    assert "云端" in quote["recipients"][0]["label"]
    assert quote["context_limit"] == 0 and quote["estimated_requests"] == 1


def test_rule_repair_does_not_warn_or_use_an_external_service(fixture, monkeypatch):
    path, client, registry = fixture
    monkeypatch.setattr(ai, "_translate", lambda *_: pytest.fail("unexpected model request"))
    payload = {"file_path": path, "scope": "selected", "rows": [5], "model": "api:light"}
    quote = client.post("/api/review/retry/preflight", json=payload).json()
    assert not quote["recipients"] and not quote["requires_confirmation"]
    assert quote["estimated_requests"] == 0
    response = client.post("/api/review/retry", json={**payload, "delivery_id": quote["delivery_id"]})
    task = registry[response.json()["task_id"]]
    task._thread.join(timeout=5)
    assert task.status == "completed" and task.counts["local"] == 1


def test_selection_uses_whole_query_and_only_eligible_rows(fixture):
    path, client, _ = fixture
    url = "/api/review/list"
    params = {"file_path": path, "filter": "required", "query": "雨", "limit": 1}
    page = client.post(url, params=params, json=[0, 1, 2, 5]).json()
    assert page["valid_selection"] == [0, 1, 5] and page["outside_selection"] == [0, 5]
    assert page["matched_total"] == 1
    selected = client.post(url, params={**params, "selected_only": True, "offset": 2}, json=[0, 1, 5]).json()
    assert selected["matched_total"] == 3 and selected["items"][0]["row"] == 5
    assert selected["retry_total"] == 0


def test_persisted_batch_undo_skips_later_edits(fixture):
    path, client, _ = fixture
    payload = {"file_path": path, "edits": [
        {"row": 0, "text": "天气真好。", "action": "accept"},
        {"row": 1, "text": "窗外下着雨。", "action": "accept"},
    ]}
    batch = client.post("/api/review/batch-save", json=payload).json()["undo_batch"]
    assert batch and checkpoint.get_entry(path, 0, 0)["status"] == "translated"
    # A subsequent edit with the same text is a new decision and must survive undo.
    save_review_edits(path, [payload["edits"][0]], tasks={}, ai_review_tasks={})
    invalidate_review_cache(path)
    assert client.get("/api/review/list", params={"file_path": path}).json()["undo_batch"] == batch
    result = client.post("/api/review/batch-undo", json={"file_path": path, "batch_id": batch}).json()
    assert (result["saved_count"], result["skipped"], result["undo_batch"]) == (1, 1, "")
    assert checkpoint.get_entry(path, 0, 0)["manual_review"]["action"] == "accept"
    assert checkpoint.get_entry(path, 1, 0)["status"] == "review_required"
    assert checkpoint.get_entry(path, 1, 0)["issues"][0]["type"] == "untranslated_japanese"
    assert list(json.loads(Path(translated_path(path)).read_text(encoding="utf-8")).values())[:2] == [
        "天气真好。", "窓の外は雨だ。",
    ]


def test_pending_previous_translation_survives_local_cache_updates(fixture):
    path, client, _ = fixture
    params = {"file_path": path, "filter": "pending"}
    page = client.get("/api/review/list", params=params).json()
    assert page["stats"]["pending"] == 1 and page["filter_counts"]["done"] == 3
    old = page["items"][0]["columns"][0]
    assert old["status"] == "pending" and old["translated"] == "这句话真奇怪。"
    assert old["previous_source"] == "古い台詞だ。" and old["previous_translation"] == "这是旧台词。"
    save_review_edits(path, [{"row": 6, "text": "重新修改", "action": "draft"}], tasks={}, ai_review_tasks={})
    assert client.get("/api/review/list", params=params).json()["stats"]["pending"] == 0
    assert load_review_context(path)["columns_by_row"][6][0]["previous_translation"] == "这是旧台词。"


def test_high_risk_spot_check_does_not_change_history_or_translations(fixture, monkeypatch):
    path, client, registry = fixture
    calls = []

    def translate(model, text, prompt, _options):
        rows = json.loads(text)["items"]
        calls.append((model, [row["i"] for row in rows]))
        if "independent" in prompt:
            return json.dumps({"items": [{"i": row["i"], "choice": "candidate", "resolved": []} for row in rows]})
        return json.dumps({"items": [{"i": row["i"], "decision": "revise", "t": "弟弟没来。"} for row in rows]})

    monkeypatch.setattr(ai, "_translate", translate)
    save_review_edits(path, [{"row": 3, "text": "进屋要脱鞋。", "action": "accept"}], tasks={}, ai_review_tasks={})
    original = Path(translated_path(path)).read_bytes()
    params = {"file_path": path, "scope": "sample", "auto_apply": True, "auto_retry": True}
    quote = client.post("/api/review/ai/preflight", json=params).json()
    assert quote["counts"]["total"] == 2
    response = client.post("/api/review/ai/start", json={**params, "delivery_id": quote["delivery_id"]})
    task = registry[response.json()["task_id"]]
    task._thread.join(timeout=5)
    assert task.status == "completed", task.error
    assert task.sampled and not task.auto_apply and not task.auto_retry and not task.counts["applied"]
    assert calls and all(model == "ollama:local" and set(rows) == {2, 4} for model, rows in calls)
    assert Path(translated_path(path)).read_bytes() == original
    ctx = load_review_context(path)
    assert set(ctx["rows_by_filter"]["sampled"]) == {2, 4}
    assert "否定" in ctx["columns_by_row"][2][0]["ai_review"]["sample_reasons"]
    assert ctx["columns_by_row"][2][0]["ai_review"]["suggestion"] == "弟弟没来。"
    assert client.post("/api/review/ai/preflight", json=params).json()["counts"]["total"] == 0


def test_sampling_cap_and_variety():
    entries = [(i, f"{i}個") for i in range(50)] + [
        (50, "行きません。"), (51, "来たなら"), (52, "彼は来た。"), (53, "田中さん"),
    ]
    selected = sample_rows(entries)
    assert len(selected) == 12 and all(idx in selected for idx in range(50, 54))


def test_budget_stop_keeps_completed_reviews_and_skips_fallback():
    completed, calls = {}, []

    def send(batch):
        row = batch[0]["row"]
        calls.append(row)
        if row:
            raise BudgetExceeded("budget")
        return {row: "ready"}

    with pytest.raises(BudgetExceeded):
        run_stage(
            [[{"row": i}] for i in range(4)], process=send, check_cancelled=lambda: None, progress=lambda _: None,
            on_failure=lambda _: pytest.fail("unexpected fallback"), save=completed.update, local=True,
        )
    assert completed == {0: "ready"} and calls == [0, 1]


def test_remote_ollama_alias_requires_preview_even_with_a_local_host(fixture, monkeypatch):
    from app.services import review_delivery

    path, client, _ = fixture
    monkeypatch.setattr(review_delivery, "model_catalog_snapshot", lambda: {
        "models": [{"name": "remote-alias", "remote_host": "https://upstream.invalid", "remote_model": "remote"}],
    })
    monkeypatch.setattr(tasks, "available_models", lambda: [{"name": "ollama:remote-alias"}])
    payload = {"file_path": path, "scope": "selected", "rows": [0], "model": "ollama:remote-alias"}
    quote = client.post("/api/review/retry/preflight", json=payload).json()
    assert quote["requires_confirmation"] and not quote["recipients"][0]["local"]
    assert "upstream.invalid" not in json.dumps(quote)


@pytest.mark.parametrize("retry", [False, True])
def test_cancel_stops_a_waiting_review_and_keeps_progress_resumable(fixture, retry):
    path, _, registry = fixture
    started, closed = threading.Event(), threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.connection.settimeout(4)
            started.set()
            try:
                if self.connection.recv(1) == b"":
                    closed.set()
            except ConnectionResetError:
                closed.set()

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, args=(.01,), daemon=True)
        worker.start()
        try:
            task = tasks.start_ai_review_task(
                registry, file_path=path, scope="selected", rows=[1], filter_name="all",
                review_model="api:light", verifier_model=None, sensitive_model=None, auto_apply=True,
                quick_retry=retry,
                translator=lambda *_: transport.request("api", "get", f"http://127.0.0.1:{server.server_port}/"),
            )
            assert started.wait(3)
            task.cancel()
            assert closed.wait(3)
            task._thread.join(timeout=3)
            assert task.status == "cancelled" and task.progress()["can_resume"]
            assert checkpoint.get_entry(path, 1, 0)["status"] == "review_required"
        finally:
            server.shutdown()
            worker.join(timeout=1)
