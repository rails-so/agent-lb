from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261231_010000_add_account_data_sharing"
down_revision = "20261230_010000_add_account_pause_hold"
branch_labels = None
depends_on = None

_STATE = "data_sharing_state"
_CHECKED_AT = "data_sharing_checked_at"
_LAST_SET_AT = "data_sharing_last_set_at"


def _columns() -> set[str] | None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")
    inspector = sa.inspect(bind)
    if "accounts" not in set(inspector.get_table_names()):
        return None
    return {column["name"] for column in inspector.get_columns("accounts")}


def upgrade() -> None:
    existing = _columns()
    if existing is None:
        return
    if _STATE not in existing:
        op.add_column("accounts", sa.Column(_STATE, sa.String(), nullable=True))
    if _CHECKED_AT not in existing:
        op.add_column("accounts", sa.Column(_CHECKED_AT, sa.DateTime(), nullable=True))
    if _LAST_SET_AT not in existing:
        op.add_column("accounts", sa.Column(_LAST_SET_AT, sa.DateTime(), nullable=True))


def downgrade() -> None:
    existing = _columns() or set()
    for name in (_LAST_SET_AT, _CHECKED_AT, _STATE):
        if name in existing:
            op.drop_column("accounts", name)
