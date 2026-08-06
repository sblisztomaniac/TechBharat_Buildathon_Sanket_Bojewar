"""The approval handler — spec.md §5. The only module that imports ``github``.

Every human decision passes through here, and every side effect leaves from
here. The review screen calls these functions; it does not know GitHub exists.

Three things are enforced in this file rather than in the template, because a
disabled control is a courtesy and not a guarantee:

* an item whose owner is ``UNRESOLVED`` cannot be approved (§6)
* an approval cannot be attributed to nobody — a named reviewer is required (§11)
* the ``approved`` audit row is written **before** ``ApprovedItem`` exists, so
  the id the gate checks cannot be invented after the fact (§5)

That last ordering is the whole design. ``create_issue`` re-reads the row from
the database and refuses if it is missing, is not an approval, or is not about
this item — so even code that hand-builds an ``ApprovedItem`` cannot get past
it without first having written a real approval into an append-only table.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any, Sequence

from app import github, store
from app.payload import issue_payload
from app.resolve import UNRESOLVED

APPROVABLE_STATUSES = ("pending", "failed", "approved")
"""What ``[Approve]`` may act on.

``failed`` is here because §10 requires a failed creation to be re-offered.
``approved`` is here for the item approved while ``DRY_RUN=true``: it has a
real approval row and no issue, so once the flag is flipped the same control
finishes the job. ``created`` and ``rejected`` are terminal until undone.
"""


class ApprovalRefused(ValueError):
    """A decision the handler will not make. Carries a message for the UI."""


@dataclass
class Outcome:
    """One decision's result, in a form the review screen can render."""

    item_id: int
    ok: bool
    message: str
    status: str | None = None
    url: str | None = None
    result: github.IssueResult | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _require_reviewer(actor: str | None) -> str:
    """No anonymous approvals. §11 stamps a named human on every decision row."""
    actor = (actor or "").strip()
    if not actor:
        raise ApprovalRefused(
            "Set a reviewer name before deciding anything — every approval is "
            "stamped with who made it (spec.md §11)."
        )
    return actor


def _load(conn: sqlite3.Connection, item_id: int) -> sqlite3.Row:
    row = store.get_item(conn, item_id)
    if row is None:
        raise ApprovalRefused(f"No action item {item_id}.")
    return row


def payload_for(conn: sqlite3.Connection, item: sqlite3.Row):
    """The exact payload this item would post — brief.md must-have #7.

    Shared with the review screen, which imports ``payload.py`` directly rather
    than this module, so the preview and the post are one function.
    """
    meeting = store.get_meeting(conn, item["meeting_id"])
    return issue_payload(
        item,
        roster=store.roster_for_meeting(conn, item["meeting_id"]),
        recap_number=meeting["recap_issue_number"] if meeting else None,
        meeting_title=meeting["title"] if meeting else None,
        meeting_date=meeting["meeting_date"] if meeting else None,
    )


def is_approvable(item: sqlite3.Row) -> bool:
    """Whether ``[Approve]`` is offered. The server re-checks this regardless."""
    if item["status"] not in APPROVABLE_STATUSES:
        return False
    if item["status"] == "approved" and item["github_issue_url"]:
        return False
    return bool(item["owner_resolved"]) and item["owner_resolved"] != UNRESOLVED


def remaining_items(conn: sqlite3.Connection, meeting_id: int) -> list[sqlite3.Row]:
    """What "approve all remaining" would act on — §16.

    Skips anything unresolved, rejected or already created; keeps failures and
    dry-run approvals, which are exactly the ones still owed an issue.
    """
    return [row for row in store.items_for_meeting(conn, meeting_id) if is_approvable(row)]


# ---------------------------------------------------------------------------
# Editing — spec.md §16, "every field is an input"
# ---------------------------------------------------------------------------


