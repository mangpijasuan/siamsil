"""Owner-only read endpoints (docs/SZSD_OWNER_REVIEW_CENTER_V1.md section 5.4, RC-2). Nothing here writes.

Every route is behind require_owner, none appears in OpenAPI, every response is no-store, and text typed by the owner
is only ever accepted in a JSON body so it cannot reach an access log or a URL."""

from __future__ import annotations

import re
from typing import Iterator

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session

from database import get_session_factory
from identity.dependencies import require_owner
from identity.schemas import AuthenticatedUser
from owner_review import cursor
from owner_review.queries import FILTER_FIELDS, MAX_LIMIT, OwnerQueries, normalise_query
from dictionary.review_repository import DictionaryReviewRepository
from owner_review import writes
from owner_review.schemas import (
    DecisionRequest, EntryDetail, EntryEditRequest, HistoryItem, SenseDetail, SenseEditRequest, SenseHistory, SensePage,
    SearchRequest, Summary, WriteResult,
)
from settings import get_settings

ID = re.compile(r"^(ZD|ZS|ZE)-[0-9]{6,}$")
MAX_BODY = 262_144
LIST_PARAMS = frozenset({*FILTER_FIELDS, "limit", "cursor"})

router = APIRouter(prefix="/owner/dictionary", tags=["owner"], dependencies=[Depends(require_owner)], include_in_schema=False)


def get_session() -> Iterator[Session]:
    factory = get_session_factory()
    if factory is None:
        raise HTTPException(status_code=503, detail="The database is unavailable.")
    with factory() as session:
        session.connection().exec_driver_sql("SET TRANSACTION READ ONLY")
        yield session


def only_known_params(request: Request) -> None:
    """Unknown query parameters are refused, and never echoed back."""
    if set(request.query_params) - LIST_PARAMS:
        raise HTTPException(status_code=422, detail="The request contains an unsupported parameter.")


def _secret() -> bytes:
    return get_settings().owner_cursor_secret.get_secret_value().encode("utf-8")


def _page(session: Session, user: AuthenticatedUser, filters: dict[str, str], text: str | None, token: str | None, limit: int) -> SensePage:
    filter_print, query_print = cursor.fingerprint(filters), cursor.fingerprint(text)
    after = None
    if token:
        try:
            after = cursor.read(_secret(), token, user_id=str(user.user_id), filters=filter_print, query=query_print)
        except cursor.InvalidCursor:
            raise HTTPException(status_code=422, detail="The cursor is not valid.") from None
    rows, more = OwnerQueries(session).page(filters, text, after, limit)
    next_cursor = (
        cursor.issue(_secret(), last_id=rows[-1]["id"], user_id=str(user.user_id), filters=filter_print, query=query_print)
        if more and rows else None)
    return SensePage(items=rows, next_cursor=next_cursor)


def _filters(request: Request) -> dict[str, str]:
    values = {name: request.query_params[name] for name in FILTER_FIELDS if name in request.query_params}
    if any(not value or len(value) > 64 for value in values.values()):
        raise HTTPException(status_code=422, detail="A filter value is not valid.")
    return values


def _id(value: str) -> str:
    if not ID.match(value):
        raise HTTPException(status_code=404, detail="Not found.")
    return value


@router.get("/summary", response_model=Summary)
def summary(session: Session = Depends(get_session)):
    return OwnerQueries(session).summary()


@router.get("/senses", response_model=SensePage, dependencies=[Depends(only_known_params)])
def list_senses(
    request: Request,
    limit: int = Query(50, ge=1, le=MAX_LIMIT),
    cursor_token: str | None = Query(None, alias="cursor", max_length=600),
    session: Session = Depends(get_session),
    user: AuthenticatedUser = Depends(require_owner),
):
    return _page(session, user, _filters(request), None, cursor_token, limit)


@router.post("/senses/search", response_model=SensePage, dependencies=[Depends(only_known_params)])
def search_senses(
    body: SearchRequest,
    request: Request,
    limit: int = Query(50, ge=1, le=MAX_LIMIT),
    cursor_token: str | None = Query(None, alias="cursor", max_length=600),
    session: Session = Depends(get_session),
    user: AuthenticatedUser = Depends(require_owner),
):
    text = normalise_query(body.q)
    if len(text) < 2:
        raise HTTPException(status_code=422, detail="The search text is too short.")
    return _page(session, user, _filters(request), text, cursor_token, limit)


@router.get("/senses/{sense_id}", response_model=SenseDetail)
def sense_detail(sense_id: str, session: Session = Depends(get_session)):
    found = OwnerQueries(session).sense(_id(sense_id))
    if found is None:
        raise HTTPException(status_code=404, detail="Not found.")
    return found


@router.get("/senses/{sense_id}/history", response_model=SenseHistory)
def sense_history(sense_id: str, session: Session = Depends(get_session)):
    items = OwnerQueries(session).history(_id(sense_id))
    if items is None:
        raise HTTPException(status_code=404, detail="Not found.")
    return SenseHistory(sense_id=sense_id, items=[HistoryItem(**i) for i in items])


@router.get("/entries/{entry_id}", response_model=EntryDetail)
def entry_detail(entry_id: str, session: Session = Depends(get_session)):
    found = OwnerQueries(session).entry(_id(entry_id))
    if found is None:
        raise HTTPException(status_code=404, detail="Not found.")
    return found


