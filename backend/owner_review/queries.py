"""Read-only queries for the Owner Review Center (design sections 5.4 and 19.5).

Every list is keyset-paged on the sense id. Text search is body-only and escaped. Nothing here writes."""

from __future__ import annotations

import unicodedata
from typing import Any, Optional

from sqlalchemy import func, select, union
from sqlalchemy.orm import Session

from dictionary.review_repository import DictionaryReviewRepository, approval_currency, content_hash, shown_digest, zomi_text  # noqa: F401
from models import AuditEvent, DictionaryEntry, DictionaryEquivalent, DictionarySense, DictionarySource
from models.dictionary_review import DictionaryReviewRecord

MAX_LIMIT = 100
RIGHTS_KEYS = ("status", "license", "redistribution", "display", "training", "clearance")
RIGHTS_NOTICE = "A linguistic approval is not rights clearance. Rights are decided separately, per use."
FILTER_FIELDS = ("status", "review_status", "usage_tier", "source_id", "entry_type", "part_of_speech", "domain")


def normalise_query(text: str) -> str:
    return " ".join(unicodedata.normalize("NFC", text).split())


def _base(filters: dict[str, str], after: Optional[str]):
    stmt = select(DictionarySense.id).join(DictionaryEntry, DictionaryEntry.id == DictionarySense.entry_id)
    columns = {
        "status": DictionarySense.status, "review_status": DictionarySense.review_status,
        "usage_tier": DictionarySense.usage_tier, "source_id": DictionarySense.source_id,
        "domain": DictionarySense.domain, "entry_type": DictionaryEntry.entry_type,
        "part_of_speech": DictionaryEntry.part_of_speech,
    }
    for name, value in filters.items():
        stmt = stmt.where(columns[name] == value)
    if after:
        stmt = stmt.where(DictionarySense.id > after)
    return stmt


def _matching_ids(filters: dict[str, str], query: Optional[str], after: Optional[str], count: int):
    """The next `count` sense ids in id order that pass the filters and contain the query text.

    A text query is one indexable lookup per field, each already ordered and limited, then combined. A single OR across
    the four fields cannot use the trigram indexes (2.5 s for a rare string at full size), and an unlimited union is
    slow for a very common string (1.9 s); limiting each branch fixes both, because the first `count` ids of the union
    are always among the first `count` of one of its branches."""
    if not query:
        return _base(filters, after).order_by(DictionarySense.id).limit(count)
    like = lambda column: column.icontains(query, autoescape=True)  # noqa: E731
    branches = [
        _base(filters, after).where(like(DictionaryEntry.headword)),
        _base(filters, after).where(like(DictionarySense.definition_en)),
        _base(filters, after).where(like(DictionarySense.explanation_ctd)),
        _base(filters, after).join(DictionaryEquivalent, DictionaryEquivalent.sense_id == DictionarySense.id)
        .where(like(DictionaryEquivalent.text)),
    ]
    limited = [branch.order_by(DictionarySense.id).limit(count).subquery().select() for branch in branches]
    return select(union(*limited).subquery().c.id).order_by("id").limit(count)


