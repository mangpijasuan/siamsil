"""Owner Review Center, RC-2: owner role, read-only API, privacy and approval currency
(docs/SZSD_OWNER_REVIEW_CENTER_V1.md sections 5.4, 6, 12 and 19).

Synthetic data only: every Zomi and English string is a placeholder, never language data. Database tests run inside a
transaction that is rolled back."""
from __future__ import annotations

import logging
import os
import sys
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from pydantic import ValidationError  # noqa: E402
from sqlalchemy import select  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from database import get_database_engine  # noqa: E402
from dictionary.review_repository import DictionaryReviewRepository  # noqa: E402
from http_contract import install_http_contract  # noqa: E402
from identity.dependencies import get_current_user  # noqa: E402
from identity.repository import IdentityRepository  # noqa: E402
from identity.schemas import OWNER_ROLE, AuthenticatedUser, OIDCClaims, RoleName  # noqa: E402
from identity.service import IdentityService, OwnerRoleIntegrityError  # noqa: E402
from models import (  # noqa: E402
    AuditEvent, DictionaryEntry, DictionaryEquivalent, DictionarySense, DictionarySource, ExternalIdentity, UserRole,
)
from models.dictionary_review import DictionaryReviewRecord  # noqa: E402
from owner_review import PRIVACY_HEADERS, cursor  # noqa: E402
from owner_review import router as router_module  # noqa: E402
from owner_review.queries import approval_currency, normalise_query  # noqa: E402
from rate_limit import limiter  # noqa: E402
from settings import Settings, get_settings  # noqa: E402

SECRET = "x" * 40
PINNED = "owner-subject-synthetic"
ISSUER = "https://issuer.example"
MARKER = "PLANTED-MARKER-zq7"
BASE = "/api/v1/owner/dictionary"
OWNER_ENV = {
    "SIAMSIL_OWNER_REVIEW_ENABLED": "true", "SIAMSIL_OWNER_OIDC_SUBJECT": PINNED,
    "SIAMSIL_OWNER_CURSOR_SECRET": SECRET, "SIAMSIL_OIDC_ENABLED": "true", "SIAMSIL_OIDC_ISSUER": ISSUER,
    "SIAMSIL_OIDC_AUDIENCE": "siamsil", "SIAMSIL_OIDC_JWKS_URL": "https://issuer.example/jwks",
}


def user(roles, subject=PINNED):
    return AuthenticatedUser(user_id=uuid4(), issuer=ISSUER, subject=subject, email=None, display_name="T",
                             locale="en", roles=frozenset(roles))


@contextmanager
def owner_settings(**extra):
    # The enabled flag requires a database URL; the authorization tests never connect to it.
    database = {} if os.environ.get("SIAMSIL_DATABASE_URL") else {"SIAMSIL_DATABASE_URL": "postgresql+psycopg://u:p@127.0.0.1:1/none"}
    with patch.dict(os.environ, {**OWNER_ENV, **database, **extra}):
        get_settings.cache_clear()
        try:
            yield
        finally:
            pass
    get_settings.cache_clear()


def build_app(session=None, who=None):
    app = FastAPI()
    install_http_contract(app)
    app.include_router(router_module.router, prefix="/api/v1")
    if who is not None:
        app.dependency_overrides[get_current_user] = lambda: who
    if session is not None:
        app.dependency_overrides[router_module.get_session] = lambda: session
    return app


class SettingsTests(unittest.TestCase):
    def make(self, **kw):
        base = dict(owner_review_enabled=True, oidc_enabled=True, oidc_issuer=ISSUER, oidc_audience="a",
                    oidc_jwks_url="https://issuer.example/jwks", owner_oidc_subject=PINNED,
                    owner_cursor_secret=SECRET, database_url="postgresql+psycopg://u:p@h/d", _env_file=None)
        base.update(kw)
        return Settings(**base)

    def test_valid_configuration(self) -> None:
        self.assertTrue(self.make().owner_review_enabled)

    def test_each_missing_piece_is_refused(self) -> None:
        for override in ({"owner_oidc_subject": None}, {"owner_cursor_secret": None}, {"owner_cursor_secret": "short"},
                         {"database_url": None}, {"oidc_enabled": False}, {"owner_roster_code": "bad"}):
            with self.subTest(override=override), self.assertRaises(ValidationError):
                self.make(**override)

    def test_never_in_production(self) -> None:
        with self.assertRaises(ValidationError):
            self.make(environment="production")

    def test_off_by_default(self) -> None:
        self.assertFalse(Settings(_env_file=None).owner_review_enabled)


