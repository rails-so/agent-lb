from __future__ import annotations

import asyncio

import pytest

from app.core.crypto import TokenEncryptor
from app.core.openai.requests import ResponsesRequest
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus, HttpBridgeSessionState
from app.db.session import SessionLocal
from app.modules.proxy._service.http_bridge.helpers import _http_bridge_payload_looks_like_full_resend
from app.modules.proxy.durable_bridge_coordinator import DurableBridgeSessionCoordinator

pytestmark = [pytest.mark.e2e, pytest.mark.asyncio]

_ACCOUNTS = ("overlap-a", "overlap-b")
_CLAIM_OWNER = {"api_key_id": None, "instance_id": "one", "lease_ttl_seconds": 60}
_TURN_OWNER = {"api_key_id": None, "lease_ttl_seconds": 60}


async def _add_accounts() -> None:
    token = TokenEncryptor().encrypt("unused")
    async with SessionLocal() as db:
        for name in _ACCOUNTS:
            db.add(
                Account(
                    id=name,
                    email=f"{name}@example.com",
                    plan_type="plus",
                    access_token_encrypted=token,
                    refresh_token_encrypted=token,
                    id_token_encrypted=token,
                    last_refresh=utcnow(),
                    status=AccountStatus.ACTIVE,
                )
            )
        await db.commit()


async def test_a_turn_registered_while_its_session_moves_account_never_deadlocks(client):
    await _add_accounts()
    coordinator = DurableBridgeSessionCoordinator(SessionLocal)

    async def claim(account_id: str):
        return await coordinator.claim_live_session(
            session_key_kind="turn_state",
            session_key_value="overlap",
            account_id=account_id,
            model="m",
            service_tier=None,
            latest_turn_state=None,
            latest_response_id=None,
            **_CLAIM_OWNER,
        )

    held = await claim(_ACCOUNTS[0])
    for number in range(1, 61):

        async def register():
            await coordinator.register_turn_state(
                session_id=held.session_id,
                owner_epoch=held.owner_epoch,
                turn_state="turn",
                **_TURN_OWNER,
            )

        await register()
        moved, *_ = await asyncio.gather(claim(_ACCOUNTS[number % 2]), register(), register())
        assert moved.account_id == _ACCOUNTS[number % 2]
        held = moved


async def test_same_instance_claim_while_previous_session_releases_keeps_ownership(client):
    await _add_accounts()
    coordinator = DurableBridgeSessionCoordinator(SessionLocal)

    async def claim(instance_id: str = "one"):
        return await coordinator.claim_live_session(
            session_key_kind="prompt_cache",
            session_key_value="reclaim-race",
            api_key_id=None,
            instance_id=instance_id,
            lease_ttl_seconds=60,
            account_id=_ACCOUNTS[0],
            model="m",
            service_tier=None,
            latest_turn_state=None,
            latest_response_id=None,
        )

    held = await claim()
    replaced = await claim()
    assert replaced.owner_instance_id == "one"
    assert replaced.owner_epoch > held.owner_epoch
    assert (
        await coordinator.release_live_session(
            session_id=held.session_id,
            owner_epoch=held.owner_epoch,
            draining=False,
        )
        is None
    )
    after_stale_release = await coordinator.lookup_request_targets(
        session_key_kind="prompt_cache",
        session_key_value="reclaim-race",
        api_key_id=None,
        turn_state=None,
        session_header=None,
        previous_response_id=None,
    )
    assert after_stale_release is not None
    assert after_stale_release.owner_instance_id == "one"
    assert after_stale_release.owner_epoch == replaced.owner_epoch
    assert after_stale_release.state == HttpBridgeSessionState.ACTIVE
    held = replaced

    for _ in range(40):
        claimed, _ = await asyncio.gather(
            claim(),
            coordinator.release_live_session(
                session_id=held.session_id,
                owner_epoch=held.owner_epoch,
                draining=False,
            ),
        )
        assert claimed.owner_instance_id == "one"
        assert claimed.owner_epoch > held.owner_epoch
        lookup = await coordinator.lookup_request_targets(
            session_key_kind="prompt_cache",
            session_key_value="reclaim-race",
            api_key_id=None,
            turn_state=None,
            session_header=None,
            previous_response_id=None,
        )
        assert lookup is not None
        assert lookup.owner_instance_id == "one"
        assert lookup.owner_epoch == claimed.owner_epoch
        assert lookup.state == HttpBridgeSessionState.ACTIVE
        held = claimed

    taken = await claim(instance_id="two")
    assert taken.owner_instance_id == "two"
    assert taken.owner_epoch == held.owner_epoch + 1


