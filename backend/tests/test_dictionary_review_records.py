"""Owner Review Center data layer, RC-1 (docs/SZSD_OWNER_REVIEW_CENTER_V1.md).

Synthetic data only: every Zomi and English string is a placeholder, never language data. Database tests run inside a
transaction that is rolled back, except the one concurrency test, which commits and cleans up after itself."""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))
sys.path.insert(0, str(BACKEND_ROOT / "scripts"))
sys.path.insert(0, str(BACKEND_ROOT.parent / "ml_pipeline" / "scripts"))

import dictionary_review as legacy  # type: ignore  # noqa: E402
import dictionary_reviews as dr  # type: ignore  # noqa: E402
from sqlalchemy import func, select, text  # noqa: E402
from sqlalchemy.exc import DBAPIError  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from database import get_database_engine  # noqa: E402
from dictionary.review_repository import (  # noqa: E402
    DictionaryReviewRepository,
    RECORD_LOCK_KEY,
    InvalidChange,
    NotOwner,
    PublishedReadOnly,
    RecordImportConflict,
    ReviewConflict,
    ReviewBusy,
    StaleDecision,
    UnknownTarget,
    content_hash,
    validate_record,
    zomi_text,
)
from models import (  # noqa: E402
    AuditEvent,
    User,
    DictionaryEntry,
    DictionaryEquivalent,
    DictionaryReviewRecord,
    DictionaryRevision,
    DictionarySense,
    DictionarySource,
)

MARK = "SYNTHETIC_TEXT_THAT_MUST_NOT_LEAK"
SENSE = "ZD-990501"
OTHER = "ZD-990502"


def review(sense: str = SENSE, **over) -> dict:
    record = {"kind": "review", "sense_id": sense, "decision": "correct", "correction": "", "shown": "a" * 40,
              "reviewer": "O01", "reviewed_on": "2026-12-01", "recorded_at": "2026-12-01T10:00:00Z",
              "batch": "t-0001", "notes": ""}
    record.update(over)
    return record


def approval(sense: str = SENSE, **over) -> dict:
    record = {"kind": "approval", "sense_id": sense, "decision": "approve", "approver": "O01",
              "approval": "owner_sole", "approved_on": "2026-12-01", "recorded_at": "2026-12-01T10:01:00Z",
              "batch": "t-0001", "notes": ""}
    record.update(over)
    return record


def deferral(sense: str = SENSE, **over) -> dict:
    record = {"kind": "deferral", "sense_id": sense, "approver": "O01", "approval": "owner_sole",
              "approved_on": "2026-12-02", "recorded_at": "2026-12-02T09:00:00Z", "reason": "later", "batch": "web",
              "notes": ""}
    record.update(over)
    return record


class DeferralContract(unittest.TestCase):
    """The new `deferral` kind in the existing review contract (decision D3). Old files are unaffected."""

    def test_a_valid_deferral(self) -> None:
        self.assertEqual(dr.validate(deferral()), [])

    def test_only_the_owner_can_defer_and_a_reason_is_required(self) -> None:
        self.assertTrue(dr.validate(deferral(approval=None)))
        self.assertTrue(dr.validate({k: v for k, v in deferral().items() if k != "approval"}))
        self.assertTrue(dr.validate(deferral(reason="")))
        self.assertTrue(dr.validate(deferral(approver="the owner")))

    def test_unknown_kinds_are_still_rejected(self) -> None:
        self.assertTrue(dr.validate({"kind": "mystery", "sense_id": SENSE}))

    def test_a_deferral_changes_no_review_status(self) -> None:
        base = [review(), approval()]
        self.assertEqual({s: d.status for s, d in dr.decide(base).items()},
                         {s: d.status for s, d in dr.decide(base + [deferral()]).items()})
        self.assertEqual(dr.decide(base)[SENSE].status, dr.HUMAN_APPROVED)

    def test_a_later_record_lifts_the_deferral(self) -> None:
        self.assertEqual(dr.deferred_senses([review(), deferral()]), {SENSE})
        self.assertEqual(dr.deferred_senses([deferral(), review()]), set())
        self.assertEqual(dr.deferred_senses([deferral(SENSE), deferral(OTHER), approval(OTHER)]), {SENSE})

    def test_files_without_deferrals_load_as_before(self) -> None:
        self.assertEqual(dr.deferred_senses([review(), approval()]), set())


