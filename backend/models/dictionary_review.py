"""Owner Review Center records (docs/SZSD_OWNER_REVIEW_CENTER_V1.md, section 5).

Both tables are append-only in the database itself (migration 20261204_0007)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from models.base import Base

ACTIONS = ("approve", "reject", "defer", "edit_sense", "edit_entry")
RECORD_KINDS = ("review", "approval", "revision", "declined", "deferral")
# The two existing decision files, each its own ordered history.
STREAM_OF_KIND = {"review": "reviews", "approval": "reviews", "deferral": "reviews",
                  "revision": "revisions", "declined": "revisions"}
STREAMS = ("reviews", "revisions")


class DictionaryReviewRecord(Base):
    """One decision record, in the same shape as the dictionary-reviews JSON-lines contract.

    `stream` is the decisions file the record belongs to (`reviews` or `revisions`) and `position` is its place in
    that file, so it is part of each decision. Imported
    records come from the existing files; web records are written by the Review Center and carry the
    content hash and row version the owner saw.
    """

    __tablename__ = "dictionary_review_records"

    stream: Mapped[str] = mapped_column(String(16), primary_key=True)
    position: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    record_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    import_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("review_imports.id", ondelete="RESTRICT"), index=True
    )
    origin: Mapped[str] = mapped_column(String(8), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    sense_id: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    actor_code: Mapped[str] = mapped_column(String(8), nullable=False, index=True)
    decided_on: Mapped[str] = mapped_column(Text, nullable=False)
    batch: Mapped[Optional[str]] = mapped_column(Text)
    content_hash: Mapped[Optional[str]] = mapped_column(String(64))
    expected_row_version: Mapped[Optional[int]] = mapped_column(BigInteger)
    record: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class DictionaryRevision(Base):
    """A field-level change to a sense or entry: what was there, what is there now, who changed it and why."""

    __tablename__ = "dictionary_revisions"
    __table_args__ = (
        CheckConstraint("revision_no >= 1", name="ck_dictionary_revisions_number"),
        UniqueConstraint("target_type", "target_id", "revision_no", name="uq_dictionary_revisions_number"),
        Index("ix_dictionary_revisions_target", "target_type", "target_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    target_type: Mapped[str] = mapped_column(String(8), nullable=False)
    target_id: Mapped[str] = mapped_column(String(16), nullable=False)
    revision_no: Mapped[int] = mapped_column(Integer, nullable=False)
    changed_fields: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    before: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    after: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    content_hash_before: Mapped[str] = mapped_column(String(64), nullable=False)
    content_hash_after: Mapped[str] = mapped_column(String(64), nullable=False)
    actor_code: Mapped[str] = mapped_column(String(8), nullable=False)
    actor_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"))
    reason: Mapped[Optional[str]] = mapped_column(Text)
    request_id: Mapped[Optional[str]] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class OwnerAction(Base):
    """One completed owner write, kept so a repeated request does not write twice (design section 19.5).

    `key` is the client's identifier for one user action. The payload is stored only as a hash, and `outcome` holds
    identifiers, versions and hashes, never dictionary text. Append-only, like the decision tables."""

    __tablename__ = "owner_actions"
    __table_args__ = (
        CheckConstraint("key ~ '^[A-Za-z0-9_-]{8,64}$'", name="ck_owner_actions_key"),
        CheckConstraint("action IN ('approve', 'reject', 'defer', 'edit_sense', 'edit_entry')", name="ck_owner_actions_action"),
        Index("ix_owner_actions_target", "target_id"),
    )

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"))
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    target_id: Mapped[str] = mapped_column(String(16), nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    outcome: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
