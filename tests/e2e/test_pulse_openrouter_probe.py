from __future__ import annotations

import base64
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import pytest

from app.core.crypto import TokenEncryptor
from app.core.utils.time import naive_utc_to_epoch, to_utc_naive, utcnow
from app.db.models import Account, AccountStatus
from app.db.session import SessionLocal
from app.modules.accounts.pulse import AccountPulseScheduler
from app.modules.accounts.repository import AccountsRepository


def _jwt_with_exp(exp: int) -> str:
    body = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode("utf-8")).rstrip(b"=").decode("ascii")
    return f"header.{body}.sig"


@pytest.mark.e2e
async def test_pulse_skips_openrouter_and_probes_ordinary_account(db_setup) -> None:
    del db_setup
    now = utcnow()
    future_exp = int((datetime.now(timezone.utc) + timedelta(hours=2)).timestamp())
    past_reset = naive_utc_to_epoch(to_utc_naive(now)) - 60
    encryptor = TokenEncryptor()

    openrouter_active = Account(
        id="acc-openrouter-active",
        provider="openrouter",
        email="or-active@example.invalid",
        plan_type="openrouter",
        access_token_encrypted=encryptor.encrypt("sk-or-active"),
        refresh_token_encrypted=encryptor.encrypt("sk-or-active"),
        last_refresh=now,
        status=AccountStatus.ACTIVE,
    )
    openrouter_limited = Account(
        id="acc-openrouter-limited",
        provider="openrouter",
        email="or-limited@example.invalid",
        plan_type="openrouter",
        access_token_encrypted=encryptor.encrypt("sk-or-limited"),
        refresh_token_encrypted=encryptor.encrypt("sk-or-limited"),
        last_refresh=now,
        status=AccountStatus.RATE_LIMITED,
        reset_at=past_reset,
    )
    openai_active = Account(
        id="acc-openai-active",
        provider="openai",
        chatgpt_account_id="chatgpt-openai-active",
        email="openai@example.invalid",
        plan_type="plus",
        access_token_encrypted=encryptor.encrypt(_jwt_with_exp(future_exp)),
        refresh_token_encrypted=encryptor.encrypt("refresh-openai"),
        last_refresh=now,
        status=AccountStatus.ACTIVE,
    )

    async with SessionLocal() as session:
        repo = AccountsRepository(session)
        await repo.upsert(openrouter_active)
        await repo.upsert(openrouter_limited)
        await repo.upsert(openai_active)

    probed: list[str] = []

    async def recording_probe_sender(account: Account, access_token: str) -> tuple[int, str | None]:
        del access_token
        probed.append(account.id)
        return 200, None

    @asynccontextmanager
    async def repo_factory():
        async with SessionLocal() as session:
            yield AccountsRepository(session)

    scheduler = AccountPulseScheduler(
        interval_seconds=21600,
        enabled=True,
        concurrency=2,
        jitter_seconds=0.0,
        repo_factory=repo_factory,
        probe_sender=recording_probe_sender,
        now=lambda: now,
    )

    await scheduler.pulse_once()
    await scheduler.recovery_pulse_once()

    assert probed == ["acc-openai-active"]

    async with SessionLocal() as session:
        repo = AccountsRepository(session)
        reloaded_active = await repo.get_by_id("acc-openrouter-active")
        reloaded_limited = await repo.get_by_id("acc-openrouter-limited")
        assert reloaded_active is not None
        assert reloaded_active.status == AccountStatus.ACTIVE
        assert reloaded_limited is not None
        assert reloaded_limited.status == AccountStatus.RATE_LIMITED
        assert reloaded_limited.reset_at == past_reset
