"""Small, explicit request-session scopes used by model transports.

Usual translations retain per-worker Requests sessions. Explicitly cancellable
model tests use an interruptible request so a stop can release an active socket.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import os
import ssl
import threading
from typing import Any, Callable, Iterator

import requests

from translation.models.providers import is_loopback_http_url


class ModelConfigurationError(RuntimeError):
    """The current endpoint, credential or local model needs configuration."""

    retryable = False
    configuration_error = True


class OperationCancelled(RuntimeError):
    """Stop a foreground model operation without recording a provider failure."""

    retryable = False


class RequestCancellation:
    """Coordinate cancellation, provider I/O and the final local commit."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._stopped = threading.Event()
        self._committed = False
        self._interrupts: set[Callable[[], None]] = set()

    def check(self) -> None:
        if self._stopped.is_set():
            raise OperationCancelled("操作已停止")

    def cancel(self) -> bool:
        with self._lock:
            if self._committed:
                return False
            if self._stopped.is_set():
                return True
            self._stopped.set()
            for interrupt in self._interrupts:
                interrupt()
            return True

    @contextmanager
    def commit(self, *, terminal: bool) -> Iterator[None]:
        with self._lock:
            self.check()
            yield
            if terminal:
                self._committed = True

    @contextmanager
    def interruptible(self, interrupt: Callable[[], None]) -> Iterator[None]:
        with self._lock:
            self.check()
            self._interrupts.add(interrupt)
        try:
            yield
        finally:
            with self._lock:
                self._interrupts.discard(interrupt)


_current_operation: ContextVar[RequestCancellation | None] = ContextVar("model_operation", default=None)


@contextmanager
def cancellation_scope(operation: RequestCancellation) -> Iterator[None]:
    token = _current_operation.set(operation)
    try:
        operation.check()
        yield
        operation.check()
    finally:
        _current_operation.reset(token)


def is_cancellable() -> bool:
    return _current_operation.get() is not None


def check_cancelled() -> None:
    operation = _current_operation.get()
    if operation:
        operation.check()


@contextmanager
def operation_commit(*, terminal: bool = False) -> Iterator[None]:
    """A cancelled request cannot start a write after cancellation was acknowledged."""
    operation = _current_operation.get()
    if operation is None:
        yield
    else:
        with operation.commit(terminal=terminal):
            yield


@dataclass(eq=False)
class _SessionScope:
    """Own one provider session per calling thread.

    A translation scope normally surrounds a pipeline that may use a thread
    pool.  Keeping a single ``requests.Session`` in that case makes connection
    state cross thread boundaries.  The scope therefore lazily creates a
    provider session for each thread and closes every one at scope exit.
    """

    sessions: dict[tuple[int, str], requests.Session]
    lock: threading.Lock

    def session_for(self, provider: str) -> requests.Session:
        key = (threading.get_ident(), provider)
        with self.lock:
            session = self.sessions.get(key)
            if session is None:
                session = requests.Session()
                self.sessions[key] = session
            return session

    @property
    def api(self) -> requests.Session:
        """Compatibility view of the current thread's API session."""
        return self.session_for("api")

    @property
    def ollama(self) -> requests.Session:
        """Compatibility view of the current thread's Ollama session."""
        return self.session_for("ollama")

    def close(self) -> None:
        with self.lock:
            sessions = list(self.sessions.values())
            self.sessions.clear()
        for session in sessions:
            try:
                session.close()
            except Exception:
                # Closing one provider connection must not prevent the others
                # from being released.
                continue


_current_scope: ContextVar[_SessionScope | None] = ContextVar("model_transport_scope", default=None)


@contextmanager
def connection_scope() -> Iterator[_SessionScope]:
    """Own provider sessions for one run and close them deterministically."""
    existing = _current_scope.get()
    if existing is not None:
        yield existing
        return
    scope = _SessionScope(sessions={}, lock=threading.Lock())
    token = _current_scope.set(scope)
    try:
        yield scope
    finally:
        _current_scope.reset(token)
        scope.close()


def _use_explicit_headers(request: requests.PreparedRequest) -> requests.PreparedRequest:
    """Keep Requests from replacing the selected credential via the user's .netrc."""
    return request


async def _cancellable_request(
    operation: RequestCancellation, method: str, url: str, kwargs: dict[str, Any],
) -> requests.Response:
    """Run only explicitly cancellable probes with interruptible socket I/O."""
    import aiohttp

    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    assert task is not None
    configured = kwargs.get("timeout") or (10, 30)
    connect, read = configured if isinstance(configured, tuple) else (configured, configured)
    timeout = aiohttp.ClientTimeout(total=connect + read, connect=connect, sock_read=read)
    # Use the same proxy selection as Requests, without inheriting .netrc
    # credentials or forwarding the selected key on a redirect.
    proxy = None
    if not is_loopback_http_url(url):
        proxy = requests.utils.select_proxy(url, requests.utils.get_environ_proxies(url))
    tls = True
    if url.lower().startswith("https://"):
        # Honor the same user-provided trust bundle as the main transport.
        ca_path = os.environ.get("REQUESTS_CA_BUNDLE") or os.environ.get("CURL_CA_BUNDLE")
        if ca_path:
            trust_bundle = {"capath": ca_path} if os.path.isdir(ca_path) else {"cafile": ca_path}
            tls = ssl.create_default_context(**trust_bundle)
    try:
        with operation.interruptible(lambda: loop.call_soon_threadsafe(task.cancel)):
            async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as session:
                async with session.request(
                    method.upper(), url, headers=kwargs.get("headers"), json=kwargs.get("json"),
                    proxy=proxy, ssl=tls, allow_redirects=False,
                ) as upstream:
                    response = requests.Response()
                    response.status_code = upstream.status
                    response.headers = requests.structures.CaseInsensitiveDict(upstream.headers)
                    response.reason = upstream.reason
                    response.url = str(upstream.url)
                    response.encoding = upstream.charset or "utf-8"
                    response._content = await upstream.read()
                    response._content_consumed = True
                    return response
    except asyncio.CancelledError:
        operation.check()
        raise
    except asyncio.TimeoutError as exc:
        raise requests.Timeout("模型服务请求超时") from exc
    except aiohttp.ClientSSLError as exc:
        raise requests.exceptions.SSLError("模型服务证书校验失败") from exc
    except aiohttp.ClientError as exc:
        raise requests.ConnectionError("无法连接到模型服务") from exc


def request(provider: str, method: str, url: str, **kwargs: Any) -> requests.Response:
    """Issue a request through the active scope, or legacy requests helpers."""
    operation = _current_operation.get()
    if operation:
        operation.check()
        response = asyncio.run(_cancellable_request(operation, method, url, kwargs))
        operation.check()
        return response
    if is_loopback_http_url(url):
        # A loopback call stays local even when a system proxy is enabled.
        kwargs["proxies"] = {"http": "", "https": "", "all": ""}
        kwargs["allow_redirects"] = False
    if kwargs.get("allow_redirects") is False:
        kwargs.setdefault("auth", _use_explicit_headers)
    scope = _current_scope.get()
    if scope is None:
        return getattr(requests, method)(url, **kwargs)
    session = scope.session_for(provider)
    return getattr(session, method)(url, **kwargs)


__all__ = [
    "ModelConfigurationError", "OperationCancelled", "RequestCancellation", "cancellation_scope",
    "check_cancelled", "connection_scope", "is_cancellable", "operation_commit", "request",
]
