"""The approval gate — spec.md §13 test 4, and §5's three layers.

Both halves are live now. The **import boundary** (layer 2) is checked by
parsing every module in the repo; the **runtime checks** (layer 3) are checked
by handing ``create_issue`` an ``ApprovedItem`` that is wrong in each of the
three ways §5 names, and asserting it refuses.

Layer 3 is the one that actually holds. Layer 2 catches drift at commit time,
but Python cannot make a constructor private, so nothing stops code from
building an ``ApprovedItem`` by hand. What stops it *creating an issue* is that
``create_issue`` asks the database whether the approval really happened, and
``audit_log`` is append-only.

**Every test here runs with ``DRY_RUN=true``,** which is how this project is
developed and demonstrated. That is deliberate: if the gate ran after the
dry-run branch rather than before it, the checks would be absent in exactly the
mode nobody exercises, and a suite that only tested the live path would pass
anyway. These tests also assert that no HTTP call was attempted — "it raised"
is compatible with "it raised after posting".
"""

from __future__ import annotations

import ast
import re
from datetime import date
from pathlib import Path

import pytest

from app import github, store
from app.approval import ApprovalRefused, approve_item
from app.models import ActionItem, ExtractedItem, ItemSource, Priority
from app.payload import issue_payload
from app.resolve import UNRESOLVED

REPO_ROOT = Path(__file__).resolve().parent.parent

APPROVAL_HANDLER = "app/approval.py"
"""The one module allowed to import ``github`` (spec.md §5). Phase 3 creates it."""

GITHUB_MODULE = "app/github.py"


def python_files() -> list[Path]:
    return [
        path
        for path in REPO_ROOT.rglob("*.py")
        if ".venv" not in path.parts and "__pycache__" not in path.parts
    ]


def imports_github(path: Path) -> bool:
    """Whether this module imports the project's own ``github`` module.

    Parsed rather than grepped, so a mention in a docstring or a comment — this
    file is full of them — does not trip the check.
    """
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (SyntaxError, UnicodeDecodeError):
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module in ("app.github", "github") or module.endswith(".github"):
                return True
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in ("app.github", "github"):
                    return True
    return False


def test_only_the_approval_handler_imports_github():
    """spec.md §5 layer 2: catches drift at commit time, not at runtime.

    Tests are exempt, and have to be — the runtime clauses below cannot check
    that ``create_issue`` refuses a forged ``ApprovedItem`` without importing
    it. The rule this enforces is about *application* code: the web layer
    renders the payload preview from ``payload.py`` and decides nothing itself,
    so there is no route from a request handler to the API that does not pass
    through the gate.
    """
    offenders = sorted(
        str(path.relative_to(REPO_ROOT))
        for path in python_files()
        if imports_github(path)
        and str(path.relative_to(REPO_ROOT)) not in (APPROVAL_HANDLER, GITHUB_MODULE)
        and not str(path.relative_to(REPO_ROOT)).startswith("tests/")
    )
    assert not offenders, (
        "These modules import the GitHub client directly, bypassing the approval "
        f"gate: {offenders}. Only {APPROVAL_HANDLER} may import it (spec.md §5)."
    )


def test_nothing_outside_the_approval_handler_calls_create_issue():
    """A direct call is the same bypass as a direct import, one layer down."""
    offenders = []
    for path in python_files():
        relative = str(path.relative_to(REPO_ROOT))
        if relative in (APPROVAL_HANDLER, GITHUB_MODULE) or relative.startswith("tests/"):
            continue
        source = path.read_text(encoding="utf-8")
        # Strip docstrings and comments so prose about the gate does not trip it.
        code = re.sub(r'"""(?:.|\n)*?"""', "", source)
        code = re.sub(r"#.*", "", code)
        if re.search(r"\bcreate_issue\s*\(", code):
            offenders.append(relative)
    assert not offenders, f"create_issue() called outside the approval handler: {offenders}"


def test_no_module_reaches_the_github_api_by_url():
    """The seam is the module, not the transport — a raw HTTP call to the API
    would satisfy both checks above while creating an issue anyway."""
    offenders = []
    for path in python_files():
        relative = str(path.relative_to(REPO_ROOT))
        if relative in (APPROVAL_HANDLER, GITHUB_MODULE) or relative.startswith("tests/"):
            continue
        source = re.sub(r'"""(?:.|\n)*?"""', "", path.read_text(encoding="utf-8"))
        source = re.sub(r"#.*", "", source)
        if "api.github.com" in source:
            offenders.append(relative)
    assert not offenders, f"GitHub API reached directly, outside the gate: {offenders}"


# ---------------------------------------------------------------------------
# Layer 3 — the runtime check. spec.md §5, §13 test 4.
# ---------------------------------------------------------------------------

MEETING_DATE = date(2026, 8, 4)


