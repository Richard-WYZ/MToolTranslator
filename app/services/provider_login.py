"""Single-use OpenRouter PKCE login for the desktop and local web UI."""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from time import monotonic
from urllib.parse import parse_qs, urlencode

import requests

_AUTHORIZE_URL = "https://openrouter.ai/auth"
_EXCHANGE_URL = "https://openrouter.ai/api/v1/auth/keys"
_MESSAGES = {
    "pending": "请在浏览器中登录 OpenRouter 并授权",
    "exchanging": "正在连接 OpenRouter",
    "ready": "授权成功，请返回 MTool 汉化工具",
    "error": "授权未完成，请检查网络后重新登录或手动填写密钥",
    "cancelled": "授权已取消",
    "expired": "授权已过期，请重新登录",
    "consumed": "已完成授权",
}


def _exchange(code: str, verifier: str) -> str:
    """Only the fixed provider receives the verifier. Never forward redirects or errors."""
    try:
        response = requests.post(
            _EXCHANGE_URL,
            json={"code": code, "code_verifier": verifier, "code_challenge_method": "S256"},
            auth=lambda request: request,  # skip implicit .netrc credentials
            allow_redirects=False,
            timeout=(5, 15),
        )
        if response.status_code != 200:
            return ""
        body = response.json()
        key = body.get("key") if isinstance(body, dict) else None
        return key if isinstance(key, str) and re.fullmatch(r"[A-Za-z0-9._-]{1,4096}", key) else ""
    except (requests.RequestException, ValueError):
        return ""


class _CallbackServer(ThreadingHTTPServer):
    callback_path: str
    callback: Callable[[dict[str, list[str]]], str | None]
    allow_reuse_address = False
    allow_reuse_port = False

    def handle_error(self, request, client_address):
        # The request target may include a code. Never include it in a traceback.
        pass


class _CallbackHandler(BaseHTTPRequestHandler):
    server: _CallbackServer
    timeout = 5

    def log_message(self, format, *args):
        pass  # BaseHTTPRequestHandler logs request targets by default.

    def send_error(self, code, message=None, explain=None):
        self._reply(code, "此授权链接无效，请回到应用重试。")

    def do_GET(self):
        host = f"127.0.0.1:{self.server.server_port}"
        path, _, query = self.path.partition("?")
        if self.headers.get_all("Host") != [host] or path != self.server.callback_path:
            self.send_error(404)
            return
        try:
            params = parse_qs(query, keep_blank_values=True, max_num_fields=12)
        except ValueError:
            self.send_error(400)
            return
        status = self.server.callback(params)
        if status is None:
            self.send_error(400)
            return
        self._reply(200, _MESSAGES[status])

    def _reply(self, status: int, message: str) -> None:
        # Remove the code from browser history without another HTTP request.
        nonce = secrets.token_urlsafe(16)
        body = (
            '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
            '<title>MTool 汉化工具 · OpenRouter</title>'
            f'<script nonce="{nonce}">history.replaceState(null,"","/")</script>'
            f'<main><h1>{message}</h1><p>可以关闭此页面。</p></main></html>'
        ).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", f"default-src 'none'; script-src 'nonce-{nonce}'; frame-ancestors 'none'")
        self.end_headers()
        if getattr(self, "command", None) != "HEAD":
            self.wfile.write(body)


@dataclass(repr=False)
class _Attempt:
    deadline: float
    login_id: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    state: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    verifier: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    status: str = "pending"
    key: str = ""
    server: _CallbackServer | None = None
    timer: threading.Timer | None = None

    def stop_listening(self) -> None:
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.server = None

    def finish(self, status: str) -> None:
        self.status = status
        self.key = self.verifier = ""
        if self.timer:
            self.timer.cancel()
            self.timer = None
        self.stop_listening()