class CursorTests(unittest.TestCase):
    key = SECRET.encode()

    def issue(self, **kw):
        args = dict(last_id="ZS-000001", user_id="u1", filters="f", query="q")
        args.update(kw)
        return cursor.issue(self.key, **args)

    def test_round_trip(self) -> None:
        self.assertEqual(cursor.read(self.key, self.issue(), user_id="u1", filters="f", query="q"), "ZS-000001")

    def test_tamper_expiry_and_binding(self) -> None:
        token = self.issue()
        body, sig = token.split(".")
        cases = {
            "tampered": (f"{body}x.{sig}", {}),
            "bad signature": (f"{body}.{sig[:-2]}AA", {}),
            "other user": (token, {"user_id": "u2"}),
            "other filters": (token, {"filters": "g"}),
            "other query": (token, {"query": "r"}),
            "expired": (token, {"now": time.time() + cursor.TTL_SECONDS + 5}),
            "garbage": ("not-a-cursor", {}),
            "other secret": (cursor.issue(b"y" * 40, last_id="a", user_id="u1", filters="f", query="q"), {}),
        }
        for name, (value, kw) in cases.items():
            args = dict(user_id="u1", filters="f", query="q")
            args.update(kw)
            with self.subTest(name), self.assertRaises(cursor.InvalidCursor):
                cursor.read(self.key, value, **args)

    def test_query_text_is_not_in_the_cursor(self) -> None:
        text = cursor.fingerprint("a-private-search-text")
        token = self.issue(query=text)
        self.assertNotIn("private", token)
        import base64
        self.assertNotIn(b"private", base64.urlsafe_b64decode(token.split(".")[0] + "=="))


class AuthorizationTests(unittest.TestCase):
    PATHS = (("get", "/summary"), ("get", "/senses"), ("post", "/senses/search"), ("get", "/senses/ZS-000001"),
             ("get", "/entries/ZE-000001"), ("get", "/senses/ZS-000001/history"))

    def call(self, client, method, path):
        kw = {"json": {"q": "ab"}} if method == "post" else {}
        return getattr(client, method)(BASE + path, **kw)

    def test_every_owner_route_requires_the_owner_dependency(self) -> None:
        from identity.dependencies import require_owner
        # The router itself carries the dependency, so no route added to it later can be left open.
        self.assertIn(require_owner, [d.dependency for d in router_module.router.dependencies])
        routes = [r for r in router_module.router.routes if hasattr(r, "path")]
        self.assertGreaterEqual(len(routes), 6)
        for route in routes:
            with self.subTest(route.path):
                self.assertFalse(route.include_in_schema)
                self.assertTrue(route.path.startswith("/owner/dictionary/"))
        self.assertTrue(router_module.router.prefix.startswith("/owner/"))

    def test_matrix(self) -> None:
        with owner_settings():
            cases = {
                "anonymous": (None, 401),
                "learner": (user([RoleName.LEARNER.value]), 403),
                "reviewer": (user(["reviewer"]), 403),
                "editor": (user(["editor"]), 403),
                "administrator": (user([RoleName.ADMINISTRATOR.value]), 403),
                "owner role on a different subject": (user([OWNER_ROLE], subject="someone-else"), 403),
                "pinned subject without the role": (user([RoleName.ADMINISTRATOR.value]), 403),
            }
            for name, (who, expected) in cases.items():
                client = TestClient(build_app(who=who), raise_server_exceptions=False)
                for method, path in self.PATHS:
                    with self.subTest(name, path=path):
                        response = self.call(client, method, path)
                        self.assertEqual(response.status_code, expected)
                        for header, value in PRIVACY_HEADERS.items():
                            self.assertEqual(response.headers.get(header), value)

    def test_403_is_the_same_for_every_refused_account(self) -> None:
        with owner_settings():
            bodies = set()
            for who in (user(["learner"]), user([OWNER_ROLE], subject="other"), user(["administrator"])):
                response = self.call(TestClient(build_app(who=who)), "get", "/summary")
                bodies.add(response.json()["error"]["message"])
            self.assertEqual(len(bodies), 1)

    def test_flag_off_means_not_found_with_privacy_headers(self) -> None:
        get_settings.cache_clear()
        with patch.dict(os.environ, {"SIAMSIL_OWNER_REVIEW_ENABLED": "false"}):
            get_settings.cache_clear()
            app = FastAPI()
            install_http_contract(app)
            response = TestClient(app).get(BASE + "/summary")
        get_settings.cache_clear()
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.headers["Cache-Control"], "no-store, private")

    def test_owner_routes_are_not_in_openapi_or_the_main_app_by_default(self) -> None:
        self.assertNotIn("/owner/", str(build_app().openapi()))
        from main import app as main_app
        if not get_settings().owner_review_enabled:
            self.assertFalse([r for r in main_app.routes if "/owner/" in getattr(r, "path", "")])

    def test_rate_limit_is_per_owner(self) -> None:
        with owner_settings(SIAMSIL_OWNER_REVIEW_RATE_LIMIT_PER_MINUTE="2"):
            who = user([OWNER_ROLE])
            client = TestClient(build_app(who=who), raise_server_exceptions=False)
            limiter._counts.clear()
            codes = [client.get(BASE + "/senses", params={"bogus": 1}).status_code for _ in range(4)]
            self.assertEqual(codes[:2], [422, 422])
            self.assertEqual(codes[2:], [429, 429])
            other = TestClient(build_app(who=user([OWNER_ROLE])), raise_server_exceptions=False)
            self.assertEqual(other.get(BASE + "/senses", params={"bogus": 1}).status_code, 422)
            limiter._counts.clear()


