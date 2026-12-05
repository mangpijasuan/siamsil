"""Owner Review Center, RC-3: decisions, edits, entry edits, idempotency and conflicts
(docs/SZSD_OWNER_REVIEW_CENTER_V1.md sections 9 and 19.5).

Synthetic data only: every Zomi and English string is a placeholder, never language data. Database tests run inside a
transaction that is rolled back, except the one concurrency test, which commits and cleans up after itself."""
from __future__ import annotations

import logging
import sys
import threading
import unicodedata
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

TESTS = Path(__file__).resolve().parent
BACKEND_ROOT = TESTS.parent
for path in (BACKEND_ROOT, TESTS, BACKEND_ROOT.parent / "ml_pipeline" / "scripts"):
    sys.path.insert(0, str(path))

import dictionary_reviews as dr  # type: ignore  # noqa: E402
import test_owner_review_api as base  # type: ignore  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import func, select, text  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from database import get_database_engine  # noqa: E402
from dictionary import decision_machine  # noqa: E402
from dictionary.review_repository import DictionaryReviewRepository, content_hash  # noqa: E402
from identity.schemas import OWNER_ROLE  # noqa: E402
from models import (  # noqa: E402
    AuditEvent, DictionaryEntry, DictionarySense, DictionarySource, OwnerAction, User,
)
from identity.schemas import AuthenticatedUser  # noqa: E402
from models.dictionary_review import DictionaryReviewRecord, DictionaryRevision  # noqa: E402
from owner_review import PRIVACY_HEADERS, writes  # noqa: E402
from owner_review import router as router_module  # noqa: E402
from rate_limit import limiter  # noqa: E402

BASE = base.BASE
MARKER = "WRITE-MARKER-k4x"
S1, S2, S3 = "ZS-990601", "ZS-990602", "ZS-990603"


class RollbackWriter(writes.Writer):
    """Runs each write inside a savepoint of the test's own transaction, so a refused write rolls back alone."""

    def __init__(self, session):
        self.session = session

    @contextmanager
    def transaction(self):
        nested = self.session.begin_nested()
        try:
            yield self.session
        except BaseException:
            nested.rollback()
            raise
        else:
            nested.commit()


def as_owner(user_id) -> AuthenticatedUser:
    return AuthenticatedUser(user_id=user_id, issuer=base.ISSUER, subject=base.PINNED, email=None, display_name="T",
                             locale="en", roles=frozenset([OWNER_ROLE]))


def new_key() -> str:
    return uuid4().hex


class MachineTests(unittest.TestCase):
    def test_table(self) -> None:
        t = decision_machine.transition
        self.assertEqual(t("approve", "draft", "unreviewed", approval_is_current=False).status, "approved")
        self.assertEqual(t("approve", "deferred", "unreviewed", approval_is_current=False).status, "approved")
        self.assertEqual(t("approve", "approved", "approved", approval_is_current=False).status, "approved")  # stale
        self.assertEqual(t("reject", "approved", "approved", approval_is_current=True).status, "rejected")
        defer = t("defer", "in_review", "in_review", approval_is_current=False)
        self.assertEqual((defer.status, defer.review_status), ("deferred", None))
        refused = [
            ("approve", "approved", True), ("approve", "rejected", False), ("reject", "rejected", False),
            ("defer", "approved", False), ("defer", "rejected", False), ("defer", "deferred", False),
            ("approve", "published", False), ("reject", "published", False), ("defer", "published", False),
            ("publish", "draft", False), ("release", "draft", False),
        ]
        for action, status, current in refused:
            with self.subTest(action=action, status=status), self.assertRaises(decision_machine.IllegalTransition):
                t(action, status, "unreviewed", approval_is_current=current)

    def test_nothing_ever_leads_to_published(self) -> None:
        for action in decision_machine.ACTIONS:
            for status in ("draft", "in_review", "approved", "rejected", "deferred"):
                try:
                    outcome = decision_machine.transition(action, status, "unreviewed", approval_is_current=False)
                except decision_machine.IllegalTransition:
                    continue
                self.assertNotEqual(outcome.status, "published")


