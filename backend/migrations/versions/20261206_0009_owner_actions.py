"""Owner Review Center RC-3: idempotency record for owner writes

Revision ID: 20261206_0009
Revises: 20261205_0008
Create Date: 2026-12-06

docs/SZSD_OWNER_REVIEW_CENTER_V1.md, section 19.5. One append-only table remembers each completed owner write by the
client's action key, so a repeated request returns the first outcome instead of writing again. Additive: no existing
row changes. Downgrade drops the table, which only holds replay outcomes (the decisions themselves are in the decision
tables); a request repeated after a downgrade would no longer be recognised.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "20261206_0009"
down_revision: Union[str, None] = "20261205_0008"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UPGRADE_STATEMENTS = (
    "CREATE TRIGGER owner_actions_append_only BEFORE UPDATE OR DELETE ON owner_actions "
    "FOR EACH ROW EXECUTE FUNCTION history_guard()",
    "CREATE TRIGGER owner_actions_no_truncate BEFORE TRUNCATE ON owner_actions "
    "FOR EACH STATEMENT EXECUTE FUNCTION append_only_guard()",
)


def upgrade() -> None:
    op.create_table(
        "owner_actions",
        sa.Column("key", sa.String(64), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("action", sa.String(16), nullable=False),
        sa.Column("target_id", sa.String(16), nullable=False),
        sa.Column("payload_hash", sa.String(64), nullable=False),
        sa.Column("outcome", postgresql.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.CheckConstraint("key ~ '^[A-Za-z0-9_-]{8,64}$'", name="ck_owner_actions_key"),
        sa.CheckConstraint(
            "action IN ('approve', 'reject', 'defer', 'edit_sense', 'edit_entry')", name="ck_owner_actions_action"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("key"),
    )
    op.create_index("ix_owner_actions_target", "owner_actions", ["target_id"])
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS owner_actions_no_truncate ON owner_actions")
    op.execute("DROP TRIGGER IF EXISTS owner_actions_append_only ON owner_actions")
    op.drop_index("ix_owner_actions_target", table_name="owner_actions")
    op.drop_table("owner_actions")
