from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

import pytest

from translation import usage
from translation.models import api_client, ollama_client


@pytest.mark.parametrize("bad", [
    {"max_requests": 1.2}, {"max_tokens": -1}, {"max_cost": 1}, {"max_cost": 1, "output_price": 2},
    {"max_cost": float("nan")}, {"input_price": True}, {"max_tokens": float("inf")}, {"request": 1}, 0,
])
def test_invalid_budget_rejected(bad):
    with pytest.raises(ValueError):
        usage.normalize_budget(bad)


def test_limits_optional_and_scoped_to_a_run():
    assert usage.normalize_budget(None) == {}
    assert usage.normalize_budget({"max_tokens": "1000", "max_requests": 0}) == {"max_tokens": 1000}
    tracker = usage.UsageTracker(budget={"max_requests": 1})
    with usage.use_tracker(tracker):
        with usage.inference("api", "one", {}) as report:
            report({"prompt_tokens": 7, "completion_tokens": 3})
        with pytest.raises(usage.BudgetExceeded, match="请求上限") as caught:
            with usage.inference("ollama", "two", {}):
                pytest.fail("second physical transmission")
        assert caught.value.retryable is False and caught.value.configuration_error is True
        assert caught.value.budget_exceeded
        data = usage.snapshot()
        assert data["request_calls"] == 1 and data["total_tokens"] == 10
        assert data["budget"]["blocked"] and data["budget"]["accounted_tokens"] == 10
        tracker.reset()
        assert not usage.snapshot()["budget"]["blocked"]
        assert usage.snapshot()["budget"]["max_requests"] == 1
    assert "budget" not in usage.snapshot()


def test_request_limit_shared_by_concurrent_models():
    tracker = usage.UsageTracker(budget={"max_requests": 3})
    ready = Barrier(12)

    def request(i):
        ready.wait(3)
        try:
            with tracker.inference("api", str(i), {}) as receipt:
                receipt({"total_tokens": 5})
            return 1
        except usage.BudgetExceeded:
            return 0

    with ThreadPoolExecutor(max_workers=12) as pool:
        assert sum(pool.map(request, range(12))) == 3
    stats = tracker.snapshot()
    assert stats["request_calls"] == 3 and stats["total_tokens"] == 15
    assert stats["budget"]["inflight_tokens"] == 0


def test_reservations_wait_until_the_last_request_settles():
    tracker = usage.UsageTracker(budget={"max_tokens": 190})
    received = Event()
    payload = {"max_tokens": 100, "messages": []}

    def second():
        with tracker.inference("api", "fast", payload, received.set) as receipt:
            receipt({"total_tokens": 35})

    with ThreadPoolExecutor(max_workers=1) as pool:
        with tracker.inference("api", "slow", payload) as receipt:
            future = pool.submit(second)
            assert received.wait(3)
            assert tracker.snapshot()["request_calls"] == 1
            assert 100 < tracker.snapshot()["budget"]["inflight_tokens"] < 190
            receipt({"total_tokens": 40})
        future.result(3)
    with pytest.raises(usage.BudgetExceeded, match="Token"):
        with tracker.inference("api", "fast", payload):
            pytest.fail("remaining budget would be exceeded")
    assert tracker.snapshot()["budget"]["accounted_tokens"] == 75


def test_waiting_budget_rechecks_cancellation_before_a_reservation_is_reused():
    queued, cancelled = Event(), Event()

    def check():
        queued.set()
        if cancelled.is_set():
            raise RuntimeError("stopped")

    tracker = usage.UsageTracker(budget={"max_tokens": 190}, check_admission=check)
    payload = {"max_tokens": 100, "messages": []}

    def later():
        with tracker.inference("api", "waiting", payload):
            pytest.fail("a request was sent after cancellation")

    with ThreadPoolExecutor(max_workers=1) as pool:
        with tracker.inference("api", "active", payload) as receipt:
            queued.clear()
            future = pool.submit(later)
            assert queued.wait(3)
            cancelled.set()
            with pytest.raises(RuntimeError, match="stopped"):
                future.result(timeout=3)
            receipt({"total_tokens": 5})
    assert tracker.snapshot()["request_calls"] == 1


def test_price_limits_and_unknown_usage_separate_from_provider_totals():
    tracker = usage.UsageTracker(budget={"max_cost": 0.00025, "input_price": 1, "output_price": 2})
    with tracker.inference("api", "model", {"max_tokens": 70}) as receipt:
        receipt({"input_tokens": 30, "output_tokens": 10})
    assert tracker.snapshot()["budget"]["estimated_cost"] == pytest.approx(.00005)
    with pytest.raises(TimeoutError):
        with tracker.inference("api", "model", {"max_tokens": 70}):
            raise TimeoutError
    assert tracker.snapshot()["request_calls"] == 2
    assert tracker.snapshot()["total_tokens"] == 40
    assert tracker.snapshot()["budget"]["estimated_tokens"] >= 70
    with pytest.raises(usage.BudgetExceeded, match="费用"):
        with tracker.inference("api", "model", {"max_tokens": 70}):
            pytest.fail("would exceed the user-entered amount")


