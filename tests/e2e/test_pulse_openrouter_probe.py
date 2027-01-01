from __future__ import annotations

import pytest

from app.core.clients.http import close_http_client
from app.db.models import Account
from app.modules.accounts.pulse_backend import default_probe_sender


@pytest.mark.e2e
async def test_default_probe_sender_resolves_openrouter_base_url() -> None:
    await close_http_client()
    account = Account(
        id="openrouter-probe-test",
        provider="openrouter",
        email="openrouter@example.invalid",
        plan_type="openrouter",
        access_token_encrypted=b"unused",
        refresh_token_encrypted=b"unused",
    )
    with pytest.raises(RuntimeError, match="HTTP client not initialized"):
        await default_probe_sender(account, "fake-token")