class RecordValidationParity(unittest.TestCase):
    """The repository's validate_record must accept and refuse exactly what dictionary_reviews.validate does."""

    def revision(self, **over) -> dict:
        record = {"kind": "revision", "sense_id": SENSE, "before": "A", "after": "B", "proposed_by": ["O01"],
                  "approver": "O01", "approval": "owner_sole", "approved_on": "2026-12-01"}
        record.update(over)
        return record

    def test_both_validators_agree_on_a_table_of_cases(self) -> None:
        drop = lambda record, key: {k: v for k, v in record.items() if k != key}  # noqa: E731
        cases = [
            review(), review(decision="fix", correction="ZOMI_FIX"), review(decision="fix", correction=""),
            review(decision="maybe"), review(reviewer="a name"), review(sense="ZD-1"), drop(review(), "shown"),
            approval(), approval(decision="reject"), approval(decision="hold"), approval(approver="x"),
            approval(approval="two_people"), drop(approval(), "approval"), drop(approval(), "approved_on"),
            deferral(), drop(deferral(), "approval"), deferral(reason=""), deferral(approver="owner"),
            self.revision(), self.revision(after="A"), self.revision(after=" A "), self.revision(proposed_by="O01"),
            self.revision(proposed_by=["O01", "R01"]), self.revision(approver="E01"),
            self.revision(approver="E01", approval=None), self.revision(approval=None, proposed_by=["R01"]),
            drop(self.revision(), "before"), {"kind": "declined", "sense_id": SENSE, "after": "B", "approver": "E01",
                                              "approved_on": "2026-12-01"},
            {"kind": "declined", "sense_id": SENSE, "after": "", "approver": "E01", "approved_on": "2026-12-01"},
            {"kind": "mystery", "sense_id": SENSE},
        ]
        for case in cases:
            expected_ok = dr.validate(case) == []
            try:
                validate_record(case)
                accepted = True
            except InvalidChange:
                accepted = False
            self.assertEqual(accepted, expected_ok, json.dumps(case)[:120])


class ContentHash(unittest.TestCase):
    base = {"entry": {"headword": "H", "part_of_speech": "n.", "entry_type": "word"},
            "sense": {"definition_en": "d", "explanation_ctd": None, "usage_tier": "A", "domain": None, "sense_number": 1},
            "equivalents": [{"language": "ctd", "kind": "equivalent", "position": 1, "text": "ZOMI_A"},
                            {"language": "ctd", "kind": "equivalent", "position": 2, "text": "ZOMI_B"}],
            "examples": []}

    def test_it_is_stable_and_order_of_keys_does_not_matter(self) -> None:
        reordered = json.loads(json.dumps(self.base, sort_keys=True))
        self.assertEqual(content_hash(self.base), content_hash(reordered))
        self.assertRegex(content_hash(self.base), r"^[0-9a-f]{64}$")

    def test_any_reviewed_field_changes_it(self) -> None:
        seen = {content_hash(self.base)}
        for mutate in (
            lambda s: s["entry"].__setitem__("headword", "H2"),
            lambda s: s["sense"].__setitem__("definition_en", "d2"),
            lambda s: s["sense"].__setitem__("usage_tier", "B"),
            lambda s: s["equivalents"][0].__setitem__("text", "ZOMI_C"),
            lambda s: s["equivalents"].reverse(),
            lambda s: s["examples"].append({"kind": "example", "position": 1, "english": "e", "ctd": None}),
        ):
            copy = json.loads(json.dumps(self.base))
            mutate(copy)
            seen.add(content_hash(copy))
        self.assertEqual(len(seen), 7)

    def test_zomi_text_matches_the_review_scripts_view(self) -> None:
        snapshot = json.loads(json.dumps(self.base))
        self.assertEqual(zomi_text(snapshot), "ZOMI_A ; ZOMI_B")
        snapshot["sense"]["explanation_ctd"] = "ZOMI_EXPLAIN"
        self.assertEqual(zomi_text(snapshot), "ZOMI_A ; ZOMI_B | ZOMI_EXPLAIN")


