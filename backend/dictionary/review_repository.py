"""Owner Review Center data layer (RC-1; docs/SZSD_OWNER_REVIEW_CENTER_V1.md).

One decision store: dictionary review records live in `dictionary_review_records` in the same shape as the
dictionary-reviews JSON-lines contract (ml_pipeline/scripts/dictionary_reviews.py), in the two histories the existing
files keep (`reviews` and `revisions`), so they import from and export back to those files. Sense edits are written
as field-level revisions. Every change is bound to the row version and content hash the owner saw, and nothing here
sets `published`, calls a service or touches rights.

Records from files arrive validated by ml_pipeline/scripts/dictionary_reviews.py (`load`); records written here are
checked against the same contract by `validate_record`, and a test keeps the two in agreement. The caller commits.
After any error raised here the caller must roll back its transaction.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterator, Mapping
from uuid import UUID

from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from models import (
    AuditEvent,
    DictionaryEntry,
    DictionaryEquivalent,
    DictionaryExample,
    DictionaryReviewRecord,
    DictionaryRevision,
    DictionarySense,
    ReviewImport,
)
from models.dictionary import ENTRY_TYPES, REVIEW_STATUSES, SENSE_STATUSES
from models.dictionary_review import STREAM_OF_KIND, STREAMS
from dictionary import decision_machine
from dictionary.repository import match_key
from reviews.repository import canonical, record_ids

OWNER_SOLE = "owner_sole"
SENSE_ID = re.compile(r"^(ZD|ZS)-[0-9]{6,}$")
CODE = re.compile(r"^[A-Z]{1,3}[0-9]{2,4}$")  # corpus_reviews.CODE
# Any constant works; it only has to differ from the other importers' keys and be the same for every writer.
RECORD_LOCK_KEY = 0x5E1A_D1C7
LOCK_TIMEOUT = "5s"

REQUIRED = {  # dictionary_reviews.REQUIRED
    "review": ("sense_id", "decision", "shown", "reviewer", "reviewed_on"),
    "approval": ("sense_id", "decision", "approver", "approved_on"),
    "revision": ("sense_id", "before", "after", "proposed_by", "approver", "approved_on"),
    "declined": ("sense_id", "after", "approver", "approved_on"),
    "deferral": ("sense_id", "approver", "approved_on", "reason"),
}
REVIEW_DECISIONS = ("correct", "fix", "not_tedim", "wrong")
APPROVAL_DECISIONS = ("approve", "reject")

# Decisions the web can record directly. Revisions are written only by edit_sense, from a real change to the stored
# sense; a hand-built `revision` or `declined` record could otherwise alter the language release without matching
# the stored text.
WEB_KINDS = ("review", "approval", "deferral")

SCALAR_FIELDS = ("definition_en", "explanation_ctd", "usage_tier", "domain")
EQUIVALENT_LANGUAGES = ("ctd", "my")
EQUIVALENT_KINDS = ("equivalent", "gloss")
EXAMPLE_KINDS = ("example", "phrase")
EDITABLE_FIELDS = (*SCALAR_FIELDS, "equivalents", "examples")
MAX_TEXT = 4000


class ReviewError(Exception):
    """Base class. Messages never contain dictionary text."""


class NotOwner(ReviewError, PermissionError):
    pass


class UnknownTarget(ReviewError, LookupError):
    pass


class ReviewConflict(ReviewError):
    """The sense changed since the owner looked at it (row version differs)."""


class StaleDecision(ReviewError):
    """The sense's content changed since the owner looked at it (content hash differs)."""


class InvalidChange(ReviewError, ValueError):
    pass


class PublishedReadOnly(ReviewError):
    pass


class ReviewBusy(ReviewError):
    """Another change held the review lock for too long; try again."""


class RecordImportConflict(ReviewError, ValueError):
    """The decisions file disagrees with the records already stored."""


@dataclass(frozen=True)
class ImportResult:
    records_in_file: int
    already_stored: int
    added: int
    import_id: UUID


@dataclass(frozen=True)
class SenseState:
    sense_id: str
    row_version: int
    content_hash: str
    status: str
    review_status: str