class WriteBase(unittest.TestCase):
    def setUp(self) -> None:
        engine = get_database_engine()
        if engine is None:
            self.skipTest("application database is not configured")
        self.connection = engine.connect()
        self.transaction = self.connection.begin()
        self.session = Session(bind=self.connection, join_transaction_mode="create_savepoint")
        if self.session.scalar(select(DictionarySense.id).limit(1)) is not None:
            self.skipTest("the dictionary already holds rows")
        base.DataTests.seed(self)
        self.ctx = base.owner_settings()
        self.ctx.__enter__()
        limiter._counts.clear()
        account = User(display_name="Synthetic owner")
        self.session.add(account)
        self.session.flush()
        self.who = as_owner(account.id)
        app = base.build_app(self.session, self.who)
        app.dependency_overrides[router_module.get_writer] = lambda: RollbackWriter(self.session)
        self.client = TestClient(app, raise_server_exceptions=False)
        self.repo = DictionaryReviewRepository(self.session)

    def tearDown(self) -> None:
        self.ctx.__exit__(None, None, None)
        self.session.close()
        self.transaction.rollback()
        self.connection.close()

    # helpers
    def state(self, sense=S1):
        return self.repo.state(sense)

    def decide(self, action="approve", sense=S1, state=None, key=None, **extra):
        state = state or self.state(sense)
        body = {"action": action, "expected_row_version": state.row_version, "expected_content_hash": state.content_hash,
                "idempotency_key": key or new_key(), **extra}
        return self.client.post(f"{BASE}/senses/{sense}/decision", json=body)

    def edit(self, changes, sense=S1, state=None, key=None, **extra):
        state = state or self.state(sense)
        body = {"changes": changes, "expected_row_version": state.row_version,
                "expected_content_hash": state.content_hash, "idempotency_key": key or new_key(), **extra}
        return self.client.post(f"{BASE}/senses/{sense}/edit", json=body)

    def entry_edit(self, changes, entry="ZE-990601", version=None, key=None, **extra):
        if version is None:
            version = self.session.get(DictionaryEntry, entry).row_version
        body = {"changes": changes, "expected_row_version": version, "idempotency_key": key or new_key(), **extra}
        return self.client.post(f"{BASE}/entries/{entry}/edit", json=body)

    def counts(self):
        return tuple(self.session.scalar(select(func.count()).select_from(m)) for m in
                     (DictionaryReviewRecord, DictionaryRevision, OwnerAction, AuditEvent))

    def records(self, stream="reviews"):
        return self.repo.records(stream)