@unittest.skipUnless(os.getenv("SIAMSIL_DATABASE_URL"), "application database is not configured")
class RepositoryTests(unittest.TestCase):
    def setUp(self) -> None:
        engine = get_database_engine()
        if engine is None:
            self.skipTest("application database is not configured")
        self.connection = engine.connect()
        self.transaction = self.connection.begin()
        self.session = Session(bind=self.connection, join_transaction_mode="create_savepoint")
        if self.session.scalar(select(DictionaryReviewRecord.position).limit(1)) is not None:
            self.skipTest("dictionary_review_records already holds records")
        self.repo = DictionaryReviewRepository(self.session)
        self.seed()

    def tearDown(self) -> None:
        self.session.close()
        self.transaction.rollback()
        self.connection.close()

    def seed(self) -> None:
        self.session.add(DictionarySource(id="test_rc1", title="t", file_name="t.x", sha256="a" * 64, rights_key="x",
                                          rights={"display": "needs_review"}, records=2))
        self.session.add(DictionaryEntry(id="ZE-990501", headword="rc1-headword", match_key="rc1-headword",
                                         part_of_speech="n.", pos_key="n.", entry_type="word"))
        self.session.flush()
        for sense_id, number in ((SENSE, 1), (OTHER, 2)):
            self.session.add(DictionarySense(id=sense_id, entry_id="ZE-990501", source_id="test_rc1",
                                             source_record_id=sense_id, sense_number=number, definition_en="DEF",
                                             explanation_ctd=None, usage_tier="A", raw={"original": sense_id}))
        self.session.flush()
        self.session.add_all([
            DictionaryEquivalent(sense_id=SENSE, language="ctd", kind="equivalent", position=1, text="ZOMI_A"),
            DictionaryEquivalent(sense_id=SENSE, language="my", kind="equivalent", position=1, text="MY_A"),
            DictionaryEquivalent(sense_id=OTHER, language="ctd", kind="equivalent", position=1, text="ZOMI_X"),
        ])
        self.session.flush()

    def state(self, sense: str = SENSE):
        return self.repo.state(sense)

    # --------------------------------------------------------------- schema and append-only guarantees

    def test_new_columns_default_to_version_one_and_existing_data_is_untouched(self) -> None:
        sense = self.session.get(DictionarySense, SENSE)
        self.assertEqual(sense.row_version, 1)
        self.assertEqual(sense.raw, {"original": SENSE})
        self.assertEqual(self.session.get(DictionaryEntry, "ZE-990501").row_version, 1)

    def test_history_tables_refuse_update_delete_and_truncate(self) -> None:
        self.repo.import_records([review()], stream="reviews", source_name="t.jsonl", source_sha256="b" * 64)
        self.repo.edit_sense(SENSE, {"definition_en": "NEW"}, expected_row_version=1,
                             expected_content_hash=self.state().content_hash)
        for statement in (
            "UPDATE dictionary_review_records SET kind = 'review'",
            "DELETE FROM dictionary_review_records",
            "TRUNCATE dictionary_review_records",
            "UPDATE dictionary_revisions SET reason = 'x'",
            "DELETE FROM dictionary_revisions",
            "TRUNCATE dictionary_revisions",
            "UPDATE audit_events SET action = 'x'",
            "DELETE FROM audit_events",
            "TRUNCATE audit_events",
        ):
            with self.subTest(statement=statement):
                savepoint = self.session.begin_nested()
                with self.assertRaises(DBAPIError) as raised:
                    self.session.execute(text(statement))
                savepoint.rollback()
                self.assertIn("append-only", str(raised.exception))

    # --------------------------------------------------------------- import and export parity

    def test_import_then_export_is_identical_and_decides_the_same(self) -> None:
        records = [review(), approval(), review(OTHER, reviewer="O01", decision="wrong"), deferral(OTHER)]
        for record in records:
            self.assertEqual(dr.validate(record), [])
        result = self.repo.import_records(records, stream="reviews", source_name="t.jsonl", source_sha256="b" * 64)
        self.assertEqual((result.records_in_file, result.already_stored, result.added), (4, 0, 4))
        stored = self.repo.records("reviews")
        self.assertEqual([dr.dumps(r) for r in stored], [dr.dumps(r) for r in records])  # byte for byte
        self.assertEqual({s: d.status for s, d in dr.decide(stored).items()},
                         {s: d.status for s, d in dr.decide(records).items()})
        self.assertEqual(dr.deferred_senses(stored), {OTHER})

    def test_importing_again_adds_nothing_and_an_appended_file_adds_only_the_new_records(self) -> None:
        records = [review(), approval()]
        self.repo.import_records(records, stream="reviews", source_name="t.jsonl", source_sha256="b" * 64)
        again = self.repo.import_records(records, stream="reviews", source_name="t.jsonl", source_sha256="b" * 64)
        self.assertEqual((again.already_stored, again.added), (2, 0))
        longer = self.repo.import_records(records + [deferral()], stream="reviews", source_name="t.jsonl", source_sha256="c" * 64)
        self.assertEqual((longer.already_stored, longer.added), (2, 1))
        self.assertEqual(len(self.repo.records("reviews")), 3)

    def test_a_file_whose_history_differs_is_refused_and_stores_nothing(self) -> None:
        self.repo.import_records([review(), approval()], stream="reviews", source_name="t.jsonl", source_sha256="b" * 64)
        savepoint = self.session.begin_nested()
        with self.assertRaises(RecordImportConflict):
            self.repo.import_records([review(notes="edited"), approval()], stream="reviews", source_name="t.jsonl", source_sha256="d" * 64)
        savepoint.rollback()
        self.assertEqual(len(self.repo.records("reviews")), 2)

    def test_records_that_are_not_dictionary_review_records_are_refused(self) -> None:
        for bad in ({"kind": "mystery", "sense_id": SENSE}, {"kind": "review", "sense_id": "not-an-id"}):
            savepoint = self.session.begin_nested()
            with self.assertRaises(RecordImportConflict):
                self.repo.import_records([bad], stream="reviews", source_name="t.jsonl", source_sha256="b" * 64)
            savepoint.rollback()

    def test_two_identical_lines_stay_two_records(self) -> None:
        records = [review(), review()]
        self.repo.import_records(records, stream="reviews", source_name="t.jsonl", source_sha256="b" * 64)
        self.assertEqual(len(self.repo.records("reviews")), 2)
        self.assertEqual(self.repo.import_records(records, stream="reviews", source_name="t.jsonl", source_sha256="b" * 64).added, 0)

    # --------------------------------------------------------------- web decisions

    def decide(self, record: dict, **over):
        state = self.state(record["sense_id"])
        kwargs = dict(expected_row_version=state.row_version, expected_content_hash=state.content_hash)
        kwargs.update(over)
        return self.repo.append_web_record(record, **kwargs)

    def test_an_owner_decision_is_stored_in_the_contract_shape_and_the_state_and_version_move(self) -> None:
        self.decide(review())
        position = self.decide(approval(), new_status="approved", new_review_status="approved")
        self.assertEqual(position, 1)
        stored = self.repo.records("reviews")
        self.assertEqual(dr.decide(stored)[SENSE].status, dr.HUMAN_APPROVED)
        after = self.state()
        self.assertEqual((after.status, after.review_status, after.row_version), ("approved", "approved", 3))
        row = self.session.scalars(select(DictionaryReviewRecord).where(DictionaryReviewRecord.position == 1)).one()
        self.assertEqual((row.origin, row.import_id, row.actor_code), ("web", None, "O01"))
        self.assertEqual(row.expected_row_version, 2)

    def test_web_records_continue_after_imported_records_and_export_round_trips(self) -> None:
        self.repo.import_records([review(OTHER)], stream="reviews", source_name="t.jsonl", source_sha256="b" * 64)
        self.assertEqual(self.decide(review()), 1)
        stored = self.repo.records("reviews")
        again = self.repo.import_records(stored, stream="reviews", source_name="export.jsonl", source_sha256="e" * 64)
        self.assertEqual((again.already_stored, again.added), (2, 0))

    def test_only_the_owner_can_record_and_the_record_must_be_marked_owner_sole(self) -> None:
        with self.assertRaises(NotOwner):
            self.decide(review(reviewer="R01"))
        with self.assertRaises(NotOwner):
            self.decide(approval(approver="E01"))
        with self.assertRaises(InvalidChange):
            self.decide({k: v for k, v in approval().items() if k != "approval"})
        self.assertEqual(self.repo.records("reviews"), [])

    def test_a_stale_row_version_or_hash_is_refused_and_nothing_changes(self) -> None:
        state = self.state()
        with self.assertRaises(ReviewConflict):
            self.repo.append_web_record(review(), expected_row_version=state.row_version + 5,
                                        expected_content_hash=state.content_hash)
        with self.assertRaises(StaleDecision):
            self.repo.append_web_record(review(), expected_row_version=state.row_version, expected_content_hash="0" * 64)
        self.assertEqual((self.repo.records("reviews"), self.state().row_version), ([], 1))

    def test_bad_targets_and_states_are_refused(self) -> None:
        state = self.state()
        with self.assertRaises(UnknownTarget):
            self.repo.append_web_record(review("ZD-999999"), expected_row_version=1, expected_content_hash="0" * 64)
        with self.assertRaises(InvalidChange):
            self.decide(review(), new_status="nonsense")
        with self.assertRaises(PublishedReadOnly):
            self.decide(review(), new_status="published")
        self.assertEqual(self.state().row_version, state.row_version)

    def test_a_deferral_is_recorded_and_reads_back(self) -> None:
        self.decide(deferral(), new_status="deferred")
        self.assertEqual(self.state().status, "deferred")
        self.assertEqual(dr.deferred_senses(self.repo.records("reviews")), {SENSE})

    def test_positions_are_contiguous(self) -> None:
        self.repo.import_records([review(), approval()], stream="reviews", source_name="t.jsonl", source_sha256="b" * 64)
        self.decide(deferral())
        self.decide(review(OTHER))
        positions = list(self.session.scalars(select(DictionaryReviewRecord.position).order_by(DictionaryReviewRecord.position)))
        self.assertEqual(positions, [0, 1, 2, 3])

    # --------------------------------------------------------------- edits and revisions

    def edit(self, changes: dict, sense: str = SENSE, **over):
        state = self.state(sense)
        kwargs = dict(expected_row_version=state.row_version, expected_content_hash=state.content_hash)
        kwargs.update(over)
        return self.repo.edit_sense(sense, changes, **kwargs)

    def test_an_edit_writes_a_revision_bumps_the_version_and_returns_the_sense_to_review(self) -> None:
        self.decide(approval(), new_status="approved", new_review_status="approved")
        before = self.state()
        revision = self.edit({"definition_en": "CHANGED", "domain": "D"}, reason="why")
        after = self.state()
        self.assertEqual(revision.revision_no, 1)
        self.assertEqual(revision.changed_fields, ["definition_en", "domain"])
        self.assertEqual(revision.before, {"definition_en": "DEF", "domain": None})
        self.assertEqual(revision.after, {"definition_en": "CHANGED", "domain": "D"})
        self.assertEqual((revision.content_hash_before, revision.content_hash_after),
                         (before.content_hash, after.content_hash))
        self.assertEqual((after.status, after.review_status, after.row_version),
                         ("in_review", "in_review", before.row_version + 1))
        self.assertEqual(self.edit({"usage_tier": "B"}).revision_no, 2)
        self.assertEqual(len(self.repo.revisions(SENSE)), 2)

    def test_an_approval_made_before_an_edit_is_stale_afterwards(self) -> None:
        seen = self.state()
        self.edit({"definition_en": "CHANGED"})
        with self.assertRaises(StaleDecision if seen.row_version == self.state().row_version else ReviewConflict):
            self.repo.append_web_record(approval(), expected_row_version=seen.row_version,
                                        expected_content_hash=seen.content_hash)
        # even with the new version, the old content hash no longer matches
        with self.assertRaises(StaleDecision):
            self.repo.append_web_record(approval(), expected_row_version=self.state().row_version,
                                        expected_content_hash=seen.content_hash)

    def test_the_imported_raw_data_is_never_modified(self) -> None:
        self.edit({"definition_en": "CHANGED", "equivalents": [{"language": "ctd", "text": "ZOMI_NEW"}]})
        self.assertEqual(self.session.get(DictionarySense, SENSE).raw, {"original": SENSE})

    def test_a_zomi_change_also_writes_the_contract_revision_record(self) -> None:
        self.edit({"equivalents": [{"language": "ctd", "text": "ZOMI_NEW"}, {"language": "my", "text": "MY_A"}]})
        records = self.repo.records("revisions")
        self.assertEqual(len(records), 1)
        self.assertEqual(self.repo.records("reviews"), [])
        self.assertEqual(dr.validate(records[0]), [])
        self.assertEqual((records[0]["kind"], records[0]["before"], records[0]["after"]), ("revision", "ZOMI_A", "ZOMI_NEW"))
        self.assertEqual(records[0]["approval"], "owner_sole")
        self.assertEqual(dr.latest_revisions(records)[SENSE]["after"], "ZOMI_NEW")

    def test_a_change_that_leaves_the_zomi_alone_writes_no_contract_record(self) -> None:
        self.edit({"definition_en": "CHANGED"})
        self.assertEqual((self.repo.records("reviews"), self.repo.records("revisions")), ([], []))

    def test_equivalents_and_examples_are_renumbered_and_validated(self) -> None:
        self.edit({"equivalents": [{"language": "ctd", "text": "Z1"}, {"language": "ctd", "text": "Z2"},
                                   {"language": "my", "kind": "gloss", "text": "M1"}],
                   "examples": [{"kind": "example", "english": "E1"}, {"kind": "phrase", "ctd": "P1"}]})
        snapshot = self.repo.sense_snapshot(SENSE)
        self.assertEqual([(e["language"], e["position"], e["text"]) for e in snapshot["equivalents"]],
                         [("ctd", 1, "Z1"), ("ctd", 2, "Z2"), ("my", 1, "M1")])
        self.assertEqual([(e["kind"], e["position"]) for e in snapshot["examples"]], [("example", 1), ("phrase", 1)])
        for bad in ({"equivalents": [{"language": "xx", "text": "t"}]}, {"equivalents": [{"language": "ctd", "text": " "}]},
                    {"examples": [{"kind": "example"}]}, {"examples": "nope"}, {"definition_en": 5},
                    {"usage_tier": "lower"}, {"definition_en": "x" * 5000}, {"definition_en": "a\x00b"}):
            with self.subTest(bad=bad):
                savepoint = self.session.begin_nested()
                with self.assertRaises(InvalidChange):
                    self.edit(bad)
                savepoint.rollback()

    def test_only_allow_listed_fields_can_change_and_a_no_op_is_refused(self) -> None:
        for bad in ({"raw": {}}, {"status": "approved"}, {"row_version": 9}, {"entry_id": "ZE-1"}, {}):
            with self.subTest(bad=bad):
                with self.assertRaises(InvalidChange):
                    self.edit(bad)
        with self.assertRaises(InvalidChange):
            self.edit({"definition_en": "DEF"})  # the same value
        self.assertEqual(self.state().row_version, 1)

    def test_a_published_sense_is_read_only(self) -> None:
        self.session.get(DictionarySense, SENSE).status = "published"
        self.session.flush()
        with self.assertRaises(PublishedReadOnly):
            self.edit({"definition_en": "CHANGED"})

    def test_edits_are_refused_for_a_stale_version_or_hash(self) -> None:
        state = self.state()
        with self.assertRaises(ReviewConflict):
            self.repo.edit_sense(SENSE, {"definition_en": "X"}, expected_row_version=7, expected_content_hash=state.content_hash)
        with self.assertRaises(StaleDecision):
            self.repo.edit_sense(SENSE, {"definition_en": "X"}, expected_row_version=1, expected_content_hash="0" * 64)
        with self.assertRaises(UnknownTarget):
            self.repo.edit_sense("ZD-999998", {"definition_en": "X"}, expected_row_version=1, expected_content_hash="0" * 64)

    def test_the_two_existing_files_import_as_two_histories(self) -> None:
        reviews = [review(), approval()]
        revisions = [
            {"kind": "revision", "sense_id": SENSE, "before": "ZOMI_A", "after": "ZOMI_B", "proposed_by": ["O01"],
             "approver": "O01", "approval": "owner_sole", "approved_on": "2026-12-01"},
            {"kind": "declined", "sense_id": OTHER, "after": "ZOMI_Y", "approver": "O01", "approved_on": "2026-12-01"},
        ]
        for record in reviews + revisions:
            self.assertEqual(dr.validate(record), [])
        first = self.repo.import_records(reviews, stream="reviews", source_name="dictionary-reviews.jsonl", source_sha256="1" * 64)
        second = self.repo.import_records(revisions, stream="revisions", source_name="dictionary-revisions.jsonl", source_sha256="2" * 64)
        self.assertEqual((first.added, second.added), (2, 2))
        self.assertEqual(self.repo.records("reviews"), reviews)
        self.assertEqual(self.repo.records("revisions"), revisions)
        self.assertEqual(self.repo.import_records(reviews, stream="reviews", source_name="a", source_sha256="3" * 64).added, 0)
        savepoint = self.session.begin_nested()
        with self.assertRaises(RecordImportConflict):
            self.repo.import_records(revisions, stream="reviews", source_name="wrong.jsonl", source_sha256="4" * 64)
        savepoint.rollback()
        with self.assertRaises(ValueError):
            self.repo.records("everything")

    def test_an_owner_sole_record_that_does_not_name_the_owner_is_refused_on_import(self) -> None:
        bad = approval(approver="E01")  # the file contract alone accepts it: owner_sole with a roster code
        self.assertEqual(dr.validate(bad), [])
        with self.assertRaises(RecordImportConflict):
            self.repo.import_records([bad], stream="reviews", source_name="t.jsonl", source_sha256="b" * 64)
        also = {"kind": "revision", "sense_id": SENSE, "before": "A", "after": "B", "proposed_by": ["E01"],
                "approver": "E01", "approval": "owner_sole", "approved_on": "2026-12-01"}
        self.assertEqual(dr.validate(also), [])
        with self.assertRaises(RecordImportConflict):
            self.repo.import_records([also], stream="revisions", source_name="t.jsonl", source_sha256="b" * 64)

    def test_an_incomplete_or_invalid_record_is_never_stored(self) -> None:
        for bad in (review(decision="fix", correction=""), {k: v for k, v in review().items() if k != "shown"},
                    approval(decision="hold"), deferral(reason=""), {"kind": "mystery", "sense_id": SENSE}):
            with self.assertRaises(InvalidChange):
                self.decide(bad)
        self.assertEqual((self.repo.records("reviews"), self.state().row_version), ([], 1))

    def test_an_approval_pair_is_stored_together_and_all_or_nothing(self) -> None:
        state = self.state()
        positions = self.repo.append_web_records(
            [review(), approval()], expected_row_version=state.row_version, expected_content_hash=state.content_hash,
            new_status="approved", new_review_status="approved")
        self.assertEqual(positions, [0, 1])
        self.assertEqual(self.state().row_version, state.row_version + 1)  # one decision, one bump
        self.assertEqual(dr.decide(self.repo.records("reviews"))[SENSE].status, dr.HUMAN_APPROVED)
        event = self.session.scalars(select(AuditEvent).where(AuditEvent.action == "dictionary.decision_recorded")).one()
        self.assertEqual(event.event_data["kinds"], ["review", "approval"])
        # a bad second record, a record for another sense, a non-owner and an empty list store nothing
        fresh = self.state()
        for bad in ([review(), approval(decision="hold")], [review(), approval(OTHER)], [review(), approval(approver="E01")], []):
            with self.assertRaises((InvalidChange, NotOwner)):
                self.repo.append_web_records(bad, expected_row_version=fresh.row_version,
                                             expected_content_hash=fresh.content_hash)
        self.assertEqual(len(self.repo.records("reviews")), 2)
        self.assertEqual(self.state().row_version, fresh.row_version)

    def test_the_web_cannot_write_revision_or_declined_records_directly(self) -> None:
        forged = {"kind": "revision", "sense_id": SENSE, "before": "ZOMI_A", "after": "FORGED", "proposed_by": ["O01"],
                  "approver": "O01", "approval": "owner_sole", "approved_on": "2026-12-01"}
        declined = {"kind": "declined", "sense_id": SENSE, "after": "X", "approver": "O01", "approved_on": "2026-12-01"}
        for record in (forged, declined):
            self.assertEqual(dr.validate(record), [])  # valid in the file contract
            with self.assertRaises(InvalidChange):
                self.decide(record)
        self.assertEqual((self.repo.records("revisions"), self.state().row_version), ([], 1))

    def test_a_published_sense_takes_no_decision_and_no_edit(self) -> None:
        self.session.get(DictionarySense, SENSE).status = "published"
        self.session.flush()
        with self.assertRaises(PublishedReadOnly):
            self.decide(approval(), new_status="approved")
        self.assertEqual(self.repo.records("reviews"), [])
        self.assertEqual(self.session.get(DictionarySense, SENSE).status, "published")

    def test_a_refused_edit_leaves_nothing_behind(self) -> None:
        before, version = self.repo.sense_snapshot(SENSE), self.state().row_version
        attempts = (
            {"equivalents": [{"language": "my", "text": "MY_ONLY"}]},  # fails late: it would remove all the Zomi
            {"equivalents": [{"language": "ctd", "text": "OK_ROW"}, {"language": "zz", "text": "BAD_ROW"}]},  # fails early
            {"definition_en": "CHANGED", "usage_tier": "lower"},  # one good field, one bad
        )
        for attempt in attempts:
            with self.assertRaises(InvalidChange):
                self.edit(attempt)
            self.assertEqual(self.repo.sense_snapshot(SENSE), before)
            self.assertEqual(self.state().row_version, version)
        self.assertEqual(self.repo.revisions(SENSE), [])
        self.assertEqual(self.session.scalar(select(func.count()).select_from(AuditEvent).where(
            AuditEvent.action == "dictionary.sense_edited")), 0)

    def test_zomi_added_to_a_sense_that_had_none_is_revised_but_not_written_as_a_contract_record(self) -> None:
        self.session.add(DictionarySense(id="ZD-990503", entry_id="ZE-990501", source_id="test_rc1",
                                         source_record_id="x", sense_number=3, definition_en="DEF", raw={}))
        self.session.flush()
        revision = self.edit({"equivalents": [{"language": "ctd", "text": "ZOMI_NEW"}]}, sense="ZD-990503")
        self.assertEqual(revision.changed_fields, ["equivalents"])
        self.assertEqual(self.repo.records("revisions"), [])
        event = self.session.scalars(select(AuditEvent).where(AuditEvent.action == "dictionary.sense_edited")).one()
        self.assertEqual(event.event_data["contract_record"], "not_representable")

    def test_deleting_a_user_clears_the_actor_without_opening_the_history(self) -> None:
        user = User(display_name="synthetic")
        self.session.add(user)
        self.session.flush()
        revision = self.edit({"definition_en": "X"}, actor_user_id=user.id, reason="because")
        self.session.add(AuditEvent(actor_user_id=user.id, action="test.event", target_type="t", target_id="1"))
        self.session.flush()
        self.session.execute(text("DELETE FROM users WHERE id = :id"), {"id": user.id})
        self.session.flush()
        self.session.expire_all()
        stored = self.session.get(DictionaryRevision, revision.id)
        self.assertIsNone(stored.actor_user_id)
        self.assertEqual((stored.reason, stored.revision_no), ("because", 1))
        self.assertIsNone(self.session.scalars(select(AuditEvent.actor_user_id).where(AuditEvent.action == "test.event")).one())
        for statement in ("UPDATE audit_events SET action = 'x', actor_user_id = NULL",
                          "UPDATE dictionary_revisions SET reason = 'x', actor_user_id = NULL"):
            savepoint = self.session.begin_nested()
            with self.assertRaises(DBAPIError):
                self.session.execute(text(statement))
            savepoint.rollback()

    def test_legacy_tools_accept_the_web_revision_and_only_bump_the_version_on_a_real_change(self) -> None:
        self.edit({"equivalents": [{"language": "ctd", "text": "ZOMI_NEW"}]})
        revisions = dr.latest_revisions(self.repo.records("revisions"))
        version = self.state().row_version
        counts = legacy.apply_revisions(self.session, revisions)
        self.assertEqual((counts["already"], counts["written"], counts["changed_since"]), (1, 0, 0))
        self.assertEqual(self.state().row_version, version + 1)  # the status really changed to approved
        legacy.apply_revisions(self.session, revisions)
        self.assertEqual(self.state().row_version, version + 1)  # nothing changed, so no bump

    def test_the_legacy_revision_writer_bumps_the_version(self) -> None:
        version = self.state().row_version
        legacy.write_revision(self.session, SENSE, "ZOMI_Q")
        self.session.flush()
        self.assertEqual(self.state().row_version, version + 1)

    # --------------------------------------------------------------- privacy

    def test_audit_events_and_error_messages_never_carry_dictionary_text(self) -> None:
        self.edit({"definition_en": f"{MARK} one", "equivalents": [{"language": "ctd", "text": f"{MARK} two"}]},
                  reason="because")
        self.decide(approval(notes=""), new_status="approved", new_review_status="approved")
        events = self.session.scalars(select(AuditEvent).where(AuditEvent.action.like("dictionary.%"))).all()
        self.assertEqual(len(events), 2)
        self.assertNotIn(MARK, json.dumps([e.event_data for e in events]))
        errors = []
        for attempt in (lambda: self.edit({"definition_en": MARK * 1000}),
                        lambda: self.edit({"equivalents": [{"language": "zz", "text": MARK}]}),
                        lambda: self.edit({MARK: "x"})):
            savepoint = self.session.begin_nested()
            try:
                attempt()
            except InvalidChange as error:
                errors.append(str(error))
            savepoint.rollback()
        self.assertEqual(len(errors), 3)
        self.assertNotIn(MARK, " ".join(errors))


