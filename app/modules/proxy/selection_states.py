from __future__ import annotations

from app.core.balancer import AccountState
from app.db.models import Account
from app.modules.proxy.caller_policy import CallerSelectionPolicy
from app.modules.proxy.load_balancer_policy import SelectionInputs
from app.modules.proxy.load_balancer_state import _build_states
from app.modules.proxy.runtime_state import RuntimeState


def states_from_inputs(
    inputs: SelectionInputs,
    runtime: dict[str, RuntimeState],
    *,
    ignore_primary_quota_account_ids: frozenset[str] = frozenset(),
    burn_first_account_ids: frozenset[str] = frozenset(),
    sticky_key: str | None = None,
    caller_policy: CallerSelectionPolicy | None = None,
) -> tuple[list[AccountState], dict[str, Account]]:
    return _build_states(
        accounts=inputs.accounts,
        latest_primary=inputs.latest_primary,
        latest_secondary=inputs.latest_secondary,
        latest_monthly=inputs.latest_monthly,
        runtime=runtime,
        routing_policy_override=inputs.routing_policy_override,
        ignore_standard_quota_account_ids=inputs.ignore_standard_quota_account_ids,
        held_reserve_account_ids=inputs.held_reserve_account_ids,
        ignore_primary_quota_account_ids=ignore_primary_quota_account_ids,
        burn_first_account_ids=burn_first_account_ids,
        sticky_key=sticky_key,
        caller_policy=caller_policy,
    )
