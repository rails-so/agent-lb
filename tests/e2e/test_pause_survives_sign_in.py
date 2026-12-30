from __future__ import annotations

import json
import threading
import time
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import pytest_asyncio
from sqlalchemy import update

from app.core.auth.refresh import RefreshError
from app.core.clients.http import close_http_client, init_http_client
from app.core.config.settings import get_settings
from app.core.crypto import TokenEncryptor
from app.core.utils.time import utcnow
from app.db.account_state_models import AccountExchangeIntent
from app.db.models import Account, AccountStatus
from app.db.session import get_background_session
from app.modules.account_schedule.repository import AccountScheduleRepository
from app.modules.account_schedule.scheduler import resume_due_accounts_once
from app.modules.accounts.auth_manager import AuthManager
from app.modules.accounts.repository import AccountsRepository
from app.modules.oauth.account_bind import load_expected_account, save_signed_in_account
from app.modules.oauth.durable import DurableOAuthFlows
from app.modules.oauth.state import OAuthState

pytestmark = pytest.mark.asyncio

SEAT = "seat-one"
WHY = "kept for its owner"


class SignInServer(BaseHTTPRequestHandler):
    answer: tuple[int, dict] = (200, {})

    def log_message(self, format: str, *args: object) -> None:
        return

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers.get("content-length", "0")))
        status, document = self.answer
        body = json.dumps(document).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