class OwnerQueries:
    def __init__(self, session: Session) -> None:
        self.session = session
        self.repository = DictionaryReviewRepository(session)

    def summary(self) -> dict[str, Any]:
        grouped = lambda col: {k: n for k, n in self.session.execute(select(col, func.count()).group_by(col))}  # noqa: E731
        return {
            "entries": self.session.scalar(select(func.count()).select_from(DictionaryEntry)) or 0,
            "senses": self.session.scalar(select(func.count()).select_from(DictionarySense)) or 0,
            "senses_by_status": grouped(DictionarySense.status),
            "senses_by_review_status": grouped(DictionarySense.review_status),
            "decision_records": grouped(DictionaryReviewRecord.kind),
            "pending_approval_notice": "Approval currency is shown per sense; it is not totalled here.",
        }

    def page(self, filters: dict[str, str], query: Optional[str], after: Optional[str], limit: int) -> tuple[list[dict[str, Any]], bool]:
        limit = max(1, min(limit, MAX_LIMIT))
        ids = list(self.session.scalars(_matching_ids(filters, query, after, limit + 1)))
        more = len(ids) > limit
        return self.rows(ids[:limit]), more

    def rows(self, ids: list[str]) -> list[dict[str, Any]]:
        if not ids:
            return []
        snapshots = self.repository.snapshots(ids)
        senses = {s.id: s for s in self.session.scalars(select(DictionarySense).where(DictionarySense.id.in_(ids)))}
        entries = {e.id: e for e in self.session.scalars(
            select(DictionaryEntry).where(DictionaryEntry.id.in_({s.entry_id for s in senses.values()})))}
        records: dict[str, list[DictionaryReviewRecord]] = {}
        for record in self.session.scalars(
            select(DictionaryReviewRecord)
            .where(DictionaryReviewRecord.stream == "reviews", DictionaryReviewRecord.sense_id.in_(ids),
                   DictionaryReviewRecord.kind.in_(("review", "approval")))
            .order_by(DictionaryReviewRecord.position)
        ):
            records.setdefault(record.sense_id, []).append(record)
        out = []
        for sense_id in ids:
            sense, snapshot = senses[sense_id], snapshots[sense_id]
            entry = entries[sense.entry_id]
            out.append({
                "id": sense.id, "entry_id": entry.id, "headword": entry.headword,
                "part_of_speech": entry.part_of_speech, "entry_type": entry.entry_type, "source_id": sense.source_id,
                "definition_en": sense.definition_en, "zomi": zomi_text(snapshot), "usage_tier": sense.usage_tier,
                "domain": sense.domain, "status": sense.status, "review_status": sense.review_status,
                "row_version": sense.row_version, "content_hash": content_hash(snapshot),
                "approval_currency": approval_currency(snapshot, records.get(sense_id, [])),
            })
        return out

    def sense(self, sense_id: str) -> Optional[dict[str, Any]]:
        rows = self.rows([sense_id]) if self.session.get(DictionarySense, sense_id) else []
        if not rows:
            return None
        row = rows[0]
        snapshot = self.repository.snapshots([sense_id])[sense_id]
        sense = self.session.get(DictionarySense, sense_id)
        source = self.session.get(DictionarySource, sense.source_id)
        rights = {}
        if source is not None and isinstance(source.rights, dict):
            rights = {k: str(v)[:80] for k, v in source.rights.items() if k in RIGHTS_KEYS and isinstance(v, (str, bool))}
        return {**row, "explanation_ctd": sense.explanation_ctd, "sense_number": sense.sense_number,
                "equivalents": snapshot["equivalents"], "examples": snapshot["examples"],
                "source_title": source.title if source else None, "rights": rights, "rights_notice": RIGHTS_NOTICE}

    def entry(self, entry_id: str) -> Optional[dict[str, Any]]:
        entry = self.session.get(DictionaryEntry, entry_id)
        if entry is None:
            return None
        senses = self.session.execute(
            select(DictionarySense.id, DictionarySense.status, DictionarySense.review_status)
            .where(DictionarySense.entry_id == entry_id).order_by(DictionarySense.id)).all()
        return {"id": entry.id, "headword": entry.headword, "part_of_speech": entry.part_of_speech,
                "entry_type": entry.entry_type, "status": entry.status, "row_version": entry.row_version,
                "senses": [{"id": i, "status": s, "review_status": r} for i, s, r in senses]}

    def history(self, sense_id: str) -> Optional[list[dict[str, Any]]]:
        if self.session.get(DictionarySense, sense_id) is None:
            return None
        items: list[dict[str, Any]] = []
        for rev in self.repository.revisions(sense_id):
            items.append({"kind": "revision", "at": rev.created_at.isoformat() if rev.created_at else None,
                          "detail": {"revision_no": rev.revision_no, "changed_fields": rev.changed_fields,
                                     "before": rev.before, "after": rev.after, "actor_code": rev.actor_code,
                                     "reason": rev.reason}})
        for rec in self.session.scalars(
            select(DictionaryReviewRecord).where(DictionaryReviewRecord.sense_id == sense_id)
            .order_by(DictionaryReviewRecord.stream, DictionaryReviewRecord.position)
        ):
            items.append({"kind": rec.kind, "at": rec.created_at.isoformat() if rec.created_at else None,
                          "detail": {"stream": rec.stream, "position": rec.position, "origin": rec.origin,
                                     "actor_code": rec.actor_code, "decided_on": rec.decided_on,
                                     "decision": rec.record.get("decision"), "content_hash": rec.content_hash}})
        for event in self.session.scalars(
            select(AuditEvent).where(AuditEvent.target_type == "dictionary_sense", AuditEvent.target_id == sense_id)
            .order_by(AuditEvent.created_at)
        ):
            items.append({"kind": "audit", "at": event.created_at.isoformat() if event.created_at else None,
                          "detail": {"action": event.action}})
        items.sort(key=lambda item: item["at"] or "")
        return items
