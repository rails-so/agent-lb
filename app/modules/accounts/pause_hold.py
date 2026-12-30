from __future__ import annotations

from typing import Any

from sqlalchemy import and_, case, literal, or_

from app.db.models import Account, AccountStatus

BALANCE_PAUSE = "balance_exhausted:"
SIGNED_OUT = (AccountStatus.REAUTH_REQUIRED, AccountStatus.EXCHANGE_UNCERTAIN, AccountStatus.DEACTIVATED)

_paused = Account.status == AccountStatus.PAUSED
_paused_by_choice = and_(
    _paused, or_(Account.deactivation_reason.is_(None), Account.deactivation_reason.not_like(f"{BALANCE_PAUSE}%"))
)
_held = and_(Account.pause_held, Account.status.in_(SIGNED_OUT))


def remember_pause() -> dict[str, Any]:
    return {
        "pause_held": or_(_paused_by_choice, _held),
        "pause_reason": case(
            (_paused_by_choice, Account.deactivation_reason), (_held, Account.pause_reason), else_=None
        ),
    }


def active_unless_paused(*, new_sign_in: bool = False) -> dict[str, Any]:
    paused = _paused_by_choice if new_sign_in else _paused
    return {
        "status": case(
            (or_(paused, _held), literal(AccountStatus.PAUSED, Account.status.type)),
            else_=literal(AccountStatus.ACTIVE, Account.status.type),
        ),
        "deactivation_reason": case((paused, Account.deactivation_reason), (_held, Account.pause_reason), else_=None),
        "pause_held": False,
        "pause_reason": None,
    }


def keep_pause(target: Account, source: Account) -> bool:
    if source.status in SIGNED_OUT:
        if target.status == AccountStatus.PAUSED and not (target.deactivation_reason or "").startswith(BALANCE_PAUSE):
            target.pause_held, target.pause_reason = True, target.deactivation_reason
        return False
    held = bool(target.pause_held) and target.status in SIGNED_OUT
    reason = target.pause_reason if held else target.deactivation_reason
    target.pause_held, target.pause_reason = False, None
    if not held and (target.status != AccountStatus.PAUSED or (reason or "").startswith(BALANCE_PAUSE)):
        return False
    target.status = AccountStatus.PAUSED
    target.deactivation_reason = reason
    return True