def edit_item(
    conn: sqlite3.Connection,
    *,
    item_id: int,
    fields: dict[str, Any],
    actor: str,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Apply an edit and record it. Returns what changed, empty if nothing did.

    Writes a new ``edited`` row rather than touching the previous one — §11 is
    append-only, so the full history of an item stays reconstructable.

    The fingerprint is deliberately untouched: §9 keys it on ``owner_raw`` and
    the model's original title precisely so that editing the resolved owner here
    does not make the next run of the same transcript look like new work.

    Title and owner are refused blank rather than silently written empty. The
    review form always submits both populated — from the item's current value
    if the reviewer didn't touch the field, or ``UNRESOLVED`` from the owner
    select's own placeholder option — so a blank value here only ever means the
    request bypassed the form (§13's approval-gate probe does exactly this).
    Writing it anyway would corrupt the item: an ``UNRESOLVED`` owner refused at
    the gate would silently lose its sentinel and its title, leaving nothing for
    the reviewer to act on.
    """
    actor = _require_reviewer(actor)
    item = _load(conn, item_id)
    run_id = run_id or store.current_run_id(conn, item["meeting_id"])

    if "title" in fields and not (fields["title"] or "").strip():
        raise ApprovalRefused("Title cannot be blank.")
    if "owner_resolved" in fields and not (fields["owner_resolved"] or "").strip():
        raise ApprovalRefused("Owner cannot be blank.")

    changed = store.update_item(conn, item_id, fields)
    if changed:
        store.log_audit(
            conn,
            run_id=run_id,
            actor=actor,
            action="edited",
            item_id=item_id,
            meeting_id=item["meeting_id"],
            payload={"changed": changed},
            evidence=item["evidence"],
        )
    return changed


# ---------------------------------------------------------------------------
# Rejection
# ---------------------------------------------------------------------------


def reject_item(
    conn: sqlite3.Connection, *, item_id: int, actor: str, run_id: str | None = None
) -> Outcome:
    """Reject an item. It stays visible and greyed, and survives a re-run (§9)."""
    actor = _require_reviewer(actor)
    item = _load(conn, item_id)
    run_id = run_id or store.current_run_id(conn, item["meeting_id"])

    if item["status"] == "created":
        raise ApprovalRefused(
            "That item's issue already exists — close it on GitHub rather than "
            "rejecting it here, so the audit trail stays honest."
        )

    store.set_item_status(conn, item_id, "rejected")
    store.log_audit(
        conn,
        run_id=run_id,
        actor=actor,
        action="rejected",
        item_id=item_id,
        meeting_id=item["meeting_id"],
        payload={"title": item["title"], "owner": item["owner_resolved"]},
        evidence=item["evidence"],
    )
    return Outcome(item_id=item_id, ok=True, message="Rejected.", status="rejected")


def undo_reject(
    conn: sqlite3.Connection, *, item_id: int, actor: str, run_id: str | None = None
) -> Outcome:
    """Put a rejected item back in the queue — §16's guard against a mis-click.

    Recorded as an ``edited`` row rather than by deleting the ``rejected`` one.
    The audit log has no ``UPDATE`` and no ``DELETE``; an undo is another event,
    not the erasure of one.
    """
    actor = _require_reviewer(actor)
    item = _load(conn, item_id)
    run_id = run_id or store.current_run_id(conn, item["meeting_id"])

    if item["status"] != "rejected":
        raise ApprovalRefused("That item is not rejected.")

    store.set_item_status(conn, item_id, "pending")
    store.log_audit(
        conn,
        run_id=run_id,
        actor=actor,
        action="edited",
        item_id=item_id,
        meeting_id=item["meeting_id"],
        payload={"changed": {"status": {"from": "rejected", "to": "pending"}}, "undo": True},
        evidence=item["evidence"],
    )
    return Outcome(item_id=item_id, ok=True, message="Rejection undone.", status="pending")


# ---------------------------------------------------------------------------
# The gate — spec.md §5
# ---------------------------------------------------------------------------


def approve_item(
    conn: sqlite3.Connection, *, item_id: int, actor: str, run_id: str | None = None
) -> Outcome:
    """Approve one item and create its issue. The only path to a side effect.

    Order matters and is not incidental:

    1. refuse anything that must not be approved — unresolved owner, no reviewer
    2. write the ``approved`` audit row, capturing the payload shown
    3. **then** construct the ``ApprovedItem`` carrying that row's id
    4. hand it to ``create_issue``, which verifies the row against the database

    An ``ApprovedItem`` cannot exist before its audit row does, so there is no
    window in which one could be built for an approval that never happened.
    """
    actor = _require_reviewer(actor)
    item = _load(conn, item_id)
    run_id = run_id or store.current_run_id(conn, item["meeting_id"])

    if item["status"] == "created":
        return Outcome(
            item_id=item_id,
            ok=True,
            message="Already created — nothing to do.",
            status="created",
            url=item["github_issue_url"],
        )
    if item["status"] == "rejected":
        raise ApprovalRefused("That item was rejected. Undo the rejection first.")
    if not item["owner_resolved"] or item["owner_resolved"] == UNRESOLVED:
        # §6: the UI disables this control, but the UI is not the guarantee.
        raise ApprovalRefused(
            "This item's owner is UNRESOLVED. Pick an owner before approving — "
            "an issue assigned to nobody is the silent failure this refuses to make."
        )

    payload = payload_for(conn, item)

    audit_id = store.log_audit(
        conn,
        run_id=run_id,
        actor=actor,
        action="approved",
        item_id=item_id,
        meeting_id=item["meeting_id"],
        payload=payload.as_dict(),
        evidence=item["evidence"],
    )
    store.set_item_status(conn, item_id, "approved")

    approved = github.ApprovedItem(
        item_id=item_id,
        audit_id=audit_id,
        meeting_id=int(item["meeting_id"]),
        run_id=run_id,
        actor=actor,
        payload=payload,
    )
    result = github.create_issue(conn, approved)

    if result.status in ("created", "adopted"):
        store.set_item_status(conn, item_id, "created", github_issue_url=result.url)
        message = "Issue created." if result.status == "created" else "Existing issue adopted."
        return Outcome(
            item_id=item_id, ok=True, message=message, status="created", url=result.url, result=result
        )

    if result.status == "dry_run":
        # Approved, audited, and deliberately not created. Leaving the status at
        # `approved` with no URL is what lets the same control finish the job
        # once DRY_RUN is turned off.
        return Outcome(
            item_id=item_id,
            ok=True,
            message="Approved. DRY_RUN=true, so nothing was created.",
            status="approved",
            result=result,
        )

    store.set_item_status(conn, item_id, "failed", error=result.error)
    return Outcome(
        item_id=item_id,
        ok=False,
        message=result.error or "Issue creation failed.",
        status="failed",
        result=result,
    )


def approve_all_remaining(
    conn: sqlite3.Connection, *, meeting_id: int, actor: str, run_id: str | None = None
) -> list[Outcome]:
    """§16's "approve the rest". Continues past a failure, per §10.

    Weakest-first order is preserved, so if a batch does go wrong it goes wrong
    on the items a reviewer was already being asked to look hardest at.
    """
    actor = _require_reviewer(actor)
    run_id = run_id or store.current_run_id(conn, meeting_id)

    outcomes: list[Outcome] = []
    for item in remaining_items(conn, meeting_id):
        try:
            outcomes.append(
                approve_item(conn, item_id=int(item["id"]), actor=actor, run_id=run_id)
            )
        except ApprovalRefused as refusal:
            outcomes.append(
                Outcome(item_id=int(item["id"]), ok=False, message=str(refusal))
            )
    return outcomes


def summarise(outcomes: Sequence[Outcome]) -> str:
    """One line for the flash banner after a batch."""
    created = sum(1 for o in outcomes if o.status == "created")
    simulated = sum(1 for o in outcomes if o.status == "approved")
    failed = sum(1 for o in outcomes if not o.ok)
    parts = []
    if created:
        parts.append(f"{created} issue{'s' if created != 1 else ''} created")
    if simulated:
        parts.append(f"{simulated} approved (simulated — DRY_RUN)")
    if failed:
        parts.append(f"{failed} failed")
    return " · ".join(parts) or "Nothing left to approve."