@unittest.skipUnless(os.getenv("SIAMSIL_DATABASE_URL") and os.getenv("SIAMSIL_ENVIRONMENT") == "test",
                     "commits to the database; runs only with SIAMSIL_ENVIRONMENT=test")
class ConcurrencyTests(unittest.TestCase):
    """Two owners' tabs (or one owner twice) editing the same sense: exactly one wins, the other gets a conflict."""

    SENSE = "ZD-990577"

    def setUp(self) -> None:
        self.engine = get_database_engine()
        with Session(self.engine) as session:
            if session.scalar(select(DictionaryReviewRecord.position).limit(1)) is not None:
                self.skipTest("dictionary_review_records is not empty")
            session.add(DictionarySource(id="test_rc1_conc", title="t", file_name="t.x", sha256="a" * 64, rights_key="x",
                                         rights={"display": "needs_review"}, records=1))
            session.add(DictionaryEntry(id="ZE-990577", headword="rc1-conc", match_key="rc1-conc", part_of_speech="n.",
                                        pos_key="n.", entry_type="word"))
            session.flush()
            session.add(DictionarySense(id=self.SENSE, entry_id="ZE-990577", source_id="test_rc1_conc",
                                        source_record_id="c1", definition_en="DEF", raw={}))
            session.commit()

    def tearDown(self) -> None:
        with self.engine.begin() as connection:
            for table in ("dictionary_review_records", "dictionary_revisions", "audit_events"):
                connection.execute(text(f"ALTER TABLE {table} DISABLE TRIGGER {table}_append_only"))
            connection.execute(text("DELETE FROM dictionary_revisions WHERE target_id = :id"), {"id": self.SENSE})
            connection.execute(text("DELETE FROM audit_events WHERE target_id = :id"), {"id": self.SENSE})
            for table in ("dictionary_review_records", "dictionary_revisions", "audit_events"):
                connection.execute(text(f"ALTER TABLE {table} ENABLE TRIGGER {table}_append_only"))
            connection.execute(text("DELETE FROM dictionary_senses WHERE id = :id"), {"id": self.SENSE})
            connection.execute(text("DELETE FROM dictionary_entries WHERE id = 'ZE-990577'"))
            connection.execute(text("DELETE FROM dictionary_sources WHERE id = 'test_rc1_conc'"))

    def test_exactly_one_of_two_simultaneous_edits_wins(self) -> None:
        with Session(self.engine) as session:
            state = DictionaryReviewRepository(session).state(self.SENSE)
        start = threading.Barrier(2)
        outcomes: list[str] = []
        lock = threading.Lock()

        def work(value: str) -> None:
            with Session(self.engine) as session:
                repo = DictionaryReviewRepository(session)
                start.wait()
                try:
                    repo.edit_sense(self.SENSE, {"definition_en": value}, expected_row_version=state.row_version,
                                    expected_content_hash=state.content_hash)
                    session.commit()
                    result = "won"
                except (ReviewConflict, StaleDecision):
                    session.rollback()
                    result = "conflict"
            with lock:
                outcomes.append(result)

        threads = [threading.Thread(target=work, args=(value,)) for value in ("ONE", "TWO")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(outcomes), ["conflict", "won"])
        with Session(self.engine) as session:
            repo = DictionaryReviewRepository(session)
            self.assertEqual(repo.state(self.SENSE).row_version, state.row_version + 1)
            self.assertEqual(len(repo.revisions(self.SENSE)), 1)

    def test_a_session_that_loaded_the_sense_earlier_still_sees_a_later_commit(self) -> None:
        with Session(self.engine) as first:
            repo = DictionaryReviewRepository(first)
            state = repo.state(self.SENSE)
            with Session(self.engine) as second:
                DictionaryReviewRepository(second).edit_sense(
                    self.SENSE, {"definition_en": "ELSEWHERE"}, expected_row_version=state.row_version,
                    expected_content_hash=state.content_hash)
                second.commit()
            with self.assertRaises((ReviewConflict, StaleDecision)):
                repo.append_web_record(review(self.SENSE), expected_row_version=state.row_version,
                                       expected_content_hash=state.content_hash)
            first.rollback()

    def test_a_stalled_writer_makes_others_wait_only_briefly(self) -> None:
        with Session(self.engine) as reader:
            state = DictionaryReviewRepository(reader).state(self.SENSE)
        with Session(self.engine) as holder:
            holder.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": RECORD_LOCK_KEY})
            with patch("dictionary.review_repository.LOCK_TIMEOUT", "300ms"), Session(self.engine) as other:
                started = time.monotonic()
                with self.assertRaises(ReviewBusy):
                    DictionaryReviewRepository(other).edit_sense(
                        self.SENSE, {"definition_en": "WAITING"}, expected_row_version=state.row_version,
                        expected_content_hash=state.content_hash)
                self.assertLess(time.monotonic() - started, 5)
                other.rollback()
            holder.rollback()


if __name__ == "__main__":
    unittest.main()