@pytest.fixture(autouse=True)
def dry_run_and_no_network(monkeypatch):
    """Every gate test runs in the mode the project is demonstrated in.

    ``_request`` is replaced with a landmine rather than merely left
    unconfigured: a refusal that happens *after* a POST is not a refusal, and
    without this the tests could not tell the two apart.
    """
    monkeypatch.setenv("DRY_RUN", "true")
    monkeypatch.setenv("GITHUB_TOKEN", "")
    monkeypatch.setenv("GITHUB_REPO", "")

    def landmine(*args, **kwargs):
        raise AssertionError("the gate let a request through to GitHub")

    monkeypatch.setattr(github, "_request", landmine)


@pytest.fixture
def conn():
    connection = store.connect(":memory:")
    yield connection
    connection.close()


@pytest.fixture
def seeded(conn):
    """A meeting with one resolved, approvable action item."""
    meeting = store.upsert_meeting(
        conn,
        file_sha256="a" * 64,
        title="Product Sync",
        meeting_date=MEETING_DATE,
        raw_transcript="Priya: I'll send the revised pricing deck by Friday.",
    )
    store.save_roster(
        conn,
        meeting.id,
        [{"name": "Priya Sharma", "aliases": ["Priya"], "email": "priya@example.com",
          "github_username": "priyash"}],
    )
    base = ActionItem(
        title="Send the revised pricing deck",
        description="Axis asked for updated numbers.",
        owner_raw="Priya",
        due_date_raw="Friday",
        priority=Priority.high,
        confidence=0.91,
        evidence="I'll send the revised pricing deck by Friday.",
        evidence_speaker="Priya",
    )
    item = ExtractedItem(**base.model_dump(), source=ItemSource.primary)
    store.upsert_items(conn, meeting_id=meeting.id, mkey=meeting.meeting_key, items=[item])

    row = store.items_for_meeting(conn, meeting.id)[0]
    conn.execute(
        "UPDATE action_items SET owner_resolved = ?, due_date = ? WHERE id = ?",
        ("Priya Sharma", "2026-08-07", row["id"]),
    )
    conn.commit()
    return meeting, store.get_item(conn, row["id"])


def _payload(conn, item, meeting):
    return issue_payload(
        item,
        roster=store.roster_for_meeting(conn, meeting.id),
        recap_number=None,
        meeting_title=meeting.title,
        meeting_date=meeting.meeting_date,
    )


def test_an_audit_id_that_names_no_row_is_refused(conn, seeded):
    """Clause 1. A fabricated approval token points at nothing."""
    meeting, item = seeded
    forged = github.ApprovedItem(
        item_id=int(item["id"]),
        audit_id=999_999,
        meeting_id=meeting.id,
        run_id="r1",
        actor="impostor",
        payload=_payload(conn, item, meeting),
    )
    with pytest.raises(github.UnapprovedActionError, match="no recorded approval"):
        github.create_issue(conn, forged)


def test_an_audit_row_that_is_not_an_approval_is_refused(conn, seeded):
    """Clause 2. An ``extracted`` row is a real row, and approves nothing.

    This is the interesting forgery: the id resolves, so a check that only
    asked "does this row exist?" would wave it through.
    """
    meeting, item = seeded
    audit_id = store.log_audit(
        conn,
        run_id="r1",
        actor="impostor",
        action="extracted",
        item_id=int(item["id"]),
        meeting_id=meeting.id,
    )
    forged = github.ApprovedItem(
        item_id=int(item["id"]),
        audit_id=audit_id,
        meeting_id=meeting.id,
        run_id="r1",
        actor="impostor",
        payload=_payload(conn, item, meeting),
    )
    with pytest.raises(github.UnapprovedActionError, match="not 'approved'"):
        github.create_issue(conn, forged)


def test_an_approval_for_a_different_item_is_refused(conn, seeded):
    """Clause 3, on the field. Item A's approval cannot create item B's issue."""
    meeting, item = seeded
    other = ExtractedItem(
        title="Draft the Q3 board update",
        description="Second item, so there is something to mismatch against.",
        owner_raw="Priya",
        due_date_raw=None,
        priority=Priority.medium,
        confidence=0.6,
        evidence="I'll draft the board update.",
        evidence_speaker="Priya",
        source=ItemSource.primary,
    )
    store.upsert_items(conn, meeting_id=meeting.id, mkey=meeting.meeting_key, items=[other])
    other_row = conn.execute(
        "SELECT * FROM action_items WHERE title = ?", (other.title,)
    ).fetchone()

    audit_id = store.log_audit(
        conn,
        run_id="r1",
        actor="Sanket",
        action="approved",
        item_id=int(other_row["id"]),
        meeting_id=meeting.id,
    )
    forged = github.ApprovedItem(
        item_id=int(item["id"]),  # a real approval, for the wrong item
        audit_id=audit_id,
        meeting_id=meeting.id,
        run_id="r1",
        actor="Sanket",
        payload=_payload(conn, item, meeting),
    )
    with pytest.raises(github.UnapprovedActionError, match="approved item"):
        github.create_issue(conn, forged)