class DecisionTests(WriteBase):
    def test_approve_writes_the_contract_records_and_decides_as_approved(self) -> None:
        response = self.decide("approve")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertFalse(body["replayed"])
        self.assertEqual((body["sense"]["status"], body["sense"]["review_status"]), ("approved", "approved"))
        self.assertEqual(body["sense"]["approval_currency"], "current")
        records = self.records()
        self.assertEqual([r["kind"] for r in records], ["review", "approval"])
        for record in records:
            self.assertEqual(dr.validate(record), [])
        decision = dr.decide(records)[S1]
        self.assertEqual(decision.status, dr.HUMAN_APPROVED)
        self.assertTrue(decision.owner_sole)
        self.assertEqual(self.state().row_version, 2)

    def test_reject_needs_a_reason_and_decides_as_rejected(self) -> None:
        self.assertEqual(self.decide("reject").status_code, 422)
        self.assertEqual(self.counts()[0], 0)
        response = self.decide("reject", reason="not Tedim")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["sense"]["status"], "rejected")
        self.assertEqual(dr.decide(self.records())[S1].status, dr.REJECTED)
        self.assertEqual(self.decide("reject", reason="again").status_code, 409)
        self.assertEqual(self.decide("approve").json()["error"]["code"], "illegal_transition")

    def test_defer_needs_a_reason_and_the_contract_reports_it(self) -> None:
        self.assertEqual(self.decide("defer").status_code, 422)
        self.assertEqual(self.decide("defer", reason="ask the elders").status_code, 200)
        self.assertEqual(dr.deferred_senses(self.records()), {S1})
        self.assertEqual(self.get_status(), ("deferred", "unreviewed"))
        self.assertEqual(self.decide("approve").status_code, 200)  # any decision lifts it
        self.assertEqual(dr.deferred_senses(self.records()), set())

    def get_status(self, sense=S1):
        s = self.state(sense)
        return s.status, s.review_status

    def test_an_approved_sense_cannot_be_approved_again_until_it_changes(self) -> None:
        self.assertEqual(self.decide("approve").status_code, 200)
        again = self.decide("approve")
        self.assertEqual((again.status_code, again.json()["error"]["code"]), (409, "illegal_transition"))
        self.assertEqual(self.edit({"definition_en": "changed"}).status_code, 200)
        self.assertEqual(self.get_status(), ("in_review", "in_review"))
        self.assertEqual(self.decide("approve").status_code, 200)

    def test_a_rejected_sense_returns_to_review_by_editing(self) -> None:
        self.decide("reject", reason="r")
        self.assertEqual(self.edit({"definition_en": "better"}).status_code, 200)
        self.assertEqual(self.get_status(), ("in_review", "in_review"))
        self.assertEqual(self.decide("approve").status_code, 200)

    def test_a_sense_without_zomi_cannot_be_approved(self) -> None:
        self.session.execute(text("DELETE FROM dictionary_equivalents WHERE sense_id = :s"), {"s": S1})
        response = self.decide("approve")
        self.assertEqual(response.status_code, 422)

    def test_published_senses_are_read_only_and_nothing_publishes(self) -> None:
        self.session.execute(text("UPDATE dictionary_senses SET status = 'published' WHERE id = :s"), {"s": S1})
        for action in ("approve", "reject", "defer"):
            response = self.decide(action, reason="r")
            self.assertEqual((response.status_code, response.json()["error"]["code"]), (409, "published_read_only"))
        self.assertEqual(self.edit({"definition_en": "x"}).json()["error"]["code"], "published_read_only")
        for action in ("publish", "release", "approve_and_publish"):
            self.assertEqual(self.decide(action).status_code, 422)
        self.assertNotIn(self.client.get(f"{BASE}/senses/{S2}").json()["status"], ("published",))

    def test_stale_version_and_stale_content_are_conflicts_that_write_nothing(self) -> None:
        old = self.state()
        self.assertEqual(self.edit({"definition_en": "newer"}).status_code, 200)
        before = self.counts()
        response = self.decide("approve", state=old)
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (409, "version_conflict"))
        current = response.json()["error"]["details"][0]
        now = self.state()
        self.assertEqual((current["current_row_version"], current["current_content_hash"]), (now.row_version, now.content_hash))
        # the right version with old content is a content conflict
        mixed = type(old)(old.sense_id, now.row_version, old.content_hash, old.status, old.review_status)
        self.assertEqual(self.decide("approve", state=mixed).json()["error"]["code"], "content_conflict")
        self.assertEqual(self.counts()[0:2], before[0:2])
        self.assertEqual(self.state().row_version, now.row_version)

    def test_unknown_sense_is_a_uniform_404(self) -> None:
        body = {"action": "approve", "expected_row_version": 1, "expected_content_hash": "0" * 64,
                "idempotency_key": new_key()}
        for sense in ("ZS-999999", "not-an-id"):
            response = self.client.post(f"{BASE}/senses/{sense}/decision", json=body)
            self.assertEqual((response.status_code, response.json()["error"]["message"]), (404, "Not found."))

    def test_no_bulk_and_strict_bodies(self) -> None:
        state = self.state()
        good = {"action": "approve", "expected_row_version": state.row_version,
                "expected_content_hash": state.content_hash, "idempotency_key": new_key()}
        for body in ({**good, "extra": 1}, {**good, "sense_ids": [S1, S2]}, {k: v for k, v in good.items() if k != "action"},
                     {**good, "expected_content_hash": "xyz"}, {**good, "idempotency_key": "short"},
                     {**good, "expected_row_version": 0}, {**good, "reason": "x" * 4001}):
            with self.subTest(body=list(body)):
                self.assertEqual(self.client.post(f"{BASE}/senses/{S1}/decision", json=body).status_code, 422)
        self.assertEqual(self.counts()[0], 0)


