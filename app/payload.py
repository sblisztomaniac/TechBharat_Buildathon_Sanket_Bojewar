"""What a GitHub issue would say — spec.md §10, and §16's payload preview.

**This module reaches no network and imports no client.** That is the point of
its existence: brief.md must-have #7 requires that "a person sees the exact
payload" *before* approving, so the review screen has to render the issue body —
but spec.md §5 forbids anything but the approval handler importing ``github``.
Splitting payload construction out lets both sides call the same function, so
the preview is the posted body by construction rather than by two code paths
that are meant to agree.

The hidden marker is the other reason this is shared. ``create_issue`` searches
the target repo for it before creating anything (§10, crash-safe creation), and
the gate re-derives an item's identity from it (§5), so exactly one function may
decide what it looks like.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

MARKER_PREFIX = "meeting-assistant:fingerprint:"
"""Marks a child issue as belonging to a known action item."""

RECAP_MARKER_PREFIX = "meeting-assistant:recap:"
"""Marks the recap issue as belonging to a known meeting."""


def marker_token(fingerprint: str) -> str:
    """The searchable string. What GitHub's search index is asked for."""
    return f"{MARKER_PREFIX}{fingerprint}"


def recap_marker_token(meeting_key: str) -> str:
    return f"{RECAP_MARKER_PREFIX}{meeting_key}"


def _comment(token: str) -> str:
    """An HTML comment renders to nothing in Markdown, so the marker is free."""
    return f"<!-- {token} -->"


@dataclass(frozen=True)
class IssuePayload:
    """Exactly what would be POSTed, and exactly what the reviewer is shown."""

    title: str
    body: str
    labels: tuple[str, ...]
    assignees: tuple[str, ...]
    token: str
    """The marker string embedded in ``body`` — searched for at the remote."""

    def as_dict(self) -> dict[str, Any]:
        """The JSON GitHub receives. Also what lands in the audit row."""
        return {
            "title": self.title,
            "body": self.body,
            "labels": list(self.labels),
            "assignees": list(self.assignees),
        }


def owner_contact(roster: Iterable[Mapping[str, Any]], owner_resolved: str | None) -> dict[str, Any]:
    """Look an edited owner's email and handle back up from the roster.

    ``action_items`` stores the resolved *name* only, so that a human retyping
    an owner on the review screen picks up that person's real handle rather than
    keeping the one the extractor happened to resolve. An owner typed in free
    text that matches nobody simply carries no assignee — GitHub would drop an
    unknown assignee silently anyway, and a wrong one is worse than none.
    """
    if not owner_resolved:
        return {"email": None, "github_username": None}
    wanted = owner_resolved.strip().lower()
    for person in roster:
        if str(person.get("name", "")).strip().lower() == wanted:
            return {
                "email": person.get("email"),
                "github_username": person.get("github_username"),
            }
    return {"email": None, "github_username": None}


def _quote(text: str | None) -> str:
    """Render a transcript excerpt as a Markdown blockquote."""
    lines = (text or "").strip().splitlines() or [""]
    return "\n".join(f"> {line}" if line.strip() else ">" for line in lines)


def _attributed(evidence: str | None, speaker: str | None) -> str:
    """The excerpt, prefixed with its speaker only when it does not already say.

    Transcripts vary: some excerpts arrive bare, others already carry
    ``[00:03:35] Daniel Okafor:`` because that is how the line reads in the
    file. Prefixing unconditionally produced "Daniel Okafor: [00:03:35] Daniel
    Okafor: …" in the issue body — which a reviewer comparing the payload
    against the transcript has to stop and puzzle over.
    """
    excerpt = (evidence or "").strip()
    if not speaker or speaker.strip().lower() in excerpt[:120].lower():
        return excerpt
    return f"{speaker}: {excerpt}"


