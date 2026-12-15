from types import SimpleNamespace

import pytest
import requests

import app.desktop as desktop


def test_desktop_never_attaches_to_another_local_service(monkeypatch):
    import socket

    original = socket.socket
    attempts = []

    class Port:
        def setsockopt(self, *args):
            pass

        def bind(self, address):
            attempts.append(address)
            if address[1] == 8000:
                raise OSError("already occupied")

    with monkeypatch.context() as patch:
        patch.setattr(desktop.socket, "socket", lambda *_: Port())
        desktop._desktop_socket()
    assert socket.socket is original
    assert attempts == [("127.0.0.1", 8000), ("127.0.0.1", 0)]
    posts = []
    client = SimpleNamespace(post=lambda url, **kw: posts.append(url))
    assert desktop.build_close_handler(None, client, origin="http://127.0.0.1:12345")()
    assert posts == ["http://127.0.0.1:12345/api/desktop/shutdown"]


def test_shutdown_lets_active_worker_finish_checkpoint():
    import threading
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routes.translation_state import create_router

    stopped = threading.Event()
    written = threading.Event()

    def worker():
        if stopped.wait(3):
            written.set()

    task = SimpleNamespace(status="running", cancel=stopped.set, _thread=threading.Thread(target=worker, daemon=True))
    task._thread.start()
    app = FastAPI()
    app.include_router(create_router(tasks={"worker": task}, batches={}))
    with TestClient(app) as client:
        assert client.post("/api/desktop/shutdown").json()["cancelled"] == 1
    assert written.is_set()
    assert not task._thread.is_alive()


def test_ready_desktop_server_opens_without_a_fixed_delay(monkeypatch):
    sleeps = []
    monkeypatch.setattr(desktop, "time", SimpleNamespace(monotonic=lambda: 0, sleep=sleeps.append))
    client = SimpleNamespace(get=lambda *args, **kwargs: SimpleNamespace(status_code=200, json=lambda: {"status": "ok"}))
    desktop.wait_for_server_ready(client)
    assert sleeps == []


def test_desktop_waits_for_readiness_and_times_out_without_busy_looping(monkeypatch):
    now = [0.0]
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(desktop, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=sleep))
    calls = []

    def request(*args, **kwargs):
        calls.append(kwargs["timeout"])
        raise requests.ConnectionError("not listening yet")

    with pytest.raises(TimeoutError):
        desktop.wait_for_server_ready(SimpleNamespace(get=request), timeout=0.09)
    assert calls and all(timeout == (0.2, 0.3) for timeout in calls)
    assert len(sleeps) == 3 and now[0] == pytest.approx(0.09)
