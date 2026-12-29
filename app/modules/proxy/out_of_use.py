from __future__ import annotations

import json
import logging
import time
from collections.abc import Iterable, Mapping
from pathlib import Path
from uuid import uuid4

from app.core.balancer.tiers import reserve_floors
from app.core.config.settings import get_settings
from app.core.utils.time import naive_utc_to_epoch
from app.db.models import Account, AccountStatus
from app.db.session import get_background_session
from app.modules.accounts.repository import AccountsRepository
from app.modules.accounts.subscription_status import is_subscription_usable, normalize_subscription_status

logger = logging.getLogger(__name__)

SINCE_FILE = "out-of-use.json"
WITHHELD_FILE = "withheld-providers.json"
_MAX_UNWATCHED_SECONDS = 3600
SIGNED_OUT_STATUSES = frozenset(
    {AccountStatus.REAUTH_REQUIRED, AccountStatus.EXCHANGE_UNCERTAIN, AccountStatus.DEACTIVATED}
)


def cannot_serve(account: Account) -> bool:
    return account.status in SIGNED_OUT_STATUSES or not is_subscription_usable(account)


def is_out_of_use(account: Account, now: float) -> bool:
    if account.status == AccountStatus.PAUSED:
        return False
    if cannot_serve(account) or normalize_subscription_status(account.subscription_status) == "paused":
        return True
    foreign = account.owner_instance not in (None, get_settings().local_instance_id)
    return foreign and account.access_expires_at is not None and naive_utc_to_epoch(account.access_expires_at) <= now


def _path(name: str) -> Path:
    return get_settings().data_dir / name


def _write(name: str, value: object) -> None:
    path = _path(name)
    draft = path.with_name(f"{name}.{uuid4().hex}")
    draft.write_text(json.dumps(value))
    draft.replace(path)


def out_of_use_since() -> Mapping[str, float]:
    path = _path(SINCE_FILE)
    try:
        if time.time() - path.stat().st_mtime > _MAX_UNWATCHED_SECONDS:
            return {}
        return {str(account_id): float(since) for account_id, since in json.loads(path.read_text()).items()}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        logger.warning("Out-of-use dates are unreadable; starting over error_type=%s", type(exc).__name__)
        return {}


def withheld_providers() -> frozenset[str] | None:
    if not get_settings().federation_peer_url:
        return frozenset()
    try:
        value = json.loads(_path(WITHHELD_FILE).read_text())
    except (OSError, ValueError):
        return None
    return frozenset(value) if isinstance(value, list) else None


def record_withheld_providers(providers: Iterable[str] | None) -> None:
    if reserve_floors():
        _write(WITHHELD_FILE, None if providers is None else sorted(providers))


async def record_out_of_use() -> None:
    if not reserve_floors():
        return
    now = time.time()
    async with get_background_session() as session:
        accounts = await AccountsRepository(session).list_accounts()
        out = [account.id for account in accounts if is_out_of_use(account, now)]
    known = out_of_use_since()
    _write(SINCE_FILE, {account_id: known.get(account_id, now) for account_id in out})
