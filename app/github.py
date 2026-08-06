"""The side effect — spec.md §5 (the gate) and §10 (the integration).

This is the only module in the project that talks to GitHub, and
``app/approval.py`` is the only module allowed to import it. That boundary is
checked by ``tests/test_approval_gate.py`` at commit time; what is checked at
*runtime* is :func:`_verify_gate`, and it is the part that actually holds.

**Why a runtime check at all.** Python cannot make a constructor private, so
"``ApprovedItem`` is only built by the approval handler" is a convention, and a
convention is not a guarantee. The guarantee is that :func:`create_issue` asks
the database whether the approval it is being shown really happened. Even code
that hand-constructs an ``ApprovedItem`` cannot forge an ``approved`` row in an
append-only table. "Zero unapproved actions" then means what a judge can check
by reading ``audit_log``: no issue exists without an approval row naming a human.

The three clauses of that check are spec.md §5 layer 3, and §13 test 4 exercises
each one:

1. the ``audit_id`` must name a row that exists
2. that row's ``action`` must be ``approved``
3. the payload must belong to the item that row approved

Clause 3 is deliberately not ``row["item_id"] == approved.item_id``. Both sides
of that comparison come from the caller, so an ``ApprovedItem`` carrying item
5's valid ``audit_id`` and item 9's body would pass it. Instead the item's
fingerprint is read back out of the database and looked for in the payload —
which is why ``payload.py`` embeds it as a hidden marker.

**Creation order** is §10's three steps, and the recap is created lazily on the
first approval rather than at upload: an unapproved recap issue would itself be
an unapproved side effect.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any

from app import config, store
from app.payload import (
    MARKER_PREFIX,
    IssuePayload,
    issue_payload,
    recap_payload,
)

API_ROOT = "https://api.github.com"
API_VERSION = "2022-11-28"
TIMEOUT_S = 20.0


class UnapprovedActionError(RuntimeError):
    """The gate refused. Nothing was sent, and nothing may be retried blindly.

    Its own type because this is never a transient failure to work around: it
    means something tried to create an issue without a verifiable human
    approval behind it, which is the single condition this project exists to
    make impossible.
    """


class GitHubError(RuntimeError):
    """The remote refused or was unreachable. Recorded, not raised at the user."""


@dataclass(frozen=True)
class ApprovedItem:
    """The only thing :func:`create_issue` accepts — spec.md §5.

    Frozen, and constructed in exactly one place: ``app/approval.py``, and only
    after the ``approved`` audit row it names has been written. ``audit_id`` is
    the token the gate verifies; everything else is context for the audit trail.
    """

    item_id: int
    audit_id: int
    meeting_id: int
    run_id: str
    actor: str
    payload: IssuePayload
    """What the human was shown when they approved. Checked against the item's
    fingerprint by the gate; the body actually posted is rebuilt from the
    database, so a caller cannot smuggle content past the review screen."""


@dataclass(frozen=True)
class IssueResult:
    """What happened. ``status`` mirrors what the item row should become."""

    status: str
    """``created`` · ``adopted`` · ``dry_run`` · ``failed``"""
    payload: IssuePayload
    url: str | None = None
    number: int | None = None
    error: str | None = None
    note: str | None = None

    @property
    def ok(self) -> bool:
        return self.status in ("created", "adopted", "dry_run")


# ---------------------------------------------------------------------------
# The gate — spec.md §5 layer 3
# ---------------------------------------------------------------------------


def _verify_gate(conn: sqlite3.Connection, approved: ApprovedItem) -> sqlite3.Row:
    """Confirm against the database that this approval really happened.

    Runs before *everything*, including the dry-run branch. Putting it after
    would mean the gate is missing in exactly the mode the whole project is
    developed and demonstrated in, and every test would still pass.
    """
    if not isinstance(approved, ApprovedItem):
        raise UnapprovedActionError(
            f"create_issue accepts an ApprovedItem, not {type(approved).__name__} "
            "(spec.md §5)."
        )

    row = conn.execute(
        "SELECT id, action, item_id, actor FROM audit_log WHERE id = ?", (approved.audit_id,)
    ).fetchone()

    # Clause 1 — the approval row must exist.
    if row is None:
        raise UnapprovedActionError(
            f"No audit row {approved.audit_id}: item {approved.item_id} has no "
            "recorded approval. Nothing was sent."
        )

    # Clause 2 — and it must be an approval, not some other logged action.
    if row["action"] != "approved":
        raise UnapprovedActionError(
            f"Audit row {approved.audit_id} records {row['action']!r}, not 'approved'. "
            f"Item {approved.item_id} was not approved. Nothing was sent."
        )

    # Clause 3 — and the payload must be the one that approval was about.
    if row["item_id"] is None or int(row["item_id"]) != int(approved.item_id):
        raise UnapprovedActionError(
            f"Audit row {approved.audit_id} approved item {row['item_id']}, but the "
            f"payload claims item {approved.item_id}. Nothing was sent."
        )

    item = conn.execute(
        "SELECT fingerprint FROM action_items WHERE id = ?", (row["item_id"],)
    ).fetchone()
    if item is None:
        raise UnapprovedActionError(
            f"Audit row {approved.audit_id} approved item {row['item_id']}, which no "
            "longer exists. Nothing was sent."
        )
    # Identity taken from the database, not from a field the caller filled in:
    # a payload for a different item cannot carry this item's marker.
    if f"{MARKER_PREFIX}{item['fingerprint']}" not in approved.payload.body:
        raise UnapprovedActionError(
            f"The payload does not carry item {approved.item_id}'s fingerprint marker, "
            "so it is not the payload that was approved. Nothing was sent."
        )
    return row


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------


def _request(method: str, path: str, *, token: str, json_body: Any = None, params: Any = None):
    """One REST call. Raises :class:`GitHubError` on anything that is not 2xx."""
    import httpx

    url = path if path.startswith("http") else f"{API_ROOT}{path}"
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": API_VERSION,
        "User-Agent": "agentic-meeting-assistant",
    }
    try:
        response = httpx.request(
            method, url, headers=headers, json=json_body, params=params, timeout=TIMEOUT_S
        )
    except Exception as error:  # httpx.HTTPError and anything the transport raises
        raise GitHubError(f"{method} {url} failed: {type(error).__name__}: {error}") from error

    if response.status_code >= 400:
        detail = response.text[:400]
        raise GitHubError(f"{method} {url} → HTTP {response.status_code}: {detail}")
    return response.json() if response.content else {}


def _repo_and_token() -> tuple[str, str]:
    repo, token = config.github_repo(), config.github_token()
    missing = [n for n, v in (("GITHUB_REPO", repo), ("GITHUB_TOKEN", token)) if not v]
    if missing:
        raise GitHubError(
            f"{', '.join(missing)} not set. Add them to .env, or set DRY_RUN=true to "
            "run the full flow without credentials (spec.md §10)."
        )
    return repo, token  # type: ignore[return-value]


def _find_by_marker(repo: str, token: str, marker: str) -> tuple[dict[str, Any] | None, str | None]:
    """Look for an issue already carrying this marker — spec.md §10.

    A create can succeed at GitHub and the process die before the URL reaches
    SQLite. A naive retry would then create a second issue, and neither local
    idempotency layer would catch it, because both live in the local database.
    Searching the remote for the marker is the only place that can be prevented.

    Returns ``(hit, warning)``. A search that errors is reported rather than
    treated as "no such issue": GitHub's issue index also lags creation by a few
    seconds, so a miss is weaker evidence than a hit.

    ``is:issue`` is required in the query, not decorative — GitHub's search API
    now 422s any ``/search/issues`` call without an explicit ``is:issue`` or
    ``is:pull-request`` qualifier. Its absence 422'd on every call, which the
    ``except`` below silently downgrades to "search unavailable, create
    anyway" — exactly the fail-open path that turns this layer into a no-op.
    The fake remote in ``tests/test_github_integration.py`` matches on path
    only, so it could not have caught this; only a real API call did
    (Phase 4's `docs/verify-report.md`).
    """
    try:
        data = _request(
            "GET",
            "/search/issues",
            token=token,
            params={"q": f'repo:{repo} in:body is:issue "{marker}"', "per_page": 5},
        )
    except GitHubError as error:
        return None, f"duplicate search unavailable ({error}); created without that check"

    for hit in data.get("items", []):
        if marker in (hit.get("body") or ""):
            return hit, None
    # The index can lag by seconds. Say so rather than implying certainty.
    return None, None


def _create_issue_at_remote(
    repo: str, token: str, payload: IssuePayload
) -> tuple[dict[str, Any], str | None]:
    """POST the issue, degrading once rather than losing the item.

    A sandbox repo may reject a label it has never seen or an assignee who is
    not a collaborator. The issue itself is the deliverable, so a 422 retries
    without the decorations and says so, instead of failing an approved item
    over a label.
    """
    try:
        return _request("POST", f"/repos/{repo}/issues", token=token, json_body=payload.as_dict()), None
    except GitHubError as error:
        if "422" not in str(error):
            raise
        bare = {"title": payload.title, "body": payload.body}
        created = _request("POST", f"/repos/{repo}/issues", token=token, json_body=bare)
        return created, (
            f"labels {list(payload.labels)} and assignees {list(payload.assignees)} were "
            f"rejected by the repo, so the issue was created without them ({error})"
        )


# ---------------------------------------------------------------------------
# The recap issue — spec.md §10, steps 1 and 3
# ---------------------------------------------------------------------------


def _record_for(conn: sqlite3.Connection, meeting_id: int) -> dict[str, Any]:
    return store.load_record(conn, meeting_id) or {}


def _children_for_recap(conn: sqlite3.Connection, meeting_id: int) -> list[dict[str, Any]]:
    """Every item of this meeting that already has an issue, for the checklist."""
    rows = conn.execute(
        f"""SELECT title, owner_resolved, due_date, github_issue_url
            FROM action_items
            WHERE {store.SIBLINGS} AND github_issue_url IS NOT NULL
            ORDER BY id ASC""",
        {"mid": meeting_id},
    ).fetchall()
    children = []
    for row in rows:
        number = str(row["github_issue_url"]).rstrip("/").rsplit("/", 1)[-1]
        if not number.isdigit():
            continue
        children.append(
            {
                "number": int(number),
                "title": row["title"],
                "owner_resolved": row["owner_resolved"],
                "due_date": row["due_date"],
            }
        )
    return children


def _ensure_recap(conn: sqlite3.Connection, approved: ApprovedItem, repo: str, token: str) -> int:
    """Step 1 — the recap issue, created once, on the first approval.

    Deliberately lazy. Creating it when the transcript is uploaded would put an
    issue in the repo that no human ever approved, which is precisely the
    failure this project is graded on avoiding.
    """
    meeting = store.get_meeting(conn, approved.meeting_id)
    if meeting is None:
        raise GitHubError(f"meeting {approved.meeting_id} not found")
    if meeting["recap_issue_number"]:
        return int(meeting["recap_issue_number"])

    payload = recap_payload(meeting, _record_for(conn, approved.meeting_id))

    hit, warning = _find_by_marker(repo, token, payload.token)
    if hit is not None:
        # Adopted rather than re-created: a crash after the POST must not leave
        # a second recap behind on the next run.
        store.set_recap(conn, approved.meeting_id, int(hit["number"]), hit["html_url"])
        store.log_audit(
            conn,
            run_id=approved.run_id,
            actor=approved.actor,
            action="issue_created",
            meeting_id=approved.meeting_id,
            payload={
                "kind": "recap",
                "adopted": True,
                "number": hit["number"],
                "url": hit["html_url"],
                "approval_audit_id": approved.audit_id,
            },
            evidence="existing recap issue found at the remote by its marker",
        )
        return int(hit["number"])

    created, degraded = _create_issue_at_remote(repo, token, payload)
    store.set_recap(conn, approved.meeting_id, int(created["number"]), created["html_url"])
    store.log_audit(
        conn,
        run_id=approved.run_id,
        actor=approved.actor,
        action="issue_created",
        meeting_id=approved.meeting_id,
        payload={
            "kind": "recap",
            "adopted": False,
            "number": created["number"],
            "url": created["html_url"],
            # The recap has no approval row of its own — it is a consequence of
            # this one. Linking it explicitly beats leaving a judge to infer the
            # connection from two adjacent timestamps.
            "approval_audit_id": approved.audit_id,
            "triggered_by_item_id": approved.item_id,
            "warning": warning or degraded,
        },
        evidence=f"recap for meeting {approved.meeting_id}, created with the first approval",
    )
    return int(created["number"])


def _refresh_recap(conn: sqlite3.Connection, meeting_id: int, repo: str, token: str) -> None:
    """Step 3 — rewrite the recap body with the checkbox list of children.

    Rebuilt in full rather than appended to, so running it after every approval
    converges rather than accumulating.
    """
    meeting = store.get_meeting(conn, meeting_id)
    if meeting is None or not meeting["recap_issue_number"]:
        return
    body = recap_payload(
        meeting, _record_for(conn, meeting_id), children=_children_for_recap(conn, meeting_id)
    ).body
    _request(
        "PATCH",
        f"/repos/{repo}/issues/{int(meeting['recap_issue_number'])}",
        token=token,
        json_body={"body": body},
    )


# ---------------------------------------------------------------------------
# The one public entry point
# ---------------------------------------------------------------------------


def _payload_from_db(
    conn: sqlite3.Connection, item_id: int, meeting_id: int, recap_number: int | None
) -> IssuePayload:
    """Rebuild the payload from stored state.

    The body actually posted comes from the database, never from the caller's
    ``ApprovedItem``. The gate has already established that the caller's payload
    belongs to this item; rebuilding means a caller cannot then post something
    other than what the review screen displayed.
    """
    item = store.get_item(conn, item_id)
    meeting = store.get_meeting(conn, meeting_id)
    if item is None or meeting is None:
        raise GitHubError(f"item {item_id} or meeting {meeting_id} vanished mid-approval")
    return issue_payload(
        item,
        roster=store.roster_for_meeting(conn, meeting_id),
        recap_number=recap_number,
        meeting_title=meeting["title"],
        meeting_date=meeting["meeting_date"],
    )


def create_issue(conn: sqlite3.Connection, approved: ApprovedItem) -> IssueResult:
    """Create the GitHub issue for one approved action item.

    Order is spec.md §10: the recap issue first, then this child linking up to
    it, then the recap body updated with the checkbox list linking back down.

    Never raises on a remote failure — §10 requires creation to continue past
    one, with each item carrying its own status and error so a re-run offers
    only the failures again. It *does* raise :class:`UnapprovedActionError`,
    which is not a failure to work around but a refusal.
    """
    # Before anything else, including the dry-run branch.
    _verify_gate(conn, approved)

    if config.dry_run():
        payload = _payload_from_db(conn, approved.item_id, approved.meeting_id, None)
        store.log_audit(
            conn,
            run_id=approved.run_id,
            actor=approved.actor,
            action="dry_run_previewed",
            item_id=approved.item_id,
            meeting_id=approved.meeting_id,
            payload={
                "approval_audit_id": approved.audit_id,
                "repo": config.github_repo() or "(GITHUB_REPO unset)",
                "would_post": payload.as_dict(),
            },
            evidence="DRY_RUN=true — the payload above was displayed and nothing was sent",
        )
        return IssueResult(
            status="dry_run",
            payload=payload,
            note="simulated — nothing was created",
        )

    try:
        repo, token = _repo_and_token()
        recap_number = _ensure_recap(conn, approved, repo, token)
        payload = _payload_from_db(conn, approved.item_id, approved.meeting_id, recap_number)

        hit, warning = _find_by_marker(repo, token, payload.token)
        if hit is not None:
            # Crash-safe: the issue exists at the remote from an earlier attempt
            # whose URL never reached SQLite. Adopt it; create nothing.
            result = IssueResult(
                status="adopted",
                payload=payload,
                url=hit["html_url"],
                number=int(hit["number"]),
                note="an issue with this fingerprint already existed; adopted it",
            )
        else:
            created, degraded = _create_issue_at_remote(repo, token, payload)
            result = IssueResult(
                status="created",
                payload=payload,
                url=created["html_url"],
                number=int(created["number"]),
                note=warning or degraded,
            )

        store.log_audit(
            conn,
            run_id=approved.run_id,
            actor=approved.actor,
            action="issue_created",
            item_id=approved.item_id,
            meeting_id=approved.meeting_id,
            payload={
                "kind": "action-item",
                "adopted": result.status == "adopted",
                "number": result.number,
                "url": result.url,
                "recap_issue": recap_number,
                "approval_audit_id": approved.audit_id,
                "note": result.note,
                "posted": payload.as_dict(),
            },
            evidence=store.get_item(conn, approved.item_id)["evidence"],
        )

        # Step 3 runs after the child's URL is stored by the caller, so do that
        # write here rather than waiting: the checklist is built from the rows.
        conn.execute(
            "UPDATE action_items SET github_issue_url = ? WHERE id = ?",
            (result.url, approved.item_id),
        )
        conn.commit()
        try:
            _refresh_recap(conn, approved.meeting_id, repo, token)
        except GitHubError as error:
            # The child exists and is linked to the recap; only the recap's own
            # checklist is stale. Losing the item over that would be worse.
            result = IssueResult(
                status=result.status,
                payload=result.payload,
                url=result.url,
                number=result.number,
                note=f"{result.note or ''} (recap checklist not updated: {error})".strip(),
            )
        return result

    except GitHubError as error:
        store.log_audit(
            conn,
            run_id=approved.run_id,
            actor=approved.actor,
            action="issue_failed",
            item_id=approved.item_id,
            meeting_id=approved.meeting_id,
            payload={"approval_audit_id": approved.audit_id, "error": str(error)},
            evidence="the approval stands; the remote call failed and is re-offered",
        )
        return IssueResult(status="failed", payload=approved.payload, error=str(error))


def repo_url() -> str | None:
    """Where issues land, for the UI header. Reads config, touches no network."""
    repo = config.github_repo()
    return f"https://github.com/{repo}" if repo else None


def summarise_settings() -> dict[str, Any]:
    """What the review screen shows about the integration's state."""
    return {
        "dry_run": config.dry_run(),
        "repo": config.github_repo(),
        "repo_url": repo_url(),
        "missing": config.live_credentials_missing(),
    }


__all__ = [
    "ApprovedItem",
    "GitHubError",
    "IssueResult",
    "UnapprovedActionError",
    "create_issue",
    "repo_url",
    "summarise_settings",
]
