"""Response shapes for the owner's read-only dictionary endpoints. `raw` source payloads are never part of them."""

from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

KEY = r"^[A-Za-z0-9_-]{8,64}$"
HASH = r"^[0-9a-f]{64}$"

ApprovalCurrency = Literal["none", "current", "stale", "unrecorded"]


class Forbid(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SenseRow(BaseModel):
    id: str
    entry_id: str
    headword: str
    part_of_speech: Optional[str]
    entry_type: str
    source_id: str
    definition_en: Optional[str]
    zomi: str
    usage_tier: Optional[str]
    domain: Optional[str]
    status: str
    review_status: str
    row_version: int
    content_hash: str
    approval_currency: ApprovalCurrency


class SensePage(BaseModel):
    items: list[SenseRow]
    next_cursor: Optional[str]


class SearchRequest(Forbid):
    q: str = Field(min_length=2, max_length=100)


class Summary(BaseModel):
    entries: int
    senses: int
    senses_by_status: dict[str, int]
    senses_by_review_status: dict[str, int]
    decision_records: dict[str, int]
    pending_approval_notice: str


class EntrySense(BaseModel):
    id: str
    status: str
    review_status: str


class EntryDetail(BaseModel):
    id: str
    headword: str
    part_of_speech: Optional[str]
    entry_type: str
    status: str
    row_version: int
    senses: list[EntrySense]


class SenseDetail(SenseRow):
    explanation_ctd: Optional[str]
    sense_number: Optional[int]
    equivalents: list[dict[str, Any]]
    examples: list[dict[str, Any]]
    source_title: Optional[str]
    rights: dict[str, str]
    rights_notice: str


class HistoryItem(BaseModel):
    kind: str
    at: Optional[str]
    detail: dict[str, Any]


class SenseHistory(BaseModel):
    sense_id: str
    items: list[HistoryItem]


class DecisionRequest(Forbid):
    action: Literal["approve", "reject", "defer"]
    expected_row_version: int = Field(ge=1)
    expected_content_hash: str = Field(pattern=HASH)
    reason: Optional[str] = Field(default=None, max_length=4000)
    idempotency_key: str = Field(pattern=KEY)


class SenseEditRequest(Forbid):
    changes: dict[str, Any] = Field(min_length=1, max_length=8)
    expected_row_version: int = Field(ge=1)
    expected_content_hash: str = Field(pattern=HASH)
    reason: Optional[str] = Field(default=None, max_length=4000)
    idempotency_key: str = Field(pattern=KEY)


class EntryEditRequest(Forbid):
    changes: dict[str, Any] = Field(min_length=1, max_length=4)
    expected_row_version: int = Field(ge=1)
    reason: Optional[str] = Field(default=None, max_length=4000)
    idempotency_key: str = Field(pattern=KEY)


class WriteResult(BaseModel):
    replayed: bool
    outcome: dict[str, Any]
    sense: Optional[SenseDetail] = None
    entry: Optional[EntryDetail] = None
