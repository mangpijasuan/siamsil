"""Owner Review Center RC-2: owner role and trigram search indexes

Revision ID: 20261205_0008
Revises: 20261204_0007
Create Date: 2026-12-05

docs/SZSD_OWNER_REVIEW_CENTER_V1.md, section 19.3. The owner searches headwords, English definitions, Zomi
explanations and Zomi equivalents by substring; a trigram index keeps that fast at the full dictionary size. Additive
and reversible: no row changes. The `owner` role is added to the allowed roles (it can only be bound by configuration, never granted through the
API) and a partial unique index allows one owner account at most. pg_trgm is a trusted extension on PostgreSQL 13 and later. Downgrade drops only the
indexes and leaves the extension in place; it also removes any owner role row, which the next owner sign-in binds again.
"""
from typing import Sequence, Union

from alembic import op

revision: str = "20261205_0008"
down_revision: Union[str, None] = "20261204_0007"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UPGRADE_STATEMENTS = (
    "ALTER TABLE user_roles DROP CONSTRAINT ck_user_roles_role",
    "ALTER TABLE user_roles ADD CONSTRAINT ck_user_roles_role CHECK (role IN ('learner', 'contributor', 'reviewer', "
    "'editor', 'moderator', 'administrator', 'owner'))",
    "CREATE UNIQUE INDEX uq_user_roles_single_owner ON user_roles (role) WHERE role = 'owner'",
    "CREATE EXTENSION IF NOT EXISTS pg_trgm",
    "CREATE INDEX ix_dictionary_entries_headword_trgm ON dictionary_entries USING gin (headword gin_trgm_ops)",
    "CREATE INDEX ix_dictionary_senses_definition_trgm ON dictionary_senses USING gin (definition_en gin_trgm_ops)",
    "CREATE INDEX ix_dictionary_senses_explanation_trgm ON dictionary_senses USING gin (explanation_ctd gin_trgm_ops)",
    "CREATE INDEX ix_dictionary_equivalents_text_trgm ON dictionary_equivalents USING gin (text gin_trgm_ops)",
)
DOWNGRADE_STATEMENTS = (
    "DROP INDEX uq_user_roles_single_owner",
    "DELETE FROM user_roles WHERE role = 'owner'",
    "ALTER TABLE user_roles DROP CONSTRAINT ck_user_roles_role",
    "ALTER TABLE user_roles ADD CONSTRAINT ck_user_roles_role CHECK (role IN ('learner', 'contributor', 'reviewer', "
    "'editor', 'moderator', 'administrator'))",
    "DROP INDEX ix_dictionary_equivalents_text_trgm",
    "DROP INDEX ix_dictionary_senses_explanation_trgm",
    "DROP INDEX ix_dictionary_senses_definition_trgm",
    "DROP INDEX ix_dictionary_entries_headword_trgm",
)


def upgrade() -> None:
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE_STATEMENTS:
        op.execute(statement)