class IdempotencyTests(WriteBase):
    def test_a_repeat_returns_the_first_outcome_and_writes_nothing_more(self) -> None:
        state, key = self.state(), new_key()
        first = self.decide("approve", state=state, key=key)
        after_first = self.counts()
        again = self.decide("approve", state=state, key=key)
        self.assertEqual((first.status_code, again.status_code), (200, 200))
        self.assertTrue(again.json()["replayed"])
        self.assertEqual(first.json()["outcome"], again.json()["outcome"])
        self.assertEqual(self.counts(), after_first)

    def test_the_same_key_with_a_different_request_is_refused(self) -> None:
        state, key = self.state(), new_key()
        self.assertEqual(self.decide("approve", state=state, key=key).status_code, 200)
        other_action = self.decide("reject", state=state, key=key, reason="r")
        self.assertEqual((other_action.status_code, other_action.json()["error"]["code"]), (422, "idempotency_key_reused"))
        other_sense = self.decide("approve", sense=S2, key=key)
        self.assertEqual(other_sense.json()["error"]["code"], "idempotency_key_reused")
        self.assertEqual(self.edit({"definition_en": "x"}, key=key).json()["error"]["code"], "idempotency_key_reused")

    def test_a_refused_write_does_not_use_up_the_key(self) -> None:
        key = new_key()
        self.assertEqual(self.decide("reject", key=key).status_code, 422)  # no reason
        self.assertEqual(self.decide("reject", key=key, reason="r").status_code, 200)

    def test_keys_belong_to_the_owner_who_used_them(self) -> None:
        key = new_key()
        self.assertEqual(self.decide("approve", key=key).status_code, 200)
        row = self.session.get(OwnerAction, key)
        self.assertEqual(row.user_id, self.who.user_id)
        self.assertNotIn("definition", str(row.outcome))

    def test_the_idempotency_table_is_append_only(self) -> None:
        from sqlalchemy.exc import DBAPIError
        self.decide("approve")
        for statement in ("UPDATE owner_actions SET action = 'defer'", "DELETE FROM owner_actions", "TRUNCATE owner_actions"):
            with self.subTest(statement), self.assertRaises(DBAPIError):
                with self.session.begin_nested():
                    self.session.execute(text(statement))


class EditTests(WriteBase):
    def test_edit_stores_nfc_writes_a_revision_and_stales_the_approval(self) -> None:
        self.assertEqual(self.decide("approve").status_code, 200)
        decomposed = unicodedata.normalize("NFD", "Café new")
        response = self.edit({"definition_en": decomposed}, reason="spelling")
        self.assertEqual(response.status_code, 200, response.text)
        stored = self.session.get(DictionarySense, S1)
        self.session.refresh(stored)
        self.assertEqual(stored.definition_en, "Café new")
        self.assertEqual(response.json()["sense"]["approval_currency"], "stale")
        self.assertEqual(response.json()["outcome"]["changed_fields"], ["definition_en"])
        self.assertEqual(self.counts()[1], 1)

    def test_changing_the_zomi_writes_the_owner_revision_record(self) -> None:
        response = self.edit({"equivalents": [{"language": "ctd", "kind": "equivalent", "text": "ZOMI_NEW"}]})
        self.assertEqual(response.status_code, 200, response.text)
        records = self.records("revisions")
        self.assertEqual([r["kind"] for r in records], ["revision"])
        self.assertEqual(dr.validate(records[0]), [])
        self.assertEqual((records[0]["before"], records[0]["after"]), ("ZOMI_ONE", "ZOMI_NEW"))

    def test_bad_edits_are_refused_without_echoing_values(self) -> None:
        for changes in ({"headword": f"{MARKER}"}, {"raw": {"x": MARKER}}, {"usage_tier": f"{MARKER}"},
                        {"definition_en": MARKER * 1000}, {"equivalents": [{"language": "xx", "text": MARKER}]}):
            with self.subTest(changes=list(changes)):
                response = self.edit(changes)
                self.assertEqual(response.status_code, 422)
                self.assertNotIn(MARKER, response.text)
        self.assertEqual(self.counts()[:2], (0, 0))

    def test_removing_all_zomi_is_refused(self) -> None:
        self.assertEqual(self.edit({"equivalents": []}).status_code, 422)

    def test_raw_is_never_changed(self) -> None:
        self.edit({"definition_en": "changed"})
        self.assertEqual(self.session.get(DictionarySense, S1).raw, {"secret": base.MARKER})