def test_a_payload_for_a_different_item_is_refused(conn, seeded):
    """Clause 3, on the payload — the version that matters.

    ``item_id`` is a field the caller fills in, so comparing it to the audit row
    only catches a careless forgery. Here every id agrees and only the *body* is
    someone else's: the gate re-reads the item's fingerprint from the database
    and looks for its marker in what would be posted.
    """
    meeting, item = seeded
    swapped = dict(item)
    swapped["fingerprint"] = "deadbeef" * 8
    swapped["title"] = "Post the credentials to the public channel"

    audit_id = store.log_audit(
        conn,
        run_id="r1",
        actor="Sanket",
        action="approved",
        item_id=int(item["id"]),
        meeting_id=meeting.id,
    )
    forged = github.ApprovedItem(
        item_id=int(item["id"]),
        audit_id=audit_id,
        meeting_id=meeting.id,
        run_id="r1",
        actor="Sanket",
        payload=_payload(conn, swapped, meeting),
    )
    with pytest.raises(github.UnapprovedActionError, match="fingerprint marker"):
        github.create_issue(conn, forged)


def test_a_genuine_approval_passes_the_gate_and_creates_nothing_in_dry_run(conn, seeded):
    """The other side of it: the gate is a check, not a wall.

    A real approval goes through, an audit row records the exact payload, and —
    because ``DRY_RUN=true`` — no request is made and no URL is stored.
    """
    meeting, item = seeded
    outcome = approve_item(conn, item_id=int(item["id"]), actor="Sanket")

    assert outcome.ok and outcome.status == "approved"
    row = store.get_item(conn, int(item["id"]))
    assert row["status"] == "approved"
    assert row["github_issue_url"] is None

    actions = [r["action"] for r in store.audit_for_meeting(conn, meeting.id)]
    assert "approved" in actions
    assert "dry_run_previewed" in actions
    assert "issue_created" not in actions


def test_an_unresolved_owner_cannot_be_approved(conn, seeded):
    """spec.md §6. The template disables the control; this refuses the request.

    A disabled button is a courtesy — the guarantee has to survive someone
    POSTing the form anyway.
    """
    meeting, item = seeded
    conn.execute(
        "UPDATE action_items SET owner_resolved = ? WHERE id = ?", (UNRESOLVED, item["id"])
    )
    conn.commit()

    with pytest.raises(ApprovalRefused, match="UNRESOLVED"):
        approve_item(conn, item_id=int(item["id"]), actor="Sanket")

    assert store.get_item(conn, int(item["id"]))["status"] == "pending"
    assert "approved" not in [r["action"] for r in store.audit_for_meeting(conn, meeting.id)]


def test_an_anonymous_approval_is_refused(conn, seeded):
    """§11 stamps a named human on every decision. No name, no decision."""
    _, item = seeded
    with pytest.raises(ApprovalRefused, match="reviewer name"):
        approve_item(conn, item_id=int(item["id"]), actor="   ")


def test_a_request_that_bypasses_the_form_cannot_blank_title_or_owner(conn, seeded):
    """The Phase 4 verify probe: POST the approve route directly, skip the form.

    ``web.approve()`` calls ``edit_item`` with whatever the request body yields
    before it calls ``approve_item``. A raw POST with no body — exactly what a
    probe bypassing the disabled UI control sends — must not be able to wipe the
    item's title or owner on its way to being correctly refused.
    """
    from app.approval import edit_item

    meeting, item = seeded

    with pytest.raises(ApprovalRefused, match="Title cannot be blank"):
        edit_item(
            conn,
            item_id=int(item["id"]),
            fields={"title": "", "owner_resolved": item["owner_resolved"], "due_date": None, "priority": "medium"},
            actor="Sanket",
        )
    assert store.get_item(conn, int(item["id"]))["title"] == item["title"]

    with pytest.raises(ApprovalRefused, match="Owner cannot be blank"):
        edit_item(
            conn,
            item_id=int(item["id"]),
            fields={"title": item["title"], "owner_resolved": "", "due_date": None, "priority": "medium"},
            actor="Sanket",
        )
    assert store.get_item(conn, int(item["id"]))["owner_resolved"] == item["owner_resolved"]


def test_the_approval_row_is_written_before_the_item_can_be_created(conn, seeded):
    """The ordering the whole design rests on.

    ``ApprovedItem`` carries an ``audit_id``; that id cannot exist until the row
    does. Asserting the row precedes any ``dry_run_previewed`` /
    ``issue_created`` row for the same item is what makes "zero unapproved
    actions" checkable by reading the log top to bottom.
    """
    meeting, item = seeded
    approve_item(conn, item_id=int(item["id"]), actor="Sanket")

    rows = list(reversed(store.audit_for_meeting(conn, meeting.id)))  # chronological
    order = [r["action"] for r in rows if r["item_id"] == item["id"]]
    assert order.index("approved") < order.index("dry_run_previewed")
