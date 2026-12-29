from __future__ import annotations

from app.core.balancer.tiers import reserve_floors
from app.db.models import Account, AccountStatus
from app.db.session import get_background_session
from app.modules.accounts.repository import AccountsRepository
from app.modules.proxy.last_resort import held_reserve_ids
from app.modules.proxy.reserve_floor import floor_block
from app.modules.usage.repository import UsageRepository


async def kept_for_owner(account: Account) -> bool:
    if account.id not in reserve_floors() or account.status != AccountStatus.ACTIVE:
        return False
    async with get_background_session() as session:
        repo = UsageRepository(session)
        readings = [await repo.latest_entry_for_account(account.id, window=name) for name in ("primary", "secondary")]
        if floor_block(account.id, readings) is not None:
            return True
        peers = [
            peer for peer in await AccountsRepository(session).list_accounts() if peer.provider == account.provider
        ]
        weekly = await repo.latest_by_account(window="secondary", account_ids=[peer.id for peer in peers])
        return account.id in held_reserve_ids(peers, weekly)