async def test_stale_renewal_does_not_adopt_newer_epoch_or_let_late_release_wipe_claim(client):
    await _add_accounts()
    coordinator = DurableBridgeSessionCoordinator(SessionLocal)

    first = await coordinator.claim_live_session(
        session_key_kind="session_header",
        session_key_value="epoch-fence",
        account_id=_ACCOUNTS[0],
        model="m",
        service_tier=None,
        latest_turn_state="turn-1",
        latest_response_id=None,
        **_CLAIM_OWNER,
    )
    second = await coordinator.claim_live_session(
        session_key_kind="session_header",
        session_key_value="epoch-fence",
        account_id=_ACCOUNTS[0],
        model="m",
        service_tier=None,
        latest_turn_state="turn-2",
        latest_response_id=None,
        **_CLAIM_OWNER,
    )
    assert second.owner_epoch == first.owner_epoch + 1

    stale_renewal = await coordinator.renew_live_session(
        session_id=first.session_id,
        owner_epoch=first.owner_epoch,
        lease_ttl_seconds=60,
        latest_turn_state="stale-turn",
    )
    assert stale_renewal is None

    stale_release = await coordinator.release_live_session(
        session_id=first.session_id,
        owner_epoch=first.owner_epoch,
        draining=False,
    )
    assert stale_release is None

    still_active = await coordinator.lookup_request_targets(
        session_key_kind="session_header",
        session_key_value="epoch-fence",
        api_key_id=None,
        turn_state=None,
        session_header=None,
        previous_response_id=None,
    )
    assert still_active is not None
    assert still_active.state == HttpBridgeSessionState.ACTIVE
    assert still_active.owner_instance_id == "one"
    assert still_active.owner_epoch == second.owner_epoch
    assert still_active.latest_turn_state == "turn-2"

    renewed = await coordinator.renew_live_session(
        session_id=second.session_id,
        owner_epoch=second.owner_epoch,
        lease_ttl_seconds=60,
        latest_turn_state="turn-2-renewed",
    )
    assert renewed is not None
    assert renewed.owner_epoch == second.owner_epoch
    assert renewed.latest_turn_state == "turn-2-renewed"

    released = await coordinator.release_live_session(
        session_id=second.session_id,
        owner_epoch=second.owner_epoch,
        draining=False,
    )
    assert released is not None
    assert released.state == HttpBridgeSessionState.CLOSED
    assert released.owner_instance_id is None

    assert (
        await coordinator.renew_live_session(
            session_id=second.session_id,
            owner_epoch=second.owner_epoch,
            lease_ttl_seconds=60,
            latest_turn_state="after-close",
        )
        is None
    )
    assert (
        await coordinator.release_live_session(
            session_id=second.session_id,
            owner_epoch=second.owner_epoch,
            draining=False,
        )
        is None
    )