def utc_stamp(now: datetime | None = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def content_hash(snapshot: Mapping[str, Any]) -> str:
    """SHA-256 over the canonical JSON of every reviewed field, so any change to any of them is detected."""
    return hashlib.sha256(canonical(dict(snapshot)).encode("utf-8")).hexdigest()


def zomi_text(snapshot: Mapping[str, Any]) -> str:
    """The Zomi a reviewer checks: Zomi equivalents, then any Zomi explanation (dictionary_review.zomi_of: equivalents joined with ' ; ')."""
    equivalents = " ; ".join(e["text"] for e in snapshot["equivalents"] if e["language"] == "ctd")
    return " | ".join(part for part in (equivalents, snapshot["sense"]["explanation_ctd"]) if part)


def shown_digest(zomi: str) -> str:
    """dictionary_reviews.shown_digest: fingerprint of the Zomi a reviewer saw, whitespace-normalised."""
    return hashlib.sha1(" ".join(zomi.split()).encode("utf-8")).hexdigest()


def approval_currency(snapshot: dict[str, Any], records: list[DictionaryReviewRecord]) -> str:
    """none | current | stale | unrecorded: does the latest approval still rest on the text as stored now?

    A web approval is current when the content hash it was written against equals the current hash. An imported
    approval (no hash) is judged by the digest of the Zomi its paired review showed, as dictionary_review does."""
    approvals = [r for r in records if r.kind == "approval"]
    if not approvals or approvals[-1].record.get("decision") != "approve":
        return "none"
    latest = approvals[-1]
    if latest.content_hash:
        return "current" if latest.content_hash == content_hash(snapshot) else "stale"
    reviews = [r for r in records if r.kind == "review" and r.position < latest.position]
    if not reviews or not reviews[-1].record.get("shown"):
        return "unrecorded"
    return "current" if reviews[-1].record["shown"] == shown_digest(zomi_text(snapshot)) else "stale"


class IllegalTransition(ReviewError):
    """The decision is not allowed from the sense's current state."""


class HeadwordCollision(ReviewError):
    """Another entry already has this headword and part of speech (decision D10: refuse, never merge)."""

    def __init__(self, entry_id: str) -> None:
        super().__init__("another entry already has this headword and part of speech")
        self.entry_id = entry_id


def _same_text(a: Any, b: Any) -> bool:
    return " ".join(str(a).split()) == " ".join(str(b).split())


def validate_record(record: Mapping[str, Any]) -> None:
    """Raise InvalidChange unless `record` is valid under the dictionary review contract.

    Mirrors dictionary_reviews.validate, which is not available to the deployed backend; a test checks that the
    two agree. Messages name fields, never values."""
    kind = record.get("kind", "review")
    if kind not in REQUIRED:
        raise InvalidChange("unknown record kind")
    missing = [name for name in REQUIRED[kind] if record.get(name) in (None, "")]
    if missing:
        raise InvalidChange(f"missing: {', '.join(missing)}")
    if kind != "review" and record.get("approval") not in (None, OWNER_SOLE):
        raise InvalidChange(f"approval, when given, must be {OWNER_SOLE}")
    if kind == "deferral" and record.get("approval") != OWNER_SOLE:
        raise InvalidChange("only the owner can defer a sense")
    if not SENSE_ID.match(str(record["sense_id"])):
        raise InvalidChange("sense_id must look like ZD-000123 or ZS-000123")
    if kind == "review":
        if record["decision"] not in REVIEW_DECISIONS:
            raise InvalidChange("a review decision is correct, fix, not_tedim or wrong")
        if record["decision"] == "fix" and not str(record.get("correction") or "").strip():
            raise InvalidChange("a fix needs the corrected Zomi")
        if not CODE.match(str(record["reviewer"])):
            raise InvalidChange("reviewer must be a roster code")
        return
    if not CODE.match(str(record["approver"])):
        raise InvalidChange("approver must be a roster code")
    if kind == "approval" and record["decision"] not in APPROVAL_DECISIONS:
        raise InvalidChange("an approval decision is approve or reject")
    if kind == "revision":
        proposers = record["proposed_by"]
        if not isinstance(proposers, list) or not all(CODE.match(str(code)) for code in proposers):
            raise InvalidChange("proposed_by must be a list of roster codes")
        if record["approver"] in proposers and record.get("approval") != OWNER_SOLE:
            raise InvalidChange("only the owner can approve their own correction")
        if record.get("approval") == OWNER_SOLE and record["approver"] not in proposers:
            raise InvalidChange("owner_sole marks the owner approving their own correction")
        if _same_text(record["before"], record["after"]):
            raise InvalidChange("the correction does not change the Zomi")


def _clean(value: Any, field: str, *, required: bool = False) -> str | None:
    if value is None:
        if required:
            raise InvalidChange(f"{field} is required")
        return None
    if not isinstance(value, str):
        raise InvalidChange(f"{field} must be text")
    if "\x00" in value or len(value) > MAX_TEXT:
        raise InvalidChange(f"{field} is not valid text")
    # Owner text is stored in Unicode NFC, so visually identical input gives the same content hash (section 19.6).
    value = unicodedata.normalize("NFC", value).strip()
    if required and not value:
        raise InvalidChange(f"{field} is required")
    return value or None


class DictionaryReviewRepository:
    def __init__(self, session: Session, owner_code: str = "O01") -> None:
        if not CODE.match(owner_code):
            raise ValueError("owner_code must be a roster code such as O01")
        self.session = session
        self.owner_code = owner_code

    # ------------------------------------------------------------------ reading

    def sense_snapshot(self, sense_id: str) -> dict[str, Any]:
        sense = self.session.get(DictionarySense, sense_id)
        if sense is None:
            raise UnknownTarget("no such sense")
        return self._snapshot_of(sense)

    def _snapshot_of(self, sense: DictionarySense) -> dict[str, Any]:
        return self.snapshots([sense.id])[sense.id]

    def snapshots(self, sense_ids: list[str]) -> dict[str, dict[str, Any]]:
        """The reviewed content of several senses, in three queries however many there are.

        The one place a snapshot is built, so the hash of a listed row equals the hash a decision is written
        against. Ids that do not exist are left out."""
        if not sense_ids:
            return {}
        rows = self.session.execute(
            select(DictionarySense, DictionaryEntry)
            .join(DictionaryEntry, DictionaryEntry.id == DictionarySense.entry_id)
            .where(DictionarySense.id.in_(sense_ids))
        ).all()
        equivalents: dict[str, list[dict[str, Any]]] = {}
        for sense_id, language, kind, position, text in self.session.execute(
            select(DictionaryEquivalent.sense_id, DictionaryEquivalent.language, DictionaryEquivalent.kind,
                   DictionaryEquivalent.position, DictionaryEquivalent.text)
            .where(DictionaryEquivalent.sense_id.in_(sense_ids))
            .order_by(DictionaryEquivalent.sense_id, DictionaryEquivalent.language, DictionaryEquivalent.position)
        ):
            equivalents.setdefault(sense_id, []).append(
                {"language": language, "kind": kind, "position": position, "text": text})
        examples: dict[str, list[dict[str, Any]]] = {}
        for sense_id, kind, position, english, ctd in self.session.execute(
            select(DictionaryExample.sense_id, DictionaryExample.kind, DictionaryExample.position,
                   DictionaryExample.english, DictionaryExample.ctd)
            .where(DictionaryExample.sense_id.in_(sense_ids))
            .order_by(DictionaryExample.sense_id, DictionaryExample.kind, DictionaryExample.position)
        ):
            examples.setdefault(sense_id, []).append(
                {"kind": kind, "position": position, "english": english, "ctd": ctd})
        return {
            sense.id: {
                "entry": {"headword": entry.headword, "part_of_speech": entry.part_of_speech,
                          "entry_type": entry.entry_type},
                "sense": {
                    "definition_en": sense.definition_en, "explanation_ctd": sense.explanation_ctd,
                    "usage_tier": sense.usage_tier, "domain": sense.domain, "sense_number": sense.sense_number,
                },
                "equivalents": equivalents.get(sense.id, []),
                "examples": examples.get(sense.id, []),
            }
            for sense, entry in rows
        }

    def state(self, sense_id: str) -> SenseState:
        """The sense as stored now, read fresh from the database."""
        sense = self.session.scalars(
            select(DictionarySense).where(DictionarySense.id == sense_id).execution_options(populate_existing=True)
        ).first()
        if sense is None:
            raise UnknownTarget("no such sense")
        return SenseState(sense.id, sense.row_version, content_hash(self._snapshot_of(sense)),
                          sense.status, sense.review_status)

    def records(self, stream: str) -> list[dict[str, Any]]:
        """Every stored record of one decisions file, exactly as recorded, in order."""
        self._check_stream(stream)
        return list(self.session.scalars(
            select(DictionaryReviewRecord.record)
            .where(DictionaryReviewRecord.stream == stream).order_by(DictionaryReviewRecord.position)))

    def revisions(self, sense_id: str) -> list[DictionaryRevision]:
        return list(self.session.scalars(
            select(DictionaryRevision)
            .where(DictionaryRevision.target_type == "sense", DictionaryRevision.target_id == sense_id)
            .order_by(DictionaryRevision.revision_no)))

    # ------------------------------------------------------------------ records: import and export parity

    def import_records(
        self,
        records: list[dict[str, Any]],
        *,
        stream: str,
        source_name: str,
        source_sha256: str,
        request_id: str | None = None,
    ) -> ImportResult:
        """Add the file's records not yet stored, after checking the stored ones still match it.

        A file that is an older, shorter copy of the stored history adds nothing, as for the corpus decisions;
        once PostgreSQL is the store (decision D2) the files are exports, so an older copy is harmless."""
        self._check_stream(stream)
        # Reject records of the wrong kind, and any record marked owner_sole that does not name the owner.
        for number, record in enumerate(records, start=1):
            kind = record.get("kind", "review")
            if STREAM_OF_KIND.get(kind) != stream or not SENSE_ID.match(str(record.get("sense_id", ""))):
                raise RecordImportConflict(f"{source_name} record {number} does not belong in the {stream} history")
            if record.get("approval") == OWNER_SOLE and record.get("approver") != self.owner_code:
                raise RecordImportConflict(
                    f"{source_name} record {number} is marked owner_sole but does not name the owner ({self.owner_code})")

        with self._guard_locks():
            self._lock()
            stored = list(self.session.scalars(
                select(DictionaryReviewRecord.record_id)
                .where(DictionaryReviewRecord.stream == stream).order_by(DictionaryReviewRecord.position)))
            ids = record_ids(records)
            for position, (stored_id, file_id) in enumerate(zip(stored, ids)):
                if stored_id != file_id:
                    raise RecordImportConflict(
                        f"{source_name} record {position + 1} differs from the stored record at the same place; "
                        "the decisions file must only ever be appended to")
            new = list(range(len(stored), len(records)))
            batch = ReviewImport(source_name=source_name, source_sha256=source_sha256,
                                 records_in_file=len(records), records_added=len(new))
            self.session.add(batch)
            self.session.flush()
            self.session.add_all(
                self._row(stream, position, ids[position], records[position], origin="import", import_id=batch.id)
                for position in new)
            self.session.add(AuditEvent(
                action="dictionary_reviews.records_imported", target_type="review_import", target_id=str(batch.id),
                request_id=request_id,
                event_data={"stream": stream, "source_name": source_name, "source_sha256": source_sha256,
                            "records_added": len(new), "records_in_file": len(records), "already_stored": len(stored)}))
            self.session.flush()
        return ImportResult(len(records), len(stored), len(new), batch.id)

    # ------------------------------------------------------------------ records: web decisions

    def append_web_record(self, record: dict[str, Any], **options: Any) -> int:
        """One owner decision record; see append_web_records. Returns its position."""
        return self.append_web_records([record], **options)[0]

    def append_web_records(
        self,
        records: list[dict[str, Any]],
        *,
        expected_row_version: int,
        expected_content_hash: str,
        new_status: str | None = None,
        new_review_status: str | None = None,
        actor_user_id: UUID | None = None,
        request_id: str | None = None,
    ) -> list[int]:
        """Store one owner decision, as one or more records, in one step. Returns their positions.

        An approval is a pair under the existing contract (the owner's `review`, then the owner's `approval`), so a
        decision can need several records. They are validated first, written together under the lock against the
        version and content the owner saw, and the row version goes up once. Either all are stored or none.
        `new_status` and `new_review_status` are the sense's states afterwards; the state machine that chooses them
        is the caller's (RC-3). A published sense is read-only."""
        if not records:
            raise InvalidChange("nothing to record")
        sense_id = str(records[0].get("sense_id", ""))
        for record in records:
            validate_record(record)
            kind = record.get("kind", "review")
            if kind not in WEB_KINDS:
                raise InvalidChange("the web records reviews, approvals and deferrals; revisions come from edits")
            if str(record["sense_id"]) != sense_id:
                raise InvalidChange("one decision concerns one sense")
            actor = record["reviewer"] if kind == "review" else record["approver"]
            if actor != self.owner_code:
                raise NotOwner("only the owner can record a decision")
            if kind != "review" and record.get("approval") != OWNER_SOLE:
                raise InvalidChange(f"an owner decision is marked {OWNER_SOLE}")
        if new_status is not None and new_status not in SENSE_STATUSES:
            raise InvalidChange("unknown sense status")
        if new_status == "published":
            raise PublishedReadOnly("the Review Center never publishes")
        if new_review_status is not None and new_review_status not in REVIEW_STATUSES:
            raise InvalidChange("unknown review status")

        with self._guard_locks():
            self._lock()
            sense = self._locked_sense(sense_id)
            if sense.status == "published":
                raise PublishedReadOnly("a published sense is read-only in the Review Center")
            self._check_current(sense, expected_row_version, expected_content_hash)
            with self.session.begin_nested():
                positions = [
                    self._append_record_row(record, content_hash=expected_content_hash,
                                            expected_row_version=expected_row_version)
                    for record in records]
                if new_status is not None:
                    sense.status = new_status
                if new_review_status is not None:
                    sense.review_status = new_review_status
                sense.row_version = sense.row_version + 1
                self.session.add(AuditEvent(
                    actor_user_id=actor_user_id, action="dictionary.decision_recorded",
                    target_type="dictionary_sense", target_id=sense_id, request_id=request_id,
                    event_data={"kinds": [r.get("kind", "review") for r in records], "positions": positions,
                                "content_hash": expected_content_hash, "row_version": sense.row_version,
                                "status": sense.status, "review_status": sense.review_status}))
                self.session.flush()
        return positions

    # ------------------------------------------------------------------ edits and revisions

    def edit_sense(
        self,
        sense_id: str,
        changes: Mapping[str, Any],
        *,
        expected_row_version: int,
        expected_content_hash: str,
        reason: str | None = None,
        actor_user_id: UUID | None = None,
        request_id: str | None = None,
        now: datetime | None = None,
    ) -> DictionaryRevision:
        """Change allow-listed fields of a sense, write a revision, and put the sense back in review.

        The whole edit is validated before anything changes and runs inside a savepoint, so a refused edit leaves
        nothing behind. Any earlier approval no longer matches the content hash, so it is stale. The imported `raw`
        data is never modified. A change to the Zomi also writes the owner's `revision` record, so the existing
        review contract sees it."""
        unknown = [name for name in changes if name not in EDITABLE_FIELDS]
        if unknown:
            # Field names come from the caller and are not echoed back.
            raise InvalidChange(
                f"{len(unknown)} field(s) cannot be edited; the editable fields are {', '.join(EDITABLE_FIELDS)}")
        if not changes:
            raise InvalidChange("nothing to change")
        plan = self._plan(changes)  # validates every value; nothing is touched yet
        clean_reason = _clean(reason, "reason")

        with self._guard_locks():
            self._lock()
            sense = self._locked_sense(sense_id)
            if sense.status == "published":
                raise PublishedReadOnly("a published sense is read-only in the Review Center")
            self._check_current(sense, expected_row_version, expected_content_hash)
            with self.session.begin_nested():
                before = self._snapshot_of(sense)
                self._apply(sense, plan)
                self.session.flush()
                self.session.expire(sense)
                after = self._snapshot_of(sense)
                fields = sorted(
                    [f for f in SCALAR_FIELDS if before["sense"][f] != after["sense"][f]]
                    + [f for f in ("equivalents", "examples") if before[f] != after[f]])
                if not fields:
                    raise InvalidChange("the change does not alter the sense")
                zomi_before, zomi_after = zomi_text(before), zomi_text(after)
                if zomi_before and not zomi_after:
                    raise InvalidChange("a sense must keep its Zomi; reject or defer it instead")

                hash_before, hash_after = content_hash(before), content_hash(after)
                number = (self.session.scalar(
                    select(func.coalesce(func.max(DictionaryRevision.revision_no), 0)).where(
                        DictionaryRevision.target_type == "sense", DictionaryRevision.target_id == sense_id)) or 0) + 1
                revision = DictionaryRevision(
                    target_type="sense", target_id=sense_id, revision_no=number, changed_fields=fields,
                    before={f: before["sense"][f] for f in fields if f in SCALAR_FIELDS}
                    | {f: before[f] for f in fields if f in ("equivalents", "examples")},
                    after={f: after["sense"][f] for f in fields if f in SCALAR_FIELDS}
                    | {f: after[f] for f in fields if f in ("equivalents", "examples")},
                    content_hash_before=hash_before, content_hash_after=hash_after, actor_code=self.owner_code,
                    actor_user_id=actor_user_id, reason=clean_reason, request_id=request_id)
                self.session.add(revision)

                sense.status = "in_review"
                sense.review_status = "in_review"
                sense.row_version = sense.row_version + 1
                self.session.flush()

                contract = "none"
                if zomi_before != zomi_after:
                    if zomi_before:
                        stamp = utc_stamp(now)
                        record = {"kind": "revision", "sense_id": sense_id, "before": zomi_before, "after": zomi_after,
                                  "proposed_by": [self.owner_code], "approver": self.owner_code,
                                  "approval": OWNER_SOLE, "approved_on": stamp[:10], "recorded_at": stamp,
                                  "batch": "web", "notes": ""}
                        validate_record(record)
                        self._append_record_row(record, content_hash=hash_after, expected_row_version=sense.row_version)
                        contract = "revision_record"
                    else:
                        # The contract's revision needs a non-empty `before`, so Zomi added to a sense that had
                        # none cannot be written as one. It is kept in the revision above and flagged here.
                        contract = "not_representable"
                self.session.add(AuditEvent(
                    actor_user_id=actor_user_id, action="dictionary.sense_edited", target_type="dictionary_sense",
                    target_id=sense_id, request_id=request_id,
                    event_data={"revision_no": number, "changed_fields": fields, "content_hash_before": hash_before,
                                "content_hash_after": hash_after, "row_version": sense.row_version,
                                "contract_record": contract}))
                self.session.flush()
        return revision

    # ------------------------------------------------------------------ decisions

    def decide_sense(
        self,
        sense_id: str,
        action: str,
        *,
        expected_row_version: int,
        expected_content_hash: str,
        reason: str | None = None,
        actor_user_id: UUID | None = None,
        request_id: str | None = None,
        now: datetime | None = None,
    ) -> list[int]:
        """Approve, reject or defer a sense as the owner: the state machine, then the contract records, in one step.

        An approval or rejection is the owner's `review` plus the owner's `approval`; a deferral is one `deferral`
        record. The records, the sense's new states and one row-version bump are written together or not at all, against
        the version and content the owner saw. Reject and defer need a reason."""
        if action not in decision_machine.ACTIONS:
            raise InvalidChange("a decision is approve, reject or defer")
        clean_reason = _clean(reason, "reason", required=action in decision_machine.NEEDS_REASON)
        stamp = utc_stamp(now)
        with self._guard_locks():
            self._lock()
            sense = self._locked_sense(sense_id)
            if sense.status == "published":
                raise PublishedReadOnly("a published sense is read-only in the Review Center")
            self._check_current(sense, expected_row_version, expected_content_hash)
            snapshot = self._snapshot_of(sense)
            if action == "approve" and not zomi_text(snapshot):
                raise InvalidChange("a sense without Zomi cannot be approved")
            history = list(self.session.scalars(
                select(DictionaryReviewRecord).where(
                    DictionaryReviewRecord.stream == "reviews", DictionaryReviewRecord.sense_id == sense_id,
                    DictionaryReviewRecord.kind.in_(("review", "approval"))
                ).order_by(DictionaryReviewRecord.position)))
            try:
                outcome = decision_machine.transition(
                    action, sense.status, sense.review_status,
                    approval_is_current=approval_currency(snapshot, history) == "current")
            except decision_machine.IllegalTransition as error:
                raise IllegalTransition(str(error)) from None
        base = {"sense_id": sense_id, "recorded_at": stamp, "batch": "web"}
        if action == "defer":
            records = [{**base, "kind": "deferral", "approver": self.owner_code, "approved_on": stamp[:10],
                        "reason": clean_reason, "approval": OWNER_SOLE, "notes": ""}]
        else:
            records = [
                {**base, "kind": "review", "decision": "correct" if action == "approve" else "wrong",
                 "shown": shown_digest(zomi_text(snapshot)), "reviewer": self.owner_code, "reviewed_on": stamp[:10],
                 "notes": ""},
                {**base, "kind": "approval", "decision": action, "approver": self.owner_code,
                 "approved_on": stamp[:10], "approval": OWNER_SOLE, "notes": clean_reason or ""},
            ]
        return self.append_web_records(
            records, expected_row_version=expected_row_version, expected_content_hash=expected_content_hash,
            new_status=outcome.status, new_review_status=outcome.review_status,
            actor_user_id=actor_user_id, request_id=request_id)

    # ------------------------------------------------------------------ entry edits

    def edit_entry(
        self,
        entry_id: str,
        changes: Mapping[str, Any],
        *,
        expected_row_version: int,
        reason: str | None = None,
        actor_user_id: UUID | None = None,
        request_id: str | None = None,
    ) -> DictionaryRevision:
        """Change an entry's headword, part of speech or type. Never merges or deletes (decision D10).

        If another entry already has the resulting headword and part of speech the edit is refused with
        HeadwordCollision naming that entry; the owner decides what to do about it outside this tool. The entry's senses
        keep their states, but their content hash covers the entry fields, so their approvals become stale. An entry
        with a published sense, or itself published or merged, is read-only."""
        allowed = ("headword", "part_of_speech", "entry_type")
        unknown = [name for name in changes if name not in allowed]
        if unknown:
            raise InvalidChange(f"{len(unknown)} field(s) cannot be edited; the editable fields are {', '.join(allowed)}")
        if not changes:
            raise InvalidChange("nothing to change")
        plan: dict[str, Any] = {}
        if "headword" in changes:
            plan["headword"] = _clean(changes["headword"], "headword", required=True)
        if "part_of_speech" in changes:
            pos = _clean(changes["part_of_speech"], "part_of_speech")
            if pos is not None and len(pos) > 16:
                raise InvalidChange("part_of_speech is at most 16 characters")
            plan["part_of_speech"] = pos
        if "entry_type" in changes:
            if changes["entry_type"] not in ENTRY_TYPES:
                raise InvalidChange(f"entry_type is one of {', '.join(ENTRY_TYPES)}")
            plan["entry_type"] = changes["entry_type"]
        clean_reason = _clean(reason, "reason")

        with self._guard_locks():
            self._lock()
            entry = self.session.scalars(
                select(DictionaryEntry).where(DictionaryEntry.id == entry_id).with_for_update()
                .execution_options(populate_existing=True)).first()
            if entry is None:
                raise UnknownTarget("no such entry")
            if entry.status in ("published", "merged") or self.session.scalar(
                    select(func.count()).select_from(DictionarySense).where(
                        DictionarySense.entry_id == entry_id, DictionarySense.status == "published")):
                raise PublishedReadOnly("a published or merged entry is read-only in the Review Center")
            if entry.row_version != expected_row_version:
                raise ReviewConflict("the entry changed since you opened it")
            before = {f: getattr(entry, f) for f in plan}
            fields = sorted(f for f in plan if plan[f] != before[f])
            if not fields:
                raise InvalidChange("the change does not alter the entry")
            new = {"headword": plan.get("headword", entry.headword),
                   "part_of_speech": plan["part_of_speech"] if "part_of_speech" in plan else entry.part_of_speech}
            key, pos_key = match_key(new["headword"]), new["part_of_speech"] or ""
            other = self.session.scalar(select(DictionaryEntry.id).where(
                DictionaryEntry.match_key == key, DictionaryEntry.pos_key == pos_key, DictionaryEntry.id != entry_id))
            if other is not None:
                raise HeadwordCollision(other)
            with self.session.begin_nested():
                hash_before = self._entry_hash(entry)
                for field in fields:
                    setattr(entry, field, plan[field])
                entry.match_key, entry.pos_key = key, pos_key
                entry.row_version = entry.row_version + 1
                entry.updated_at = func.now()
                self.session.flush()
                self.session.expire(entry)
                hash_after = self._entry_hash(entry)
                number = (self.session.scalar(
                    select(func.coalesce(func.max(DictionaryRevision.revision_no), 0)).where(
                        DictionaryRevision.target_type == "entry", DictionaryRevision.target_id == entry_id)) or 0) + 1
                revision = DictionaryRevision(
                    target_type="entry", target_id=entry_id, revision_no=number, changed_fields=fields,
                    before={f: before[f] for f in fields}, after={f: plan[f] for f in fields},
                    content_hash_before=hash_before, content_hash_after=hash_after, actor_code=self.owner_code,
                    actor_user_id=actor_user_id, reason=clean_reason, request_id=request_id)
                self.session.add(revision)
                self.session.add(AuditEvent(
                    actor_user_id=actor_user_id, action="dictionary.entry_edited", target_type="dictionary_entry",
                    target_id=entry_id, request_id=request_id,
                    event_data={"revision_no": number, "changed_fields": fields, "row_version": entry.row_version}))
                self.session.flush()
        return revision

    @staticmethod
    def _entry_hash(entry: DictionaryEntry) -> str:
        return content_hash({"headword": entry.headword, "part_of_speech": entry.part_of_speech,
                             "entry_type": entry.entry_type})

    # ------------------------------------------------------------------ internals

    @staticmethod
    def _check_stream(stream: str) -> None:
        if stream not in STREAMS:
            raise ValueError(f"stream must be one of {', '.join(STREAMS)}")

    @contextmanager
    def _guard_locks(self) -> Iterator[None]:
        """Bound every wait for a lock, and report a timeout as ReviewBusy instead of waiting forever."""
        try:
            self.session.execute(text("SELECT set_config('lock_timeout', :timeout, true)"), {"timeout": LOCK_TIMEOUT})
            yield
        except DBAPIError as error:
            if getattr(error.orig, "sqlstate", None) == "55P03":
                raise ReviewBusy("another change is in progress; try again") from None
            raise

    def _lock(self) -> None:
        self.session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": RECORD_LOCK_KEY})

    def _locked_sense(self, sense_id: str) -> DictionarySense:
        # populate_existing: a sense already loaded in this session must be re-read after the lock is taken, or a
        # change committed meanwhile would go unseen.
        sense = self.session.scalars(
            select(DictionarySense).where(DictionarySense.id == sense_id).with_for_update()
            .execution_options(populate_existing=True)).first()
        if sense is None:
            raise UnknownTarget("no such sense")
        return sense

    def _check_current(self, sense: DictionarySense, expected_row_version: int, expected_hash: str) -> None:
        if sense.row_version != expected_row_version:
            raise ReviewConflict("the sense changed since you opened it")
        if content_hash(self._snapshot_of(sense)) != expected_hash:
            raise StaleDecision("the sense content changed since you opened it")

    def _row(self, stream: str, position: int, record_id: str, record: dict[str, Any], *, origin: str,
             import_id: UUID | None, content_hash: str | None = None,
             expected_row_version: int | None = None) -> DictionaryReviewRecord:
        kind = record.get("kind", "review")
        is_review = kind == "review"
        return DictionaryReviewRecord(
            stream=stream, position=position, record_id=record_id, import_id=import_id, origin=origin, kind=kind,
            sense_id=record["sense_id"], actor_code=record["reviewer"] if is_review else record["approver"],
            decided_on=record["reviewed_on"] if is_review else record["approved_on"], batch=record.get("batch"),
            content_hash=content_hash, expected_row_version=expected_row_version, record=record)

    def _append_record_row(self, record: dict[str, Any], *, content_hash: str, expected_row_version: int) -> int:
        stream = STREAM_OF_KIND[record.get("kind", "review")]
        earlier = self.session.scalar(select(func.count()).select_from(DictionaryReviewRecord).where(
            DictionaryReviewRecord.record == record))
        record_id = hashlib.sha256(f"{canonical(record)}\0{earlier}".encode("utf-8")).hexdigest()
        position = self.session.scalar(select(func.coalesce(func.max(DictionaryReviewRecord.position) + 1, 0)).where(
            DictionaryReviewRecord.stream == stream))
        self.session.add(self._row(stream, position, record_id, record, origin="web", import_id=None,
                                   content_hash=content_hash, expected_row_version=expected_row_version))
        return position

    def _plan(self, changes: Mapping[str, Any]) -> dict[str, Any]:
        """Validate every requested change and return what to apply. Touches nothing."""
        plan: dict[str, Any] = {}
        for field in SCALAR_FIELDS:
            if field in changes:
                value = _clean(changes[field], field)
                if field == "usage_tier" and value is not None and not re.fullmatch(r"[A-Z0-9]{1,2}", value):
                    raise InvalidChange("usage_tier must be one or two capital letters or digits")
                plan[field] = value
        if "equivalents" in changes:
            rows, counters = [], {}
            for item in self._list(changes["equivalents"], "equivalents"):
                language, kind = item.get("language"), item.get("kind", "equivalent")
                if language not in EQUIVALENT_LANGUAGES or kind not in EQUIVALENT_KINDS:
                    raise InvalidChange("an equivalent needs a language (ctd or my) and a kind (equivalent or gloss)")
                counters[language] = counters.get(language, 0) + 1
                rows.append({"language": language, "kind": kind, "position": counters[language],
                             "text": _clean(item.get("text"), "equivalent text", required=True)})
            plan["equivalents"] = rows
        if "examples" in changes:
            rows, counters = [], {}
            for item in self._list(changes["examples"], "examples"):
                kind = item.get("kind", "example")
                if kind not in EXAMPLE_KINDS:
                    raise InvalidChange("an example kind is example or phrase")
                english, ctd = _clean(item.get("english"), "example"), _clean(item.get("ctd"), "example")
                if english is None and ctd is None:
                    raise InvalidChange("an example needs English or Zomi text")
                counters[kind] = counters.get(kind, 0) + 1
                rows.append({"kind": kind, "position": counters[kind], "english": english, "ctd": ctd})
            plan["examples"] = rows
        return plan

    def _apply(self, sense: DictionarySense, plan: Mapping[str, Any]) -> None:
        for field in SCALAR_FIELDS:
            if field in plan:
                setattr(sense, field, plan[field])
        if "equivalents" in plan:
            self.session.execute(delete(DictionaryEquivalent).where(DictionaryEquivalent.sense_id == sense.id))
            self.session.add_all(DictionaryEquivalent(sense_id=sense.id, **row) for row in plan["equivalents"])
        if "examples" in plan:
            self.session.execute(delete(DictionaryExample).where(DictionaryExample.sense_id == sense.id))
            self.session.add_all(DictionaryExample(sense_id=sense.id, **row) for row in plan["examples"])

    @staticmethod
    def _list(value: Any, name: str) -> list[Mapping[str, Any]]:
        if not isinstance(value, list) or not all(isinstance(item, Mapping) for item in value) or len(value) > 100:
            raise InvalidChange(f"{name} must be a list of at most 100 objects")
        return value
