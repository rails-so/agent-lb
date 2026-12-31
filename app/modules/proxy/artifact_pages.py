from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import aiohttp
from fastapi import APIRouter, Depends, Security
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app.core.auth.dependencies import validate_proxy_api_key
from app.core.clients.http import lease_http_session
from app.core.config.settings import get_settings
from app.core.providers import ANTHROPIC_PROVIDER_NAME
from app.core.utils.request_id import ensure_request_id
from app.db.models import Account, AccountStatus
from app.dependencies import AnthropicProxyContext, get_anthropic_proxy_context
from app.modules.api_keys.service_data import ApiKeyData
from app.modules.proxy.anthropic_errors import anthropic_proxy_error_response
from app.modules.proxy.anthropic_proxy_error import AnthropicProxyError
from app.modules.proxy.anthropic_transport import upstream_base_url

MAX_HTML_CHARS = 8 * 1024 * 1024
_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_PRIVATE = "owner"
_NAME = "agent-lb/artifacts"
_MARK = "\n<!-- published through agent-lb -->"
_USABLE = frozenset(
    {AccountStatus.ACTIVE, AccountStatus.PAUSED, AccountStatus.RATE_LIMITED, AccountStatus.QUOTA_EXCEEDED}
)

artifact_pages_router = APIRouter(prefix="/v1/artifacts")


class NewPage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    html: str = Field(min_length=1, max_length=MAX_HTML_CHARS)
    title: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=500)
    icon: str | None = Field(default=None, max_length=40)


class ChangedPage(NewPage):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    version: str = Field(min_length=1, max_length=100)


def page_uuid(value: str) -> UUID:
    try:
        return UUID(value)
    except ValueError:
        pass
    number = 0
    for letter in value:
        if letter not in _ALPHABET or number >= 1 << 128:
            raise AnthropicProxyError(400, "Not a page id", code="invalid_page_id")
        number = number * 58 + _ALPHABET.index(letter)
    if not value or number >= 1 << 128:
        raise AnthropicProxyError(400, "Not a page id", code="invalid_page_id")
    return UUID(int=number)


@dataclass(frozen=True, slots=True)
class _Reply:
    status: int
    body: bytes

    def json(self) -> dict[str, Any]:
        try:
            value = json.loads(self.body)
        except ValueError:
            value = None
        if not isinstance(value, dict):
            raise AnthropicProxyError(502, "The page service sent an unreadable answer", code="upstream_error")
        return value


