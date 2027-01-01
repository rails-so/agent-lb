from __future__ import annotations

import pytest

from app.core.config.settings import Settings

pytestmark = pytest.mark.integration


async def _put(client, **changes):
    return await client.put("/api/settings", json=changes)


async def test_partial_settings_update_changes_only_named_fields(async_client):
    before = (await async_client.get("/api/settings")).json()
    saved = await _put(async_client, routingStrategy="round_robin", teamPublicBaseUrl="https://team.example")
    assert saved.status_code == 200
    assert saved.json() == before | {"routingStrategy": "round_robin", "teamPublicBaseUrl": "https://team.example"}

    untouched = await _put(async_client, routingStrategy=None)
    assert untouched.json() == saved.json()
    cleared = await _put(async_client, teamPublicBaseUrl=None)
    assert cleared.json() == saved.json() | {"teamPublicBaseUrl": None}
    assert (await async_client.get("/api/settings")).json() == cleared.json()


async def test_single_account_is_kept_until_it_is_cleared(async_client):
    chosen = await _put(async_client, routingStrategy="single_account", singleAccountId="account-a")
    assert chosen.json()["singleAccountId"] == "account-a"
    assert (await _put(async_client, dashboardSessionTtlSeconds=7200)).json()["singleAccountId"] == "account-a"
    assert (await _put(async_client, singleAccountId=None)).json()["singleAccountId"] is None


async def test_sticky_thresholds_move_together_and_conflicts_are_refused(async_client):
    moved = (await _put(async_client, stickyReallocationBudgetThresholdPct=80)).json()
    assert moved["stickyReallocationPrimaryBudgetThresholdPct"] == 80
    refused = await _put(
        async_client,
        stickyReallocationBudgetThresholdPct=60,
        stickyReallocationPrimaryBudgetThresholdPct=65,
    )
    assert refused.status_code == 400
    assert (await async_client.get("/api/settings")).json() == moved


async def test_second_factor_cannot_be_required_before_it_exists(async_client):
    assert (await _put(async_client, totpRequiredOnLogin=True)).status_code == 400
    assert (await async_client.get("/api/settings")).json()["totpRequiredOnLogin"] is False


async def test_removed_upstream_proxy_settings_fields_are_ignored(async_client):
    before = (await async_client.get("/api/settings")).json()
    assert "upstreamProxyRoutingEnabled" not in before
    assert "upstreamProxyDefaultPoolId" not in before

    saved = await _put(
        async_client,
        upstreamProxyRoutingEnabled=True,
        upstreamProxyDefaultPoolId="legacy-pool",
        routingStrategy="round_robin",
    )
    assert saved.status_code == 200
    body = saved.json()
    assert "upstreamProxyRoutingEnabled" not in body
    assert "upstreamProxyDefaultPoolId" not in body
    assert body == before | {"routingStrategy": "round_robin"}


def test_removed_conversation_archive_env_vars_are_ignored(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_LB_CONVERSATION_ARCHIVE_ENABLED", "true")
    monkeypatch.setenv("AGENT_LB_CONVERSATION_ARCHIVE_DIR", str(tmp_path / "archive"))
    monkeypatch.setenv("AGENT_LB_CONVERSATION_ARCHIVE_QUEUE_MAX_BYTES", "1048576")

    loaded = Settings()
    assert not hasattr(loaded, "conversation_archive_enabled")
    assert not hasattr(loaded, "conversation_archive_dir")
    assert not hasattr(loaded, "conversation_archive_queue_max_bytes")
