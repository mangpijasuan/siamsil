"""Owner writes (RC-3): idempotency, transactions and the mapping from repository errors to API errors.

A write is one database transaction: the action key is checked, the repository does the change under its lock, and the
outcome is recorded with the same commit, so a retried request returns the first outcome and writes nothing more. Error
responses carry identifiers, versions and hashes only, never dictionary text or the owner's input."""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from typing import Any, Callable, Iterator

from fastapi import Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from database import get_session_factory
from dictionary.review_repository import (
    DictionaryReviewRepository, HeadwordCollision, IllegalTransition, InvalidChange, NotOwner, PublishedReadOnly,
    ReviewBusy, ReviewConflict, StaleDecision, UnknownTarget,
)
from http_contract import error_payload
from models import OwnerAction


class KeyReused(Exception):
    """The action key was used before for a different request."""


class Writer:
    """Hands out one transaction per write. Tests replace it with one that stays inside a rolled-back transaction."""

    @contextmanager
    def transaction(self) -> Iterator[Session]:
        factory = get_session_factory()
        if factory is None:
            raise UnknownTarget("the database is unavailable")
        with factory.begin() as session:
            yield session


def payload_hash(payload: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def run_once(
    session: Session, *, key: str, user_id: Any, action: str, target_id: str, payload: dict[str, Any],
    perform: Callable[[], dict[str, Any]],
) -> tuple[dict[str, Any], bool]:
    """Perform an owner write at most once per action key. Returns (outcome, replayed)."""
    digest = payload_hash(payload)
    # Same key, same moment: the second request waits here, then sees the first one's record.
    session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})
    seen = session.get(OwnerAction, key)
    if seen is not None:
        if (seen.user_id, seen.action, seen.target_id, seen.payload_hash) != (user_id, action, target_id, digest):
            raise KeyReused("this action key was used for a different request")
        return seen.outcome, True
    outcome = perform()
    session.add(OwnerAction(key=key, user_id=user_id, action=action, target_id=target_id, payload_hash=digest,
                            outcome=outcome))
    session.flush()
    return outcome, False


def sense_outcome(repo: DictionaryReviewRepository, sense_id: str, **extra: Any) -> dict[str, Any]:
    state = repo.state(sense_id)
    return {"sense_id": sense_id, "row_version": state.row_version, "content_hash": state.content_hash,
            "status": state.status, "review_status": state.review_status, **extra}


def error_response(request: Request, error: Exception, current: dict[str, Any] | None = None) -> JSONResponse:
    """The API error for a refused write. `current` is the state to resolve a conflict against (ids and hashes only)."""
    table: dict[type, tuple[int, str, str]] = {
        NotOwner: (403, "forbidden", "You do not have permission to perform this action."),
        UnknownTarget: (404, "not_found", "Not found."),
        ReviewConflict: (409, "version_conflict", "It changed since you opened it. Review the current version."),
        StaleDecision: (409, "content_conflict", "Its content changed since you opened it. Review the current content."),
        IllegalTransition: (409, "illegal_transition", str(error)),
        PublishedReadOnly: (409, "published_read_only", "It is published, so it is read-only here."),
        HeadwordCollision: (409, "headword_collision", "Another entry already has this headword and part of speech."),
        InvalidChange: (422, "invalid_change", str(error)),
        KeyReused: (422, "idempotency_key_reused", "This action key was already used for a different request."),
        ReviewBusy: (503, "busy", "Another change is in progress. Try again."),
    }
    status, code, message = table[type(error)]
    details = [current] if current else []
    if isinstance(error, HeadwordCollision):
        details = [{"colliding_entry_id": error.entry_id}]
    response = JSONResponse(status_code=status, content=error_payload(
        request, code=code, message=message, details=details or None))
    if isinstance(error, ReviewBusy):
        response.headers["Retry-After"] = "2"
    return response


WRITE_ERRORS = (NotOwner, UnknownTarget, ReviewConflict, StaleDecision, IllegalTransition, PublishedReadOnly,
                HeadwordCollision, InvalidChange, KeyReused, ReviewBusy)
