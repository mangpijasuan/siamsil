"""Owner Review Center data layer (RC-1): row versions, decision records, revisions, append-only audit

Revision ID: 20261204_0007
Revises: 20261027_0006
Create Date: 2026-12-04

docs/SZSD_OWNER_REVIEW_CENTER_V1.md, section 5.1. Additive and reversible: no existing row is changed, the
imported `raw` data is untouched, and nothing here publishes or releases a dataset.

WARNING: downgrade drops dictionary_review_records and dictionary_revisions, which hold the owner's decision history
once the Review Center is used. Export both histories (backend/scripts/dictionary_review_records.py export) and keep
a database backup before downgrading anywhere that holds real decisions.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "20261204_0007"
down_revision: Union[str, None] = "20261027_0006"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# Plain statements, written out in full. Table names are fixed here and never built from input.
UPGRADE_STATEMENTS = (
    """
    CREATE FUNCTION append_only_guard() RETURNS trigger AS $$
    BEGIN
        RAISE EXCEPTION '% is append-only', TG_TABLE_NAME;
    END;
    $$ LANGUAGE plpgsql
    """,
    # audit_events and dictionary_revisions point at users with ON DELETE SET NULL. Deleting a user must still
    # work, so this guard lets that one update through (only actor_user_id, only to NULL) and refuses the rest.
    """
    CREATE FUNCTION history_guard() RETURNS trigger AS $$
    BEGIN
        IF TG_OP = 'UPDATE'
           AND OLD.actor_user_id IS NOT NULL AND NEW.actor_user_id IS NULL
           AND (to_jsonb(NEW) - 'actor_user_id') = (to_jsonb(OLD) - 'actor_user_id') THEN
            RETURN NEW;
        END IF;
        RAISE EXCEPTION '% is append-only', TG_TABLE_NAME;
    END;
    $$ LANGUAGE plpgsql
    """,
    "CREATE TRIGGER dictionary_review_records_append_only BEFORE UPDATE OR DELETE ON dictionary_review_records "
    "FOR EACH ROW EXECUTE FUNCTION append_only_guard()",
    "CREATE TRIGGER dictionary_review_records_no_truncate BEFORE TRUNCATE ON dictionary_review_records "
    "FOR EACH STATEMENT EXECUTE FUNCTION append_only_guard()",
    "CREATE TRIGGER dictionary_revisions_append_only BEFORE UPDATE OR DELETE ON dictionary_revisions "
    "FOR EACH ROW EXECUTE FUNCTION history_guard()",
    "CREATE TRIGGER dictionary_revisions_no_truncate BEFORE TRUNCATE ON dictionary_revisions "
    "FOR EACH STATEMENT EXECUTE FUNCTION append_only_guard()",
    "CREATE TRIGGER audit_events_append_only BEFORE UPDATE OR DELETE ON audit_events "
    "FOR EACH ROW EXECUTE FUNCTION history_guard()",
    "CREATE TRIGGER audit_events_no_truncate BEFORE TRUNCATE ON audit_events "
    "FOR EACH STATEMENT EXECUTE FUNCTION append_only_guard()",
)

DOWNGRADE_STATEMENTS = (
    "DROP TRIGGER IF EXISTS audit_events_no_truncate ON audit_events",
    "DROP TRIGGER IF EXISTS audit_events_append_only ON audit_events",
    "DROP TRIGGER IF EXISTS dictionary_revisions_no_truncate ON dictionary_revisions",
    "DROP TRIGGER IF EXISTS dictionary_revisions_append_only ON dictionary_revisions",
    "DROP TRIGGER IF EXISTS dictionary_review_records_no_truncate ON dictionary_review_records",
    "DROP TRIGGER IF EXISTS dictionary_review_records_append_only ON dictionary_review_records",
    "DROP FUNCTION IF EXISTS history_guard()",
    "DROP FUNCTION IF EXISTS append_only_guard()",
)


def upgrade() -> None:
    # Optimistic concurrency: every change to a sense or entry increments its version.
    op.add_column("dictionary_senses", sa.Column("row_version", sa.BigInteger(), nullable=False, server_default="1"))
    op.add_column("dictionary_entries", sa.Column("row_version", sa.BigInteger(), nullable=False, server_default="1"))
    op.create_index("ix_dictionary_senses_review_state", "dictionary_senses", ["review_status", "status"])

    op.create_table(
        "dictionary_review_records",
        # The two existing decision files are two histories: dictionary-reviews.jsonl (reviews, approvals,
        # deferrals) and dictionary-revisions.jsonl (revisions, declined). Each keeps its own order.
        sa.Column("stream", sa.String(16), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False, autoincrement=False),
        sa.Column("record_id", sa.String(64), nullable=False),
        sa.Column("import_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("origin", sa.String(8), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("sense_id", sa.String(16), nullable=False),
        sa.Column("actor_code", sa.String(8), nullable=False),
        sa.Column("decided_on", sa.Text(), nullable=False),
        sa.Column("batch", sa.Text(), nullable=True),
        sa.Column("content_hash", sa.String(64), nullable=True),
        sa.Column("expected_row_version", sa.BigInteger(), nullable=True),
        sa.Column("record", postgresql.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("position >= 0", name="ck_dictionary_review_records_position"),
        sa.CheckConstraint(
            "kind IN ('review', 'approval', 'revision', 'declined', 'deferral')",
            name="ck_dictionary_review_records_kind",
        ),
        sa.CheckConstraint("origin IN ('import', 'web')", name="ck_dictionary_review_records_origin"),
        sa.CheckConstraint(
            "(stream = 'reviews' AND kind IN ('review', 'approval', 'deferral'))"
            " OR (stream = 'revisions' AND kind IN ('revision', 'declined'))",
            name="ck_dictionary_review_records_stream",
        ),
        sa.CheckConstraint("sense_id ~ '^(ZD|ZS)-[0-9]{6,}$'", name="ck_dictionary_review_records_sense_id"),
        sa.CheckConstraint(
            "(origin = 'import' AND import_id IS NOT NULL)"
            " OR (origin = 'web' AND import_id IS NULL AND content_hash IS NOT NULL AND expected_row_version IS NOT NULL)",
            name="ck_dictionary_review_records_origin_fields",
        ),
        sa.ForeignKeyConstraint(["import_id"], ["review_imports.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("stream", "position"),
        sa.UniqueConstraint("record_id"),
    )
    op.create_index("ix_dictionary_review_records_sense_id", "dictionary_review_records", ["sense_id"])
    op.create_index("ix_dictionary_review_records_actor_code", "dictionary_review_records", ["actor_code"])
    op.create_index("ix_dictionary_review_records_import_id", "dictionary_review_records", ["import_id"])

    op.create_table(
        "dictionary_revisions",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("target_type", sa.String(8), nullable=False),
        sa.Column("target_id", sa.String(16), nullable=False),
        sa.Column("revision_no", sa.Integer(), nullable=False),
        sa.Column("changed_fields", postgresql.JSONB(), nullable=False),
        sa.Column("before", postgresql.JSONB(), nullable=False),
        sa.Column("after", postgresql.JSONB(), nullable=False),
        sa.Column("content_hash_before", sa.String(64), nullable=False),
        sa.Column("content_hash_after", sa.String(64), nullable=False),
        sa.Column("actor_code", sa.String(8), nullable=False),
        sa.Column("actor_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("request_id", sa.String(128), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("target_type IN ('sense', 'entry')", name="ck_dictionary_revisions_target_type"),
        sa.CheckConstraint(
            "(target_type = 'sense' AND target_id ~ '^(ZD|ZS)-[0-9]{6,}$')"
            " OR (target_type = 'entry' AND target_id ~ '^ZE-[0-9]{6,}$')",
            name="ck_dictionary_revisions_target_id",
        ),
        sa.CheckConstraint("revision_no >= 1", name="ck_dictionary_revisions_number"),
        sa.ForeignKeyConstraint(["actor_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("target_type", "target_id", "revision_no", name="uq_dictionary_revisions_number"),
    )
    op.create_index("ix_dictionary_revisions_target", "dictionary_revisions", ["target_type", "target_id"])

    # Decision records, revisions and the audit trail are histories: the database itself refuses to change them.
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE_STATEMENTS:
        op.execute(statement)
    op.drop_index("ix_dictionary_revisions_target", table_name="dictionary_revisions")
    op.drop_table("dictionary_revisions")
    op.drop_index("ix_dictionary_review_records_import_id", table_name="dictionary_review_records")
    op.drop_index("ix_dictionary_review_records_actor_code", table_name="dictionary_review_records")
    op.drop_index("ix_dictionary_review_records_sense_id", table_name="dictionary_review_records")
    op.drop_table("dictionary_review_records")
    op.drop_index("ix_dictionary_senses_review_state", table_name="dictionary_senses")
    op.drop_column("dictionary_entries", "row_version")
    op.drop_column("dictionary_senses", "row_version")
