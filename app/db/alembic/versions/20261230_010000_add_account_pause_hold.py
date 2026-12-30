from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261230_010000_add_account_pause_hold"
down_revision = "20261212_010000_add_t3_run_hygiene_blocks"
branch_labels = None
depends_on = None

_HELD = "pause_held"
_REASON = "pause_reason"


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
    if _HELD not in existing:
        op.add_column("accounts", sa.Column(_HELD, sa.Boolean(), server_default=sa.false(), nullable=False))
    if _REASON not in existing:
        op.add_column("accounts", sa.Column(_REASON, sa.Text(), nullable=True))


def downgrade() -> None:
    existing = _columns() or set()
    for name in (_REASON, _HELD):
        if name in existing:
            op.drop_column("accounts", name)