class EntryEditTests(WriteBase):
    def test_rename_updates_keys_stales_senses_and_records_a_revision(self) -> None:
        self.assertEqual(self.decide("approve").status_code, 200)
        response = self.entry_edit({"headword": "Renamed Head"}, reason="typo")
        self.assertEqual(response.status_code, 200, response.text)
        entry = self.session.get(DictionaryEntry, "ZE-990601")
        self.session.refresh(entry)
        self.assertEqual((entry.headword, entry.match_key, entry.row_version), ("Renamed Head", "renamed head", 2))
        self.assertEqual(self.client.get(f"{BASE}/senses/{S1}").json()["approval_currency"], "stale")
        revision = self.session.scalars(select(DictionaryRevision).where(DictionaryRevision.target_type == "entry")).one()
        self.assertEqual((revision.changed_fields, revision.after), (["headword"], {"headword": "Renamed Head"}))

    def test_a_collision_is_refused_naming_the_other_entry_and_changes_nothing(self) -> None:
        for headword in ("head2", "HEAD2", "  Head2 "):
            with self.subTest(headword=headword):
                response = self.entry_edit({"headword": headword})
                self.assertEqual((response.status_code, response.json()["error"]["code"]), (409, "headword_collision"))
                self.assertEqual(response.json()["error"]["details"], [{"colliding_entry_id": "ZE-990602"}])
        entry = self.session.get(DictionaryEntry, "ZE-990601")
        self.assertEqual((entry.headword, entry.row_version), ("head1", 1))
        self.assertEqual(self.counts()[1], 0)
        # a different part of speech is a different entry, so no collision
        self.assertEqual(self.entry_edit({"headword": "head2", "part_of_speech": "v."}).status_code, 200)

    def test_nothing_is_merged_or_deleted(self) -> None:
        self.entry_edit({"headword": "head2"})
        self.assertEqual(self.session.scalar(select(func.count()).select_from(DictionaryEntry)), 2)
        self.assertEqual(self.session.scalar(select(func.count()).select_from(DictionarySense)), 3)
        self.assertEqual(self.client.delete(f"{BASE}/entries/ZE-990601").status_code, 405)

    def test_conflicts_noops_unknown_fields_and_published(self) -> None:
        self.assertEqual(self.entry_edit({"headword": "x"}, version=5).json()["error"]["code"], "version_conflict")
        self.assertEqual(self.entry_edit({"headword": "head1"}).status_code, 422)  # no change
        self.assertEqual(self.entry_edit({"status": "merged"}).status_code, 422)
        self.assertEqual(self.entry_edit({"merged_into": "ZE-990602"}).status_code, 422)
        self.assertEqual(self.entry_edit({"entry_type": "bogus"}).status_code, 422)
        self.session.execute(text("UPDATE dictionary_senses SET status = 'published' WHERE id = :s"), {"s": S1})
        self.assertEqual(self.entry_edit({"headword": "other"}).json()["error"]["code"], "published_read_only")

    def test_idempotent(self) -> None:
        key = new_key()
        first = self.entry_edit({"headword": "once"}, key=key)
        again = self.entry_edit({"headword": "once"}, key=key, version=1)
        self.assertEqual((first.status_code, again.status_code, again.json()["replayed"]), (200, 200, True))
        self.assertEqual(self.counts()[1], 1)