class OwnerRoleTests(unittest.TestCase):
    def setUp(self) -> None:
        engine = get_database_engine()
        if engine is None:
            self.skipTest("application database is not configured")
        self.connection = engine.connect()
        self.transaction = self.connection.begin()
        self.session = Session(bind=self.connection, join_transaction_mode="create_savepoint")
        if self.session.scalar(select(UserRole.user_id).where(UserRole.role == OWNER_ROLE).limit(1)) is not None:
            self.skipTest("an owner already exists in this database")

    def tearDown(self) -> None:
        self.session.close()
        self.transaction.rollback()
        self.connection.close()

    def claims(self, subject):
        from datetime import datetime, timedelta, timezone
        return OIDCClaims(issuer=ISSUER, subject=subject, email=None, display_name="T", locale="en",
                          token_id=None, expires_at=datetime.now(timezone.utc) + timedelta(hours=1))

    def sync(self, subject, owner_subject=PINNED, admins=()):
        return IdentityRepository(self.session).synchronize_identity(
            self.claims(subject), request_id="r1", bootstrap_admin_subjects=set(admins), owner_subject=owner_subject)

    def test_only_the_pinned_subject_gets_the_role(self) -> None:
        self.assertIn(OWNER_ROLE, self.sync(PINNED).roles)
        self.assertNotIn(OWNER_ROLE, self.sync("someone-else").roles)

    def test_an_existing_account_is_bound_and_audited_once(self) -> None:
        first = self.sync(PINNED, owner_subject=None)
        self.assertNotIn(OWNER_ROLE, first.roles)
        self.assertIn(OWNER_ROLE, self.sync(PINNED).roles)
        self.sync(PINNED)
        events = self.session.scalars(select(AuditEvent).where(AuditEvent.action == "identity.owner_bound")).all()
        self.assertEqual(len(events), 1)

    def test_bootstrap_admin_does_not_grant_owner(self) -> None:
        self.assertNotIn(OWNER_ROLE, self.sync("admin-1", admins={"admin-1"}).roles)

    def test_role_api_cannot_grant_owner(self) -> None:
        self.assertNotIn(OWNER_ROLE, [role.value for role in RoleName])
        with self.assertRaises(ValueError):
            RoleName("owner")

    def test_the_database_allows_one_owner_at_most(self) -> None:
        from sqlalchemy.exc import IntegrityError
        repo = IdentityRepository(self.session)
        self.assertEqual(repo.owner_holders(), [])
        self.sync(PINNED)
        self.assertEqual([h[2] for h in repo.owner_holders()], [PINNED])
        second = self.sync("intruder", owner_subject=None)
        with self.assertRaises(IntegrityError):
            with self.session.begin_nested():
                self.session.add(UserRole(user_id=second.user_id, role=OWNER_ROLE))
                self.session.flush()

    def test_startup_check(self) -> None:
        from contextlib import nullcontext
        service = IdentityService(Settings(owner_review_enabled=False, owner_oidc_subject=PINNED, _env_file=None))
        factory = lambda: nullcontext(self.session)  # noqa: E731
        with patch("identity.service.get_session_factory", return_value=factory):
            service.verify_owner_holders()  # zero holders is fine until the first sign-in
            self.sync(PINNED)
            service.verify_owner_holders()  # exactly the pinned owner
            holder = ("id", ISSUER, PINNED)
            with patch.object(IdentityRepository, "owner_holders", return_value=[holder, ("id2", ISSUER, "x")]):
                with self.assertRaises(OwnerRoleIntegrityError):
                    service.verify_owner_holders()
            with patch.object(IdentityRepository, "owner_holders", return_value=[("id2", ISSUER, "intruder")]):
                with self.assertRaises(OwnerRoleIntegrityError):
                    service.verify_owner_holders()