RENEWED = (200, {"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 3600})
DEAD = (400, {"error": "invalid_grant", "error_description": "refresh token is no longer valid"})
BROKEN = (502, {"error": "bad gateway"})
BUSY = (429, {"error": "rate_limited"})


@pytest_asyncio.fixture(name="sign_in")
async def sign_in_server(monkeypatch):
    server = ThreadingHTTPServer(("127.0.0.1", 0), SignInServer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("AGENT_LB_ANTHROPIC_OAUTH_TOKEN_URL", f"http://127.0.0.1:{server.server_port}/token")
    get_settings.cache_clear()
    await init_http_client()
    yield SignInServer
    await close_http_client()
    server.shutdown()
    monkeypatch.undo()
    get_settings.cache_clear()


def signed_in(account_id: str = SEAT, refresh: str = "refresh") -> Account:
    encryptor = TokenEncryptor()
    return Account(
        id=account_id,
        email="seat@example.invalid",
        provider="anthropic",
        plan_type="claude",
        chatgpt_account_id="upstream-one",
        access_token_encrypted=encryptor.encrypt("access"),
        refresh_token_encrypted=encryptor.encrypt(refresh),
        last_refresh=utcnow(),
        access_expires_at=utcnow() + timedelta(hours=1),
        status=AccountStatus.ACTIVE,
    )


async def add(status: AccountStatus = AccountStatus.PAUSED, reason: str | None = WHY) -> None:
    async with get_background_session() as session:
        account = signed_in()
        account.status, account.deactivation_reason = status, reason
        session.add(account)
        await session.commit()


async def state() -> tuple[AccountStatus, str | None]:
    async with get_background_session() as session:
        account = await session.get(Account, SEAT)
        assert account is not None
        return account.status, account.deactivation_reason


async def renew(sign_in, answer) -> None:
    sign_in.answer = answer
    async with get_background_session() as session:
        repo = AccountsRepository(session)
        account = await repo.get_by_id(SEAT)
        assert account is not None
        if answer == RENEWED:
            await AuthManager(repo).refresh_account(account)
        else:
            with pytest.raises(RefreshError):
                await AuthManager(repo).refresh_account(account)


async def sign_in_again(*, bound: bool) -> None:
    async with get_background_session() as session:
        repo = AccountsRepository(session)
        if not bound:
            await save_signed_in_account(repo, signed_in(refresh="fresh"), None, flow_id="unbound")
            return
        expected = await load_expected_account(repo, SEAT, "anthropic")
        flows = DurableOAuthFlows(TokenEncryptor())
        flow_id = f"flow-{time.time_ns()}"
        now = time.time()
        await flows.insert(
            OAuthState(
                flow_id=flow_id,
                method="browser",
                provider="anthropic",
                state_token=flow_id,
                started_at=now,
                expires_at=now + 600,
                expected_account=expected,
            )
        )
        assert await flows.claim(flow_id)
        await save_signed_in_account(repo, signed_in(refresh="fresh"), expected, flow_id=flow_id)


async def allow_replay() -> None:
    async with get_background_session() as session:
        await session.execute(update(AccountExchangeIntent).values(started_at=utcnow() - timedelta(hours=1)))
        await session.commit()
        assert await AccountsRepository(session).clear_exchange_intent(SEAT, 0) is True


async def test_renewed_sign_in_keeps_the_pause(db_setup, sign_in):
    await add()
    await renew(sign_in, RENEWED)
    assert await state() == (AccountStatus.PAUSED, WHY)


@pytest.mark.parametrize("bound", [True, False])
async def test_dead_sign_in_comes_back_paused(db_setup, sign_in, bound):
    await add()
    await renew(sign_in, DEAD)
    assert (await state())[0] == AccountStatus.REAUTH_REQUIRED
    await sign_in_again(bound=bound)
    assert await state() == (AccountStatus.PAUSED, WHY)


@pytest.mark.parametrize("bound", [True, False])
async def test_new_sign_in_on_a_paused_account_keeps_the_pause(db_setup, sign_in, bound):
    await add(reason=None)
    await sign_in_again(bound=bound)
    assert await state() == (AccountStatus.PAUSED, None)


@pytest.mark.parametrize("second", [RENEWED, BUSY])
async def test_unclear_renewal_comes_back_paused(db_setup, sign_in, second):
    await add()
    await renew(sign_in, BROKEN)
    assert (await state())[0] == AccountStatus.EXCHANGE_UNCERTAIN
    await allow_replay()
    assert await state() == (AccountStatus.PAUSED, WHY)
    await renew(sign_in, second)
    assert await state() == (AccountStatus.PAUSED, WHY)


async def test_unclear_then_dead_sign_in_comes_back_paused(db_setup, sign_in):
    await add()
    await renew(sign_in, BROKEN)
    await allow_replay()
    await renew(sign_in, DEAD)
    await sign_in_again(bound=True)
    assert await state() == (AccountStatus.PAUSED, WHY)


async def test_accounts_that_were_not_paused_come_back_active(db_setup, sign_in):
    await add(AccountStatus.ACTIVE, None)
    await renew(sign_in, DEAD)
    await sign_in_again(bound=True)
    assert await state() == (AccountStatus.ACTIVE, None)
    await renew(sign_in, BROKEN)
    await allow_replay()
    await renew(sign_in, RENEWED)
    assert await state() == (AccountStatus.ACTIVE, None)


@pytest.mark.parametrize("bound", [True, False])
async def test_new_sign_in_ends_a_pause_for_an_empty_balance(db_setup, sign_in, bound):
    await add(reason="balance_exhausted: 1113")
    await sign_in_again(bound=bound)
    assert await state() == (AccountStatus.ACTIVE, None)


async def test_resume_that_falls_due_while_signed_out_ends_the_pause(db_setup, sign_in):
    await add()
    await renew(sign_in, DEAD)
    async with get_background_session() as session:
        await AccountScheduleRepository(session).set_resume_at(SEAT, utcnow() - timedelta(minutes=1))
    await resume_due_accounts_once()
    assert (await state())[0] == AccountStatus.REAUTH_REQUIRED
    await sign_in_again(bound=True)
    assert await state() == (AccountStatus.ACTIVE, None)


async def test_resume_by_hand_ends_the_pause_for_good(async_client, sign_in):
    await add()
    await renew(sign_in, DEAD)
    await sign_in_again(bound=True)
    assert (await async_client.post(f"/api/accounts/{SEAT}/reactivate")).status_code == 200
    await renew(sign_in, DEAD)
    await sign_in_again(bound=True)
    assert await state() == (AccountStatus.ACTIVE, None)


async def test_an_old_pause_does_not_return_after_the_account_was_active(db_setup, sign_in):
    await add()
    await renew(sign_in, DEAD)
    async with get_background_session() as session:
        await session.execute(update(Account).values(status=AccountStatus.ACTIVE, deactivation_reason=None))
        await session.commit()
    await renew(sign_in, DEAD)
    await sign_in_again(bound=True)
    assert await state() == (AccountStatus.ACTIVE, None)