class SecurityTests(WriteBase):
    PATHS = (f"/senses/{S1}/decision", f"/senses/{S1}/edit", "/entries/ZE-990601/edit")

    def body(self, path):
        base_body = {"expected_row_version": 1, "idempotency_key": new_key()}
        if path.endswith("decision"):
            return {**base_body, "action": "approve", "expected_content_hash": "0" * 64}
        if "senses" in path:
            return {**base_body, "changes": {"definition_en": "x"}, "expected_content_hash": "0" * 64}
        return {**base_body, "changes": {"headword": "x"}}

    def test_only_the_owner_can_write(self) -> None:
        cases = {"learner": (base.user(["learner"]), 403), "admin": (base.user(["administrator"]), 403),
                 "wrong subject": (base.user([OWNER_ROLE], subject="other"), 403), "anonymous": (None, 401)}
        for name, (who, expected) in cases.items():
            app = base.build_app(self.session, who)
            client = TestClient(app, raise_server_exceptions=False)
            for path in self.PATHS:
                with self.subTest(name, path=path):
                    response = client.post(BASE + path, json=self.body(path))
                    self.assertEqual(response.status_code, expected)
                    for header, value in PRIVACY_HEADERS.items():
                        self.assertEqual(response.headers[header], value)
        self.assertEqual(self.counts(), (0, 0, 0, 0))

    def test_query_strings_oversize_and_other_methods(self) -> None:
        for path in self.PATHS:
            with self.subTest(path):
                self.assertEqual(self.client.post(BASE + path, params={"q": MARKER}, json=self.body(path)).status_code, 422)
                big = self.client.post(BASE + path, content=b"{" + b" " * 300_000 + b"}",
                                       headers={"content-type": "application/json"})
                self.assertEqual(big.status_code, 413)
                for method in ("get", "put", "patch", "delete"):
                    self.assertIn(getattr(self.client, method)(BASE + path).status_code, (404, 405))

    def test_every_write_response_is_private(self) -> None:
        for response in (self.decide("approve"), self.decide("approve"), self.edit({"definition_en": "n"}),
                         self.entry_edit({"headword": "head2"}), self.entry_edit({"headword": "ok"})):
            for header, value in PRIVACY_HEADERS.items():
                self.assertEqual(response.headers[header], value)

    def test_writes_are_rate_limited_per_owner(self) -> None:
        with base.owner_settings(SIAMSIL_OWNER_REVIEW_RATE_LIMIT_PER_MINUTE="3"):
            limiter._counts.clear()
            codes = [self.decide("approve", key=new_key()).status_code for _ in range(5)]
            self.assertEqual(codes[3:], [429, 429])

    def test_text_never_reaches_logs_audit_or_the_action_record(self) -> None:
        lines: list[str] = []

        class Capture(logging.Handler):
            def emit(self, record):
                if not record.name.startswith(("httpx", "httpcore", "asyncio")):
                    lines.append(record.getMessage())

        handler = Capture(level=logging.DEBUG)
        root = logging.getLogger()
        root.addHandler(handler)
        previous = root.level
        root.setLevel(logging.DEBUG)
        logging.getLogger("siamsil.access").propagate = True
        try:
            self.edit({"definition_en": f"def {MARKER}"}, reason=f"why {MARKER}")
            self.decide("reject", reason=f"reason {MARKER}")
            self.entry_edit({"headword": f"head {MARKER}"}, reason=f"why {MARKER}")
            bad = self.edit({"nope": MARKER})
            with patch.object(DictionaryReviewRepository, "decide_sense", side_effect=RuntimeError(MARKER)):
                crash = self.decide("approve", sense=S2)
        finally:
            logging.getLogger("siamsil.access").propagate = False
            root.setLevel(previous)
            root.removeHandler(handler)
        self.assertEqual(crash.status_code, 500)
        self.assertNotIn(MARKER, "\n".join(lines) + bad.text + crash.text)
        for row in self.session.scalars(select(AuditEvent)):
            self.assertNotIn(MARKER, str(row.event_data))
        for row in self.session.scalars(select(OwnerAction)):
            self.assertNotIn(MARKER, str(row.outcome))