def issue_payload(
    item: Mapping[str, Any],
    *,
    roster: Sequence[Mapping[str, Any]] = (),
    recap_number: int | None = None,
    meeting_title: str | None = None,
    meeting_date: str | None = None,
) -> IssuePayload:
    """The child issue for one action item — spec.md §10's field table.

    ``recap_number`` is the only thing that differs between the preview the
    reviewer approves and the body that is posted, because the recap does not
    exist until the first approval. It is rendered as a visible placeholder
    rather than omitted, so the preview never quietly lacks a line the real
    issue has.
    """
    contact = owner_contact(roster, item["owner_resolved"])
    due = item["due_date"]
    priority = item["priority"]
    token = marker_token(item["fingerprint"])

    owner = item["owner_resolved"] or "UNRESOLVED"
    if contact["email"]:
        owner = f"{owner} ({contact['email']})"

    if recap_number is not None:
        recap_line = f"Part of the meeting recap: #{recap_number}"
    else:
        recap_line = "Part of the meeting recap _(issue created with the first approval)_"

    heading = " — ".join(part for part in (meeting_title, meeting_date) if part)

    body = "\n".join(
        [
            item["description"] or "",
            "",
            "| | |",
            "|---|---|",
            f"| Owner | {owner} |",
            f"| Due | {due or '_no date_'} |",
            f"| Priority | {priority} |",
            f"| Confidence | {float(item['confidence']):.2f} |",
            f"| Source | {item['source']} extraction pass |",
            "",
            "**What was said**",
            "",
            _quote(_attributed(item["evidence"], item["evidence_speaker"])),
            "",
            recap_line,
            "",
            f"_Extracted from {heading or 'the meeting transcript'} by the "
            f"Agentic AI Meeting Assistant, and approved by a human before this "
            f"issue was created._",
            "",
            _comment(token),
        ]
    )

    labels = ["meeting-action", f"priority:{priority}"]
    if due:
        # GitHub Issues has no due-date field, so the date lives in a label —
        # queryable, visible, and reachable over REST alone (spec.md §10).
        labels.append(f"due:{due}")

    return IssuePayload(
        title=item["title"],
        body=body,
        labels=tuple(labels),
        assignees=tuple(u for u in [contact["github_username"]] if u),
        token=token,
    )


def _bullets(values: Iterable[str], empty: str) -> str:
    items = [f"- {v}" for v in values if str(v).strip()]
    return "\n".join(items) if items else f"_{empty}_"


def recap_payload(
    meeting: Mapping[str, Any],
    record: Mapping[str, Any] | None,
    *,
    children: Sequence[Mapping[str, Any]] = (),
) -> IssuePayload:
    """The recap issue — spec.md §10.

    Rebuilt from scratch on every write rather than patched incrementally, so
    step 3 ("update the recap body, appending the checkbox list") is idempotent:
    running it twice produces the same body, and a half-finished batch that is
    resumed later converges on the right one.
    """
    record = record or {}
    token = recap_marker_token(meeting["meeting_key"])

    checklist = []
    for child in children:
        owner = child.get("owner_resolved") or "unassigned"
        due = child.get("due_date") or "no date"
        checklist.append(f"- [ ] #{child['number']} — {child['title']} · {owner} · {due}")

    body = "\n".join(
        [
            f"## Executive summary\n\n{record.get('executive_summary') or '_none recorded_'}",
            "",
            "## Decisions",
            "",
            _bullets(record.get("decisions") or [], "none recorded"),
            "",
            "## Open questions",
            "",
            _bullets(record.get("open_questions") or [], "none recorded"),
            "",
            "## Risks and blockers",
            "",
            _bullets(record.get("risks") or [], "none recorded"),
            "",
            "## Action items",
            "",
            (
                "\n".join(checklist)
                if checklist
                else "_None approved yet. Each approved item is appended here._"
            ),
            "",
            f"_Meeting date {meeting['meeting_date']}. Every item below was "
            f"approved by a named human before it was created._",
            "",
            _comment(token),
        ]
    )

    return IssuePayload(
        title=f"Meeting Recap — {meeting['meeting_date']} — {meeting['title']}",
        body=body,
        labels=("meeting-recap",),
        assignees=(),
        token=token,
    )