# ---------------------------------------------------------------------- writes (RC-3)


def get_writer() -> writes.Writer:
    return writes.Writer()


def write_guard(request: Request) -> None:
    """Write routes take no query parameters and a bounded body."""
    if request.query_params:
        raise HTTPException(status_code=422, detail="The request contains an unsupported parameter.")
    length = request.headers.get("content-length")
    if length is not None and (not length.isdigit() or int(length) > MAX_BODY):
        raise HTTPException(status_code=413, detail="The request is too large.")


def _repo(session: Session) -> DictionaryReviewRepository:
    return DictionaryReviewRepository(session, owner_code=get_settings().owner_roster_code)


def _conflict_state(writer: writes.Writer, sense_id: str | None):
    """The sense's current version and hash, for the owner to resolve a conflict against (no text)."""
    if sense_id is None:
        return None
    try:
        with writer.transaction() as session:
            state = _repo(session).state(sense_id)
        return {"current_row_version": state.row_version, "current_content_hash": state.content_hash,
                "current_status": state.status, "current_review_status": state.review_status}
    except Exception:  # the conflict is reported without it
        return None


def _entry_version(writer: writes.Writer, entry_id: str):
    try:
        with writer.transaction() as session:
            found = OwnerQueries(session).entry(entry_id)
        return {"current_row_version": found["row_version"]} if found else None
    except Exception:
        return None


@router.post("/senses/{sense_id}/decision", response_model=WriteResult, dependencies=[Depends(write_guard)])
def decide_sense(sense_id: str, body: DecisionRequest, request: Request,
                 user: AuthenticatedUser = Depends(require_owner), writer: writes.Writer = Depends(get_writer)):
    _id(sense_id)
    payload = body.model_dump(exclude={"idempotency_key"})
    try:
        with writer.transaction() as session:
            repo = _repo(session)

            def perform():
                repo.decide_sense(
                    sense_id, body.action, expected_row_version=body.expected_row_version,
                    expected_content_hash=body.expected_content_hash, reason=body.reason,
                    actor_user_id=user.user_id, request_id=request.state.request_id)
                return writes.sense_outcome(repo, sense_id, action=body.action)

            outcome, replayed = writes.run_once(
                session, key=body.idempotency_key, user_id=user.user_id, action=body.action, target_id=sense_id,
                payload=payload, perform=perform)
            detail = OwnerQueries(session).sense(sense_id)
        return WriteResult(replayed=replayed, outcome=outcome, sense=detail)
    except writes.WRITE_ERRORS as error:
        return writes.error_response(request, error, _conflict_state(writer, sense_id))


@router.post("/senses/{sense_id}/edit", response_model=WriteResult, dependencies=[Depends(write_guard)])
def edit_sense(sense_id: str, body: SenseEditRequest, request: Request,
               user: AuthenticatedUser = Depends(require_owner), writer: writes.Writer = Depends(get_writer)):
    _id(sense_id)
    payload = body.model_dump(exclude={"idempotency_key"})
    try:
        with writer.transaction() as session:
            repo = _repo(session)

            def perform():
                revision = repo.edit_sense(
                    sense_id, body.changes, expected_row_version=body.expected_row_version,
                    expected_content_hash=body.expected_content_hash, reason=body.reason,
                    actor_user_id=user.user_id, request_id=request.state.request_id)
                return writes.sense_outcome(repo, sense_id, action="edit_sense", revision_no=revision.revision_no,
                                            changed_fields=revision.changed_fields)

            outcome, replayed = writes.run_once(
                session, key=body.idempotency_key, user_id=user.user_id, action="edit_sense", target_id=sense_id,
                payload=payload, perform=perform)
            detail = OwnerQueries(session).sense(sense_id)
        return WriteResult(replayed=replayed, outcome=outcome, sense=detail)
    except writes.WRITE_ERRORS as error:
        return writes.error_response(request, error, _conflict_state(writer, sense_id))


@router.post("/entries/{entry_id}/edit", response_model=WriteResult, dependencies=[Depends(write_guard)])
def edit_entry(entry_id: str, body: EntryEditRequest, request: Request,
               user: AuthenticatedUser = Depends(require_owner), writer: writes.Writer = Depends(get_writer)):
    _id(entry_id)
    payload = body.model_dump(exclude={"idempotency_key"})
    try:
        with writer.transaction() as session:
            repo = _repo(session)

            def perform():
                revision = repo.edit_entry(
                    entry_id, body.changes, expected_row_version=body.expected_row_version, reason=body.reason,
                    actor_user_id=user.user_id, request_id=request.state.request_id)
                return {"entry_id": entry_id, "action": "edit_entry", "revision_no": revision.revision_no,
                        "changed_fields": revision.changed_fields,
                        "row_version": OwnerQueries(session).entry(entry_id)["row_version"]}

            outcome, replayed = writes.run_once(
                session, key=body.idempotency_key, user_id=user.user_id, action="edit_entry", target_id=entry_id,
                payload=payload, perform=perform)
            detail = OwnerQueries(session).entry(entry_id)
        return WriteResult(replayed=replayed, outcome=outcome, entry=detail)
    except writes.WRITE_ERRORS as error:
        return writes.error_response(request, error, _entry_version(writer, entry_id))
