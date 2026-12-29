from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path

from app.core.balancer.tiers import reserve_floors
from app.core.config.settings import get_settings
from app.core.providers import normalize_provider_name
from app.core.utils.time import naive_utc_to_epoch
from app.db.models import Account, AccountStatus
from app.db.session import get_background_session
from app.modules.accounts.repository import AccountsRepository
from app.modules.accounts.subscription_status import is_subscription_usable, normalize_subscription_status

logger = logging.getLogger(__name__)

SIGNED_OUT_STATUSES = frozenset(
    {AccountStatus.REAUTH_REQUIRED, AccountStatus.EXCHANGE_UNCERTAIN, AccountStatus.DEACTIVATED}
)


@dataclass(frozen=True, slots=True)
class OutOfUse:
    since: Mapping[str, float] = field(default_factory=dict)
    withheld_providers: frozenset[str] = frozenset()


_cached: tuple[Path, int, OutOfUse] | None = None


def cannot_serve(account: Account) -> bool:
    return account.status in SIGNED_OUT_STATUSES or not is_subscription_usable(account)


def is_out_of_use(account: Account, now: float) -> bool:
    if account.status == AccountStatus.PAUSED:
        return False
    if cannot_serve(account) or normalize_subscription_status(account.subscription_status) == "paused":
        return True
    foreign = account.owner_instance not in (None, get_settings().local_instance_id)
    return foreign and account.access_expires_at is not None and naive_utc_to_epoch(account.access_expires_at) <= now


def withheld_providers(accounts: Iterable[Account], sent_ids: set[str]) -> set[str]:
    now = time.time()
    return {
        normalize_provider_name(account.provider)
        for account in accounts
        if account.id not in sent_ids and account.status != AccountStatus.PAUSED and not is_out_of_use(account, now)
    }


def _path() -> Path:
    return get_settings().data_dir / "out-of-use.json"


def load_out_of_use() -> OutOfUse:
    global _cached
    path = _path()
    try:
        stamp = path.stat().st_mtime_ns
        if _cached is not None and _cached[:2] == (path, stamp):
            return _cached[2]
        raw = json.loads(path.read_text())
        state = OutOfUse(
            {str(account_id): float(since) for account_id, since in raw["since"].items()},
            frozenset(raw["withheld_providers"]),
        )
    except FileNotFoundError:
        return OutOfUse()
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        logger.warning("Out-of-use state is unreadable; starting over", exc_info=True)
        return OutOfUse()
    _cached = (path, stamp, state)
    return state


def _save(state: OutOfUse) -> None:
    if state == load_out_of_use():
        return
    path = _path()
    draft = path.with_name(f"{path.name}.{os.getpid()}")
    draft.write_text(json.dumps({"since": dict(state.since), "withheld_providers": sorted(state.withheld_providers)}))
    draft.replace(path)


def record_withheld_providers(providers: Iterable[str]) -> None:
    if reserve_floors():
        _save(replace(load_out_of_use(), withheld_providers=frozenset(providers)))


async def record_out_of_use() -> None:
    if not reserve_floors():
        return
    now = time.time()
    async with get_background_session() as session:
        accounts = await AccountsRepository(session).list_accounts()
        out = [account.id for account in accounts if is_out_of_use(account, now)]
    known = load_out_of_use()
    _save(replace(known, since={account_id: known.since.get(account_id, now) for account_id in out}))