class ProviderLogin:
    """One pending login per local instance. Only consume() exposes a key to the backend."""

    def __init__(self, *, ttl_seconds: int = 300):
        self._ttl = ttl_seconds
        self._lock = threading.Lock()
        self._current: _Attempt | None = None

    def start(self) -> dict[str, str | int]:
        with self._lock:
            if self._current:
                self._current.finish("cancelled")
            attempt = _Attempt(monotonic() + self._ttl)
            server = _CallbackServer(("127.0.0.1", 0), _CallbackHandler)
            # Denial callbacks can omit state. The path nonce binds those to this attempt.
            server.callback_path = "/callback/" + secrets.token_urlsafe(24)
            server.callback = lambda params: self._callback(attempt, params)
            digest = hashlib.sha256(attempt.verifier.encode("ascii")).digest()
            url = _AUTHORIZE_URL + "?" + urlencode({
                "callback_url": f"http://127.0.0.1:{server.server_port}{server.callback_path}",
                "code_challenge": base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii"),
                "code_challenge_method": "S256",
                "state": attempt.state,
            })
            thread = threading.Thread(
                target=server.serve_forever, args=(0.05,), name="openrouter-callback", daemon=True,
            )
            attempt.timer = threading.Timer(self._ttl, self._expire, args=(attempt,))
            attempt.timer.daemon = True
            try:
                thread.start()
                attempt.server = server
                attempt.timer.start()
            except RuntimeError:
                attempt.finish("error")
                server.server_close()
                raise
            self._current = attempt
            return {"login_id": attempt.login_id, "url": url, "expires_in": self._ttl}

    def _expire(self, attempt: _Attempt) -> None:
        with self._lock:
            if attempt is self._current and attempt.status in {"pending", "exchanging", "ready"}:
                attempt.finish("expired")

    def _find(self, login_id: str) -> _Attempt | None:
        attempt = self._current
        if not attempt or attempt.login_id != login_id:
            return None
        if monotonic() >= attempt.deadline and attempt.status in {"pending", "exchanging", "ready"}:
            attempt.finish("expired")
        return attempt

    def _callback(self, attempt: _Attempt, params: dict[str, list[str]]) -> str | None:
        with self._lock:
            if not self._find(attempt.login_id) or attempt.status != "pending":
                return None
            if ("error" in params and "code" not in params
                    and params.get("state", [attempt.state]) == [attempt.state]):
                attempt.finish("cancelled")
                return attempt.status
            codes = params.get("code", [])
            if ("error" in params or params.get("state") != [attempt.state] or len(codes) != 1
                    or not re.fullmatch(r"[!-~]{1,2048}", codes[0])):
                return None
            attempt.status = "exchanging"
            verifier, attempt.verifier = attempt.verifier, ""
            attempt.stop_listening()

        # The provider call must not block polling or cancellation. A late
        # response cannot revive a cancelled attempt or overwrite a new login.
        key = _exchange(codes[0], verifier)
        with self._lock:
            if not self._find(attempt.login_id) or attempt.status != "exchanging":
                return attempt.status
            if key:
                attempt.status, attempt.key = "ready", key
            else:
                attempt.finish("error")
            return attempt.status

    def poll(self, login_id: str) -> dict[str, str]:
        with self._lock:
            attempt = self._find(login_id)
            status = attempt.status if attempt else "expired"
            return {"status": status, "message": _MESSAGES[status]}

    def consume(self, login_id: str) -> str:
        with self._lock:
            attempt = self._find(login_id)
            if not attempt or attempt.status != "ready":
                raise ValueError("授权尚未完成或已失效，请重新登录")
            key = attempt.key
            attempt.finish("consumed")
            return key

    def cancel(self, login_id: str) -> None:
        with self._lock:
            attempt = self._find(login_id)
            if attempt and attempt.status in {"pending", "exchanging", "ready"}:
                attempt.finish("cancelled")

    def close(self) -> None:
        with self._lock:
            if self._current:
                self._current.finish("cancelled")
                self._current = None