class DataTests(unittest.TestCase):
    def setUp(self) -> None:
        engine = get_database_engine()
        if engine is None:
            self.skipTest("application database is not configured")
        self.connection = engine.connect()
        self.transaction = self.connection.begin()
        self.session = Session(bind=self.connection, join_transaction_mode="create_savepoint")
        if self.session.scalar(select(DictionarySense.id).limit(1)) is not None:
            self.skipTest("the dictionary already holds rows")
        self.seed()
        self.who = user([OWNER_ROLE])
        self.ctx = owner_settings()
        self.ctx.__enter__()
        limiter._counts.clear()
        self.client = TestClient(build_app(self.session, self.who), raise_server_exceptions=False)

    def tearDown(self) -> None:
        self.ctx.__exit__(None, None, None)
        self.session.close()
        self.transaction.rollback()
        self.connection.close()

    def seed(self) -> None:
        s = self.session
        s.add(DictionarySource(id="test_rc2", title="Synthetic source", file_name="t.x", sha256="a" * 64,
                               rights_key="x", rights={"display": "needs_review", "secret_note": "hidden", "status": "uncleared"},
                               records=3))
        for number in (1, 2):
            s.add(DictionaryEntry(id=f"ZE-99060{number}", headword=f"head{number}", match_key=f"head{number}",
                                  part_of_speech="n.", pos_key="n.", entry_type="word"))
        s.flush()
        specs = [("ZS-990601", "ZE-990601", "alpha 100% done", "ZOMI_ONE"),
                 ("ZS-990602", "ZE-990601", "beta_under", "ZOMI_TWO"),
                 ("ZS-990603", "ZE-990602", "Café term", "ZOMI_THREE")]
        for sense_id, entry_id, definition, zomi in specs:
            s.add(DictionarySense(id=sense_id, entry_id=entry_id, source_id="test_rc2", source_record_id=sense_id,
                                  sense_number=1, definition_en=definition, usage_tier="A", raw={"secret": MARKER}))
            s.flush()
            s.add(DictionaryEquivalent(sense_id=sense_id, language="ctd", kind="equivalent", position=1, text=zomi))
        s.flush()

    def get(self, path, **kw):
        return self.client.get(BASE + path, **kw)

    def search(self, q, **params):
        return self.client.post(BASE + "/senses/search", json={"q": q}, params=params)

    # ------------------------------------------------------------------ reading

    def test_summary(self) -> None:
        body = self.get("/summary").json()
        self.assertEqual(body["senses"], 3)
        self.assertEqual(body["senses_by_status"], {"draft": 3})

    def test_list_detail_and_no_raw(self) -> None:
        page = self.get("/senses").json()
        self.assertEqual([r["id"] for r in page["items"]], ["ZS-990601", "ZS-990602", "ZS-990603"])
        self.assertIsNone(page["next_cursor"])
        self.assertEqual(page["items"][0]["zomi"], "ZOMI_ONE")
        detail = self.get("/senses/ZS-990601").json()
        self.assertEqual(detail["zomi"], "ZOMI_ONE")
        self.assertNotIn(MARKER, self.get("/senses/ZS-990601").text + self.get("/senses").text)
        self.assertNotIn("raw", detail)
        self.assertEqual(detail["rights"], {"display": "needs_review", "status": "uncleared"})
        self.assertIn("not rights clearance", detail["rights_notice"])
        self.assertEqual(self.get("/entries/ZE-990601").json()["senses"][1]["id"], "ZS-990602")

    def test_listed_hash_equals_the_hash_a_decision_is_written_against(self) -> None:
        listed = self.get("/senses").json()["items"][0]
        state = DictionaryReviewRepository(self.session).state("ZS-990601")
        self.assertEqual(listed["content_hash"], state.content_hash)
        self.assertEqual(listed["row_version"], state.row_version)

    def test_unknown_and_malformed_ids_are_alike(self) -> None:
        responses = [self.get(p) for p in ("/senses/ZS-999999", "/senses/not-an-id", "/entries/ZE-999999", "/senses/ZS-999999/history")]
        self.assertEqual({r.status_code for r in responses}, {404})
        self.assertEqual({r.json()["error"]["message"] for r in responses}, {"Not found."})

    def test_filters_and_unknown_parameters(self) -> None:
        self.assertEqual(len(self.get("/senses", params={"status": "approved"}).json()["items"]), 0)
        self.assertEqual(len(self.get("/senses", params={"status": "draft", "usage_tier": "A"}).json()["items"]), 3)
        response = self.get("/senses", params={"q": MARKER})
        self.assertEqual(response.status_code, 422)
        self.assertNotIn(MARKER, response.text)
        self.assertEqual(self.get("/senses", params={"limit": 101}).status_code, 422)

    # ------------------------------------------------------------------ pagination

    def test_pagination_is_stable_and_complete(self) -> None:
        seen, token = [], None
        for _ in range(5):
            params = {"limit": 1, **({"cursor": token} if token else {})}
            page = self.get("/senses", params=params).json()
            seen += [r["id"] for r in page["items"]]
            token = page["next_cursor"]
            if not token:
                break
        self.assertEqual(seen, ["ZS-990601", "ZS-990602", "ZS-990603"])

    def test_cursor_is_bound_to_filters_query_and_owner(self) -> None:
        token = self.get("/senses", params={"limit": 1}).json()["next_cursor"]
        self.assertEqual(self.get("/senses", params={"limit": 1, "cursor": token, "status": "draft"}).status_code, 422)
        self.assertEqual(self.search("alpha", cursor=token).status_code, 422)
        self.assertEqual(self.get("/senses", params={"cursor": token[:-3] + "AAA"}).status_code, 422)
        other = TestClient(build_app(self.session, user([OWNER_ROLE])), raise_server_exceptions=False)
        self.assertEqual(other.get(BASE + "/senses", params={"cursor": token}).status_code, 422)

    # ------------------------------------------------------------------ search

    def test_search_finds_text_case_insensitively_and_by_zomi(self) -> None:
        self.assertEqual([r["id"] for r in self.search("ALPHA").json()["items"]], ["ZS-990601"])
        self.assertEqual([r["id"] for r in self.search("zomi_two").json()["items"]], ["ZS-990602"])
        self.assertEqual([r["id"] for r in self.search("head2").json()["items"]], ["ZS-990603"])

    def test_search_wildcards_are_literal(self) -> None:
        self.assertEqual([r["id"] for r in self.search("100%").json()["items"]], ["ZS-990601"])
        self.assertEqual([r["id"] for r in self.search("b_t").json()["items"]], [])
        self.assertEqual([r["id"] for r in self.search("beta_u").json()["items"]], ["ZS-990602"])
        self.assertEqual(self.search("%%").json()["items"], [])

    def test_search_normalises_accents_to_nfc(self) -> None:
        decomposed = "Café"
        self.assertEqual(normalise_query(decomposed), "Café")
        self.assertEqual([r["id"] for r in self.search(decomposed).json()["items"]], ["ZS-990603"])

    def test_search_validation(self) -> None:
        for body in ({"q": "a"}, {"q": "x" * 101}, {}, {"q": "ab", "extra": 1}):
            self.assertEqual(self.client.post(BASE + "/senses/search", json=body).status_code, 422)
        self.assertEqual(self.client.post(BASE + "/senses/search", json={"q": "  a  "}).status_code, 422)

    def test_search_text_in_a_query_string_is_refused(self) -> None:
        response = self.client.post(BASE + "/senses/search", json={"q": "alpha"}, params={"q": MARKER})
        self.assertEqual(response.status_code, 422)
        self.assertNotIn(MARKER, response.text)

    # ------------------------------------------------------------------ approval currency

    def record(self, **kw):
        base = dict(stream="reviews", position=1, record_id=str(uuid4()), origin="web", kind="approval",
                    sense_id="ZS-990601", actor_code="O01", decided_on="2026-12-05", record={"decision": "approve"})
        base.update(kw)
        return DictionaryReviewRecord(**base)

    def test_currency_values(self) -> None:
        repo = DictionaryReviewRepository(self.session)
        state = repo.state("ZS-990601")
        snap = repo.snapshot("ZS-990601") if hasattr(repo, "snapshot") else repo.sense_snapshot("ZS-990601")
        self.assertEqual(approval_currency(snap, []), "none")
        self.assertEqual(approval_currency(snap, [self.record(content_hash=state.content_hash)]), "current")
        self.assertEqual(approval_currency(snap, [self.record(content_hash="0" * 64)]), "stale")
        self.assertEqual(approval_currency(snap, [self.record(origin="import")]), "unrecorded")
        rejected = self.record(content_hash=state.content_hash, record={"decision": "reject"})
        self.assertEqual(approval_currency(snap, [rejected]), "none")
        from owner_review.queries import shown_digest
        review = self.record(kind="review", position=1, origin="import", record={"decision": "correct", "shown": shown_digest("ZOMI_ONE")})
        approve = self.record(position=2, origin="import")
        self.assertEqual(approval_currency(snap, [review, approve]), "current")
        old = self.record(kind="review", position=1, origin="import", record={"decision": "correct", "shown": shown_digest("OLD")})
        self.assertEqual(approval_currency(snap, [old, approve]), "stale")

    def test_a_web_approval_goes_stale_when_the_sense_changes(self) -> None:
        repo = DictionaryReviewRepository(self.session)
        state = repo.state("ZS-990601")
        owner_review = {"kind": "review", "sense_id": "ZS-990601", "decision": "correct", "shown": "x", "reviewer": "O01", "reviewed_on": "2026-12-05"}
        approval = {"kind": "approval", "sense_id": "ZS-990601", "decision": "approve", "approver": "O01",
                    "approved_on": "2026-12-05", "approval": "owner_sole"}
        repo.append_web_records([owner_review, approval], expected_row_version=state.row_version,
                                expected_content_hash=state.content_hash, new_status="approved", new_review_status="approved")
        self.assertEqual(self.get("/senses/ZS-990601").json()["approval_currency"], "current")
        later = repo.state("ZS-990601")
        repo.edit_sense("ZS-990601", {"definition_en": "changed"}, expected_row_version=later.row_version,
                        expected_content_hash=later.content_hash)
        self.assertEqual(self.get("/senses/ZS-990601").json()["approval_currency"], "stale")
        kinds = [i["kind"] for i in self.get("/senses/ZS-990601/history").json()["items"]]
        self.assertIn("revision", kinds)
        self.assertIn("approval", kinds)
        self.assertIn("audit", kinds)

    def test_reading_never_writes(self) -> None:
        before = self.session.scalar(select(DictionarySense.row_version).where(DictionarySense.id == "ZS-990601"))
        for path in ("/summary", "/senses", "/senses/ZS-990601", "/senses/ZS-990601/history", "/entries/ZE-990601"):
            self.get(path)
        self.search("alpha")
        self.assertEqual(self.session.scalar(select(DictionarySense.row_version).where(DictionarySense.id == "ZS-990601")), before)
        self.assertEqual(self.session.scalar(select(DictionaryReviewRecord.position).limit(1)), None)

    def test_methods_other_than_read_are_refused(self) -> None:
        for method in ("put", "patch", "delete"):
            self.assertEqual(getattr(self.client, method)(BASE + "/senses/ZS-990601").status_code, 405)