async def test_an_answer_finishing_after_the_other_copy_released_the_row_is_saved(client):
    await _add_accounts()
    coordinator = DurableBridgeSessionCoordinator(SessionLocal)
    live = await coordinator.claim_live_session(
        session_key_kind="session_header",
        session_key_value="released-early",
        account_id=_ACCOUNTS[0],
        model="m",
        service_tier=None,
        latest_turn_state=None,
        latest_response_id="resp_before",
        **_CLAIM_OWNER,
    )
    row = {"session_id": live.session_id, "owner_epoch": live.owner_epoch}
    await coordinator.release_live_session(**row, draining=True)
    await coordinator.register_previous_response_id(**row, response_id="resp_after", **_TURN_OWNER)
    closed = await coordinator.release_live_session(**row, draining=False)
    assert closed is not None
    assert closed.latest_response_id == "resp_after"
    assert closed.state == HttpBridgeSessionState.CLOSED


async def test_late_completion_on_older_epoch_keeps_earlier_latest_response_id_and_resolves_alias(client):
    await _add_accounts()
    coordinator = DurableBridgeSessionCoordinator(SessionLocal)

    older = await coordinator.claim_live_session(
        session_key_kind="session_header",
        session_key_value="late-completion",
        account_id=_ACCOUNTS[0],
        model="m",
        service_tier=None,
        latest_turn_state=None,
        latest_response_id=None,
        **_CLAIM_OWNER,
    )
    await coordinator.register_previous_response_id(
        session_id=older.session_id,
        owner_epoch=older.owner_epoch,
        response_id="resp_1",
        **_TURN_OWNER,
    )

    newer = await coordinator.claim_live_session(
        session_key_kind="session_header",
        session_key_value="late-completion",
        account_id=_ACCOUNTS[0],
        model="m",
        service_tier=None,
        latest_turn_state=None,
        latest_response_id=None,
        **_CLAIM_OWNER,
    )
    assert newer.owner_epoch == older.owner_epoch + 1
    assert newer.latest_response_id == "resp_1"

    await coordinator.register_previous_response_id(
        session_id=older.session_id,
        owner_epoch=older.owner_epoch,
        response_id="resp_2_old",
        **_TURN_OWNER,
    )

    by_session = await coordinator.lookup_request_targets(
        session_key_kind="session_header",
        session_key_value="late-completion",
        api_key_id=None,
        turn_state=None,
        session_header=None,
        previous_response_id=None,
    )
    assert by_session is not None
    assert by_session.owner_epoch == newer.owner_epoch
    assert by_session.latest_response_id == "resp_1"

    by_late_alias = await coordinator.lookup_request_targets(
        session_key_kind="session_header",
        session_key_value="late-completion",
        api_key_id=None,
        turn_state=None,
        session_header=None,
        previous_response_id="resp_2_old",
    )
    assert by_late_alias is not None
    assert by_late_alias.session_id == older.session_id
    assert by_late_alias.account_id == _ACCOUNTS[0]
    assert by_late_alias.latest_response_id == "resp_1"

    full_history = ResponsesRequest(
        model="gpt-5.2",
        input=[
            {"role": "user", "content": "turn 1"},
            {"role": "assistant", "content": "answer 1"},
            {"role": "user", "content": "turn 2"},
        ],
    )
    delta_only = ResponsesRequest(model="gpt-5.2", input=[{"role": "user", "content": "turn 3"}])
    assert _http_bridge_payload_looks_like_full_resend(full_history) is True
    assert _http_bridge_payload_looks_like_full_resend(delta_only) is False

    await coordinator.register_previous_response_id(
        session_id=newer.session_id,
        owner_epoch=newer.owner_epoch,
        response_id="resp_2_new",
        **_TURN_OWNER,
    )
    await coordinator.register_previous_response_id(
        session_id=older.session_id,
        owner_epoch=older.owner_epoch,
        response_id="resp_3_old",
        **_TURN_OWNER,
    )
    after_newer_answer = await coordinator.lookup_request_targets(
        session_key_kind="session_header",
        session_key_value="late-completion",
        api_key_id=None,
        turn_state=None,
        session_header=None,
        previous_response_id=None,
    )
    assert after_newer_answer is not None
    assert after_newer_answer.latest_response_id == "resp_2_new"