class ConcurrentWriteTests(unittest.TestCase):
    """Two tabs submit a decision for the same version at once: exactly one is recorded."""

    SENSE, ENTRY, SOURCE = "ZS-990677", "ZE-990677", "test_rc3_conc"

    def setUp(self) -> None:
        self.engine = get_database_engine()
        if self.engine is None:
            self.skipTest("application database is not configured")
        with Session(self.engine) as session:
            if session.scalar(select(DictionaryReviewRecord.position).limit(1)) is not None:
                self.skipTest("dictionary_review_records is not empty")
            session.add(DictionarySource(id=self.SOURCE, title="t", file_name="t.x", sha256="a" * 64, rights_key="x",
                                         rights={}, records=1))
            session.add(DictionaryEntry(id=self.ENTRY, headword="rc3-conc", match_key="rc3-conc", part_of_speech="n.",
                                        pos_key="n.", entry_type="word"))
            session.flush()
            session.add(DictionarySense(id=self.SENSE, entry_id=self.ENTRY, source_id=self.SOURCE,
                                        source_record_id="c1", definition_en="DEF", raw={}))
            session.flush()
            from models import DictionaryEquivalent
            session.add(DictionaryEquivalent(sense_id=self.SENSE, language="ctd", kind="equivalent", position=1, text="Z"))
            account = User(display_name="Synthetic owner")
            session.add(account)
            session.flush()
            self.account_id = account.id
            session.commit()
        self.ctx = base.owner_settings()
        self.ctx.__enter__()
        limiter._counts.clear()

    def tearDown(self) -> None:
        self.ctx.__exit__(None, None, None)
        tables = ("dictionary_review_records", "dictionary_revisions", "audit_events", "owner_actions")
        with self.engine.begin() as connection:
            for table in tables:
                connection.execute(text(f"ALTER TABLE {table} DISABLE TRIGGER {table}_append_only"))
            connection.execute(text("DELETE FROM dictionary_review_records WHERE sense_id = :s"), {"s": self.SENSE})
            connection.execute(text("DELETE FROM dictionary_revisions WHERE target_id = :s"), {"s": self.SENSE})
            connection.execute(text("DELETE FROM audit_events WHERE target_id = :s"), {"s": self.SENSE})
            connection.execute(text("DELETE FROM owner_actions WHERE target_id = :s"), {"s": self.SENSE})
            for table in tables:
                connection.execute(text(f"ALTER TABLE {table} ENABLE TRIGGER {table}_append_only"))
            connection.execute(text("DELETE FROM dictionary_equivalents WHERE sense_id = :s"), {"s": self.SENSE})
            connection.execute(text("DELETE FROM dictionary_senses WHERE id = :s"), {"s": self.SENSE})
            connection.execute(text("DELETE FROM dictionary_entries WHERE id = :e"), {"e": self.ENTRY})
            connection.execute(text("DELETE FROM dictionary_sources WHERE id = :s"), {"s": self.SOURCE})
            connection.execute(text("DELETE FROM users WHERE id = :u"), {"u": self.account_id})

    def test_exactly_one_simultaneous_decision_is_recorded(self) -> None:
        with Session(self.engine) as session:
            state = DictionaryReviewRepository(session).state(self.SENSE)
        who = as_owner(self.account_id)
        app = base.build_app(None, who)  # real database sessions and the real Writer
        start = threading.Barrier(2)
        results: list[tuple[int, str]] = []
        lock = threading.Lock()

        def submit(action: str) -> None:
            client = TestClient(app, raise_server_exceptions=False)
            body = {"action": action, "expected_row_version": state.row_version,
                    "expected_content_hash": state.content_hash, "idempotency_key": new_key(), "reason": "r"}
            start.wait()
            response = client.post(f"{BASE}/senses/{self.SENSE}/decision", json=body)
            with lock:
                results.append((response.status_code, response.json().get("error", {}).get("code", "")))

        threads = [threading.Thread(target=submit, args=(action,)) for action in ("approve", "reject")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(code for code, _ in results), [200, 409], results)
        self.assertIn(next(error for code, error in results if code == 409), ("version_conflict", "content_conflict"))
        with Session(self.engine) as session:
            self.assertEqual(DictionaryReviewRepository(session).state(self.SENSE).row_version, state.row_version + 1)
            self.assertEqual(len(DictionaryReviewRepository(session).records("reviews")), 2)

    def test_two_requests_with_one_key_write_once(self) -> None:
        with Session(self.engine) as session:
            state = DictionaryReviewRepository(session).state(self.SENSE)
        app = base.build_app(None, as_owner(self.account_id))
        start = threading.Barrier(2)
        results: list[dict] = []
        lock = threading.Lock()
        key = new_key()

        def submit() -> None:
            client = TestClient(app, raise_server_exceptions=False)
            body = {"action": "approve", "expected_row_version": state.row_version,
                    "expected_content_hash": state.content_hash, "idempotency_key": key}
            start.wait()
            response = client.post(f"{BASE}/senses/{self.SENSE}/decision", json=body)
            with lock:
                results.append({"status": response.status_code, "replayed": response.json().get("replayed")})

        threads = [threading.Thread(target=submit) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual([r["status"] for r in results], [200, 200], results)
        self.assertEqual(sorted(r["replayed"] for r in results), [False, True])
        with Session(self.engine) as session:
            self.assertEqual(len(DictionaryReviewRepository(session).records("reviews")), 2)


if __name__ == "__main__":
    unittest.main()