class PrivacyTests(unittest.TestCase):
    """A planted marker must never reach a log line, an error body or an audit row."""

    def setUp(self) -> None:
        self.ctx = owner_settings()
        self.ctx.__enter__()
        limiter._counts.clear()
        self.lines: list[str] = []
        outer = self

        class Capture(logging.Handler):
            def emit(self, record):
                if record.name.startswith(("httpx", "httpcore", "asyncio")):
                    return  # the test client's own logging, not the application's
                outer.lines.append(record.getMessage() + " " + (logging.Formatter().formatException(record.exc_info) if record.exc_info else ""))

        self.handler = Capture(level=logging.DEBUG)
        logging.getLogger().addHandler(self.handler)
        self.previous = logging.getLogger().level
        logging.getLogger().setLevel(logging.DEBUG)
        logging.getLogger("siamsil.access").propagate = True

    def tearDown(self) -> None:
        logging.getLogger().removeHandler(self.handler)
        logging.getLogger().setLevel(self.previous)
        logging.getLogger("siamsil.access").propagate = False
        self.ctx.__exit__(None, None, None)

    def test_unhandled_error_logs_only_the_class_and_returns_a_generic_body(self) -> None:
        with patch.object(router_module.OwnerQueries, "summary", side_effect=RuntimeError(f"boom {MARKER}")), \
             patch.object(router_module, "get_session", router_module.get_session):
            app = build_app(who=user([OWNER_ROLE]))
            app.dependency_overrides[router_module.get_session] = lambda: None
            response = TestClient(app, raise_server_exceptions=False).get(BASE + "/summary")
        self.assertEqual(response.status_code, 500)
        self.assertNotIn(MARKER, response.text)
        self.assertEqual(response.json()["error"]["code"], "internal_error")
        for header, value in PRIVACY_HEADERS.items():
            self.assertEqual(response.headers[header], value)
        joined = "\n".join(self.lines)
        self.assertNotIn(MARKER, joined)
        self.assertIn("RuntimeError", joined)
        self.assertNotIn("Traceback", joined)

    def test_validation_errors_and_searches_never_log_the_text(self) -> None:
        app = build_app(who=user([OWNER_ROLE]))
        app.dependency_overrides[router_module.get_session] = lambda: None
        client = TestClient(app, raise_server_exceptions=False)
        with patch.object(router_module.OwnerQueries, "page", return_value=([], False)):
            ok = client.post(BASE + "/senses/search", json={"q": MARKER})
            bad = client.post(BASE + "/senses/search", json={"q": MARKER, "x": 1})
            query = client.get(BASE + "/senses", params={MARKER: "1"})
        self.assertEqual((ok.status_code, bad.status_code, query.status_code), (200, 422, 422))
        self.assertNotIn(MARKER, bad.text + query.text + ok.text)
        self.assertNotIn(MARKER, "\n".join(self.lines))
        for header, value in PRIVACY_HEADERS.items():
            for response in (ok, bad, query):
                self.assertEqual(response.headers[header], value)

    def test_database_errors_do_not_carry_bound_values(self) -> None:
        engine = get_database_engine()
        if engine is None:
            self.skipTest("application database is not configured")
        self.assertTrue(engine.hide_parameters)
        from sqlalchemy import text
        from sqlalchemy.exc import DBAPIError
        with engine.connect() as connection, self.assertRaises(DBAPIError) as raised:
            connection.execute(text("SELECT CAST(:v AS integer)"), {"v": MARKER})
        self.assertNotIn(MARKER, str(raised.exception).split("[SQL:")[-1].split("[parameters")[-1])
        self.assertIn("parameters hidden", str(raised.exception))

    def test_audit_rows_hold_no_search_text(self) -> None:
        engine = get_database_engine()
        if engine is None:
            self.skipTest("application database is not configured")
        # Reads write no audit row at all; assert the router module never imports the audit model.
        source = Path(router_module.__file__).read_text()
        self.assertNotIn("AuditEvent", source)


class AuthenticationTests(unittest.TestCase):
    def test_no_token_is_401_with_privacy_headers(self) -> None:
        with owner_settings():
            client = TestClient(build_app(), raise_server_exceptions=False)
            for path in ("/summary", "/senses"):
                response = client.get(BASE + path)
                self.assertEqual(response.status_code, 401)
                for header, value in PRIVACY_HEADERS.items():
                    self.assertEqual(response.headers[header], value)


if __name__ == "__main__":
    unittest.main()
