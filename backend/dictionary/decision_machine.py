"""The owner's decision state machine for a sense (docs/SZSD_OWNER_REVIEW_CENTER_V1.md section 9.1).

Pure: it only says which states a decision leads to, and refuses the rest. It never publishes; `published` is neither a
source nor a target. Leaving `rejected` or `deferred` for review again is done by editing (which puts the sense back in
review) or, for a deferral, by deciding it; the review contract has no separate "reopen" record."""

from __future__ import annotations

from dataclasses import dataclass

ACTIONS = ("approve", "reject", "defer")
NEEDS_REASON = ("reject", "defer")


class IllegalTransition(Exception):
    """The decision is not allowed from the sense's current state."""


@dataclass(frozen=True)
class Outcome:
    status: str
    review_status: str | None  # None: leave the review status as it is


def transition(action: str, status: str, review_status: str, *, approval_is_current: bool) -> Outcome:
    if action not in ACTIONS:
        raise IllegalTransition("unknown decision")
    if status == "published":
        raise IllegalTransition("a published sense is read-only")
    if action == "approve":
        if status == "rejected":
            raise IllegalTransition("a rejected sense must be edited back into review before it can be approved")
        if status == "approved" and approval_is_current:
            raise IllegalTransition("the sense is already approved and the approval is current")
        return Outcome("approved", "approved")
    if action == "reject":
        if status == "rejected":
            raise IllegalTransition("the sense is already rejected")
        return Outcome("rejected", "rejected")
    # defer
    if status in ("draft", "in_review"):
        return Outcome("deferred", None)
    raise IllegalTransition("only a sense that is unreviewed or in review can be deferred")