class ArtifactPages:
    def __init__(self, context: AnthropicProxyContext) -> None:
        self._service = context.service

    async def _account(self) -> Account:
        async with self._service._repo_factory() as repos:
            account = await repos.accounts.get_by_id(get_settings().anthropic_frame_account_id)
            if account is not None:
                repos.accounts.session.expunge(account)
        if account is None or account.provider != ANTHROPIC_PROVIDER_NAME or account.status not in _USABLE:
            raise AnthropicProxyError(
                503,
                "The account that owns pages is not available; check AGENT_LB_ANTHROPIC_FRAME_ACCOUNT_ID",
                code="artifact_account_unavailable",
            )
        return account

    async def _call(self, account: Account, method: str, path: str, body: dict[str, Any] | None = None) -> dict:
        url = upstream_base_url(ANTHROPIC_PROVIDER_NAME).rstrip("/") + path
        rejected: str | None = None
        reply = _Reply(502, b"")
        for _ in range(2):
            token = await self._service._fresh_access_token(account, rejected_access_token=rejected)
            headers = {
                "authorization": f"Bearer {token}",
                "anthropic-beta": "oauth-2025-04-20",
                "accept": "application/json",
                "user-agent": _NAME,
                "x-frame-cp": "go",
            }
            reply = await self._fetch(method, url, headers, body)
            if reply.status != 401:
                break
            rejected = token
        if reply.status == 404:
            raise AnthropicProxyError(404, "No such page on the owning account", code="page_not_found")
        if reply.status >= 400:
            raise AnthropicProxyError(
                429 if reply.status == 429 else 502,
                f"The page service answered {reply.status}",
                code="rate_limit_error" if reply.status == 429 else "upstream_error",
            )
        return reply.json()

    async def _fetch(
        self, method: str, url: str, headers: dict[str, str], body: dict[str, Any] | None = None
    ) -> _Reply:
        try:
            async with (
                lease_http_session() as session,
                session.request(
                    method,
                    url,
                    headers=headers,
                    json=body,
                    timeout=aiohttp.ClientTimeout(total=30),
                    allow_redirects=False,
                ) as response,
            ):
                return _Reply(response.status, await response.read())
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise AnthropicProxyError(502, "The page service could not be reached", code="upstream_error") from exc

    async def _live(self, account: Account, page: UUID) -> dict[str, Any]:
        live = await self._call(account, "GET", f"/api/frame/{page}")
        perm = live.get("perm")
        if not isinstance(perm, dict) or perm.get("role") != _PRIVATE:
            raise AnthropicProxyError(404, "No such page on the owning account", code="page_not_found")
        return live

    async def publish(self, account: Account, page: NewPage) -> dict[str, Any]:
        return self._answer(await self._deploy(account, page))

    async def update(self, account: Account, page_id: UUID, page: ChangedPage) -> dict[str, Any]:
        live = await self._live(account, page_id)
        await self._html(page_id, live)
        if live["perm"].get("mode") != _PRIVATE:
            raise AnthropicProxyError(
                409, "This page has been shared, so only its owner updates it", code="page_is_shared"
            )
        if live.get("ver") != page.version:
            raise AnthropicProxyError(
                409, f"The page changed since you read it; its version is {live.get('ver')}", code="page_changed"
            )
        extra = {"slug": str(page_id), "force": True, "title": page.title or live.get("title")}
        return self._answer(await self._deploy(account, page, extra))

    async def _deploy(self, account: Account, page: NewPage, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        body = {"title": page.title, "description": page.description, "icon": page.icon, "content": page.html + _MARK}
        body = {
            key: value for key, value in {**body, **(extra or {}), "template": "plain"}.items() if value is not None
        }
        return await self._call(account, "POST", f"/api/frame/deploy/direct?attempt_id={uuid4()}", body)

    async def _html(self, page_id: UUID, live: dict[str, Any]) -> str:
        address = get_settings().artifact_content_url.format(id=page_id, version=live.get("ver"))
        view = {"x-frame-asset-token": str(live.get("assetToken", "")), "user-agent": _NAME}
        reply = await self._fetch("GET", address, view)
        if reply.status != 200:
            raise AnthropicProxyError(502, f"The page content answered {reply.status}", code="upstream_error")
        html = reply.body.decode("utf-8", errors="replace").rstrip()
        if not html.endswith(_MARK):
            raise AnthropicProxyError(404, "No such page was published through this route", code="page_not_found")
        return html.removesuffix(_MARK)

    async def read(self, account: Account, page_id: UUID) -> dict[str, Any]:
        live = await self._live(account, page_id)
        return {
            "id": str(page_id),
            "url": _page_url(page_id),
            "title": live.get("title"),
            "version": live.get("ver"),
            "private": live["perm"].get("mode") == _PRIVATE,
            "html": await self._html(page_id, live),
        }

    def _answer(self, deployed: dict[str, Any]) -> dict[str, Any]:
        page_id = page_uuid(str(deployed.get("slug", "")))
        return {
            "id": str(page_id),
            "url": _page_url(page_id),
            "title": deployed.get("title"),
            "version": deployed.get("version"),
            "private": deployed.get("public") is False and deployed.get("read") == _PRIVATE,
        }

    async def log(self, account: Account | None, api_key: ApiKeyData | None, started: float, error: str | None) -> None:
        await self._service._persist_request_log(
            account=account,
            provider_name=ANTHROPIC_PROVIDER_NAME,
            request_id=ensure_request_id(None),
            model="artifact",
            started_at=started,
            status="error" if error else "success",
            error_code=error,
            api_key=api_key,
            session_id=None,
            useragent=None,
            useragent_group=None,
            request_kind="frame",
        )


def _page_url(page_id: UUID) -> str:
    number, letters = page_id.int, ""
    while number:
        number, rest = divmod(number, 58)
        letters = _ALPHABET[rest] + letters
    return f"https://claude.ai/artifact/{letters}"


async def _run(context: AnthropicProxyContext, api_key: ApiKeyData | None, work) -> JSONResponse:
    pages = ArtifactPages(context)
    started = time.monotonic()
    account: Account | None = None
    error: str | None = "interrupted"
    try:
        account = await pages._account()
        answer = await work(pages, account)
        error = None
        return JSONResponse(answer)
    except AnthropicProxyError as exc:
        error = exc.code
        return anthropic_proxy_error_response(exc)
    finally:
        await pages.log(account, api_key, started, error)


@artifact_pages_router.post("", response_model=None)
async def publish_page(
    page: NewPage,
    context: AnthropicProxyContext = Depends(get_anthropic_proxy_context),
    api_key: ApiKeyData | None = Security(validate_proxy_api_key),
) -> JSONResponse:
    return await _run(context, api_key, lambda pages, account: pages.publish(account, page))


@artifact_pages_router.put("/{page_id}", response_model=None)
async def update_page(
    page_id: str,
    page: ChangedPage,
    context: AnthropicProxyContext = Depends(get_anthropic_proxy_context),
    api_key: ApiKeyData | None = Security(validate_proxy_api_key),
) -> JSONResponse:
    async def work(pages: ArtifactPages, account: Account) -> dict[str, Any]:
        return await pages.update(account, page_uuid(page_id), page)

    return await _run(context, api_key, work)


@artifact_pages_router.get("/{page_id}", response_model=None)
async def read_page(
    page_id: str,
    context: AnthropicProxyContext = Depends(get_anthropic_proxy_context),
    api_key: ApiKeyData | None = Security(validate_proxy_api_key),
) -> JSONResponse:
    async def work(pages: ArtifactPages, account: Account) -> dict[str, Any]:
        return await pages.read(account, page_uuid(page_id))

    return await _run(context, api_key, work)
