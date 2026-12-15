"""Setup and login endpoints, isolated from normal translation requests."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any, Callable, MutableMapping

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, SecretStr

from app.services import quick_connect, settings
from app.services.model_operations import ID_PATTERN, foreground_operation
from app.services.provider_login import ProviderLogin
from translation.models.providers import is_loopback_http_url


class QuickConnection(BaseModel):
    operation_id: str | None = Field(default=None, pattern=ID_PATTERN)
    preset: str = Field(max_length=64)
    base_url: str = Field(default="", max_length=2048)
    model: str = Field(default="", max_length=520)
    api_key: SecretStr = SecretStr("")


class LoginSession(BaseModel):
    login_id: str = Field(min_length=20, max_length=128)


def _local_origin(request: Request) -> None:
    host = request.headers.get("host", "")
    origin = request.headers.get("origin")
    if (not is_loopback_http_url(f"{request.url.scheme}://{host}")
            or request.headers.get("sec-fetch-site") == "cross-site"
            or (origin and origin != f"{request.url.scheme}://{host}")):
        raise HTTPException(403, "请从本机运行的翻译工具打开模型设置")


def create_router(
    tasks: Callable[[], MutableMapping[str, Any]], check_idle: Callable[[], None], *, login: ProviderLogin | None = None,
) -> APIRouter:
    login = login or ProviderLogin()

    @asynccontextmanager
    async def lifespan(_app):
        try:
            yield
        finally:
            login.close()

    router = APIRouter(prefix="/api/settings", lifespan=lifespan, dependencies=[Depends(_local_origin)])

    @router.post("/quick-connect")
    def quick(req: QuickConnection):
        check_idle()
        with foreground_operation(req.operation_id):
            return quick_connect.connect(
                req.preset, tasks(), base_url=req.base_url, model=req.model, api_key=req.api_key.get_secret_value(),
            )

    @router.post("/login/start")
    def start():
        check_idle()
        settings._require_profile_change_allowed(tasks())
        try:
            return login.start()
        except OSError as exc:
            raise HTTPException(503, "本机授权回调启动失败，请重试或使用 API 密钥") from exc

    @router.post("/login/status")
    def status(req: LoginSession):
        return login.poll(req.login_id)

    @router.post("/login/finish")
    def finish(req: LoginSession):
        check_idle()
        settings._require_profile_change_allowed(tasks())
        try:
            key = login.consume(req.login_id)
        except ValueError as exc:
            raise HTTPException(409, "授权已失效或尚未完成，请重新登录") from exc
        return quick_connect.connect("openrouter", tasks(), api_key=key, from_login=True)

    @router.post("/login/cancel")
    def cancel(req: LoginSession):
        login.cancel(req.login_id)
        return {"ok": True}

    return router