@pytest.mark.parametrize("provider", ["api", "ollama"])
def test_transport_blocks_every_protocol_retry_before_dispatch(monkeypatch, provider):
    calls = []

    class Response:
        def raise_for_status(self):
            pass

        @staticmethod
        def json():
            return {"response": "好", "prompt_eval_count": 12, "eval_count": 3,
                    "choices": [{"message": {"content": "好"}}],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 3}}

    def transport(*_a, **kwargs):
        calls.append(kwargs["json"])
        return Response()

    client = api_client if provider == "api" else ollama_client
    monkeypatch.setattr(client, "transport_request", transport)
    monkeypatch.setattr(api_client, "_api_config", lambda: {
        "base_url": "https://local.invalid/v1", "api_key": "fake", "style": "openai",
    })
    monkeypatch.setattr(api_client, "_persist_model_protocol", lambda *a: None)
    monkeypatch.setattr(api_client, "_raise_for_status_with_body", lambda *_a, **_kw: None)
    with usage.use_tracker(usage.UsageTracker(budget={"max_requests": 1, "max_tokens": 5000})):
        assert client.translate_once("test", "こんにちは") == "好"
        with pytest.raises(usage.BudgetExceeded):
            client.translate("test", "こんにちは")
        assert len(calls) == 1 and usage.snapshot()["total_tokens"] == 15
        assert usage.snapshot()["budget"]["blocked"]


@pytest.mark.parametrize("provider", ["api", "ollama"])
def test_usage_stop_keeps_unattempted_rows_resumable(tmp_path, monkeypatch, provider):
    from translation import checkpoint
    from translation.batching.interruption import TranslationInterrupted
    from translation.terminology import Glossary
    from translation.workflow.pipeline import TranslationPipeline

    source = tmp_path / "game.json"
    texts = {"食べる": "吃饭", "走る": "奔跑", "売れる": "畅销", "食べない": "不吃"}
    source.write_text(json.dumps(dict.fromkeys(texts, ""), ensure_ascii=False), encoding="utf-8")
    sent = []

    class Reply:
        def __init__(self, answer):
            self.answer = answer

        def raise_for_status(self):
            pass

        def json(self):
            return {"response": self.answer, "prompt_eval_count": 12, "eval_count": 3,
                    "choices": [{"message": {"content": self.answer}}],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 3}}

    def transport(*_a, **kwargs):
        body = kwargs["json"]
        payload = body["prompt"] if provider == "ollama" else body["messages"][-1]["content"]
        batch = json.loads(payload)
        sent.extend(item[1] for item in batch)
        return Reply(json.dumps([[item[0], texts[item[1]]] for item in batch], ensure_ascii=False))

    monkeypatch.setattr(ollama_client, "transport_request", transport)
    monkeypatch.setattr(api_client, "transport_request", transport)
    monkeypatch.setattr(api_client, "_api_config", lambda: {
        "base_url": "https://local.invalid/v1", "api_key": "fake", "style": "openai",
    })
    monkeypatch.setattr(api_client, "_persist_model_protocol", lambda *a: None)
    monkeypatch.setattr(api_client, "_raise_for_status_with_body", lambda *_a, **_kw: None)

    def run():
        return TranslationPipeline(
            model=provider + ":test", glossary=Glossary.in_memory(), batch_config_override={
                "enabled": True, "protocol": "json", "compact_json_protocol": True,
                "api_parallel_enabled": provider == "api", "api_event_driven_enabled": True,
                "api_model_routing_enabled": False, "api_sensitive_routing_enabled": False,
                "api_concurrency": 1, "api_adaptive_concurrency_enabled": False,
                "api_merge_small_batches": False, "api_retry_backoff_seconds": [0], "json_batch_size": 2,
                "name_preflight_enabled": False, "resume_mode": "remaining", "usage_budget": {"max_requests": 1},
            },
        ).translate_file(str(source))

    with pytest.raises(TranslationInterrupted) as caught:
        run()
    assert caught.value.reason_code == "budget_exceeded"
    cp = checkpoint.load_checkpoint(str(source))
    assert cp["stats"]["pending"] == 2
    assert cp["token_usage"]["request_calls"] == 1
    assert cp["token_usage"]["budget"]["blocked"]
    assert dict(run()) == texts
    assert len(sent) == 4 and set(sent) == set(texts)
