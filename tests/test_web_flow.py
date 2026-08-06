"""The loop, end to end — spec.md §17's Phase 3 done-when list.

Drives the real application through ``TestClient``: real ingest, real
resolution, real persistence, real approval gate, real templates. Extraction is
the one thing not re-run — the gold transcript already has a ``.cache/`` entry,
so this exercises the whole pipeline for zero API calls, which is the point of
the cache (spec.md §3).

Everything here runs with ``DRY_RUN=true``. That is the mode a judge can run
with no credentials at all (§14), and the mode in which "nothing is created
without approval" is easiest to state precisely: **no HTTP call is made at
all**, so every assertion about what did not happen is exact.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from app import store

REPO_ROOT = Path(__file__).resolve().parent.parent
GOLD = REPO_ROOT / "eval" / "gold"
MANIFEST = json.loads((GOLD / "manifest.json").read_text())

pytestmark = pytest.mark.skipif(
    not (GOLD / "transcript.txt").exists(), reason="gold transcript not present"
)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "true")
    monkeypatch.setenv("GITHUB_TOKEN", "")
    monkeypatch.setenv("GITHUB_REPO", "")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path / "uploads"))

    from fastapi.testclient import TestClient

    from app import github, web

    # Nothing should reach the network in dry run. If anything does, this says
    # so loudly instead of quietly failing a DNS lookup somewhere.
    def landmine(*args, **kwargs):
        raise AssertionError("a request was made to GitHub during a dry run")

    monkeypatch.setattr(github, "_request", landmine)

    with TestClient(web.app) as test_client:
        test_client.cookies.set("reviewer", "Sanket")
        yield test_client


def _upload(client) -> int:
    """Upload the gold transcript and wait for processing to finish."""
    with open(GOLD / "transcript.txt", "rb") as transcript, open(
        GOLD / "roster.json", "rb"
    ) as roster:
        response = client.post(
            "/upload",
            files={
                "transcript": ("transcript.txt", transcript, "text/plain"),
                "roster": ("roster.json", roster, "application/json"),
            },
            data={
                "meeting_date": MANIFEST["meeting_date"],
                "title": MANIFEST["title"],
            },
            follow_redirects=False,
        )
    assert response.status_code == 303, response.text
    location = response.headers["location"]
    meeting_id = int(location.split("/meeting/")[1].split("/")[0].split("?")[0])

    deadline = time.time() + 120
    while time.time() < deadline:
        status = client.get(f"/meeting/{meeting_id}/status").json()
        assert not status["error"], status["error"]
        if status["done"]:
            return meeting_id
        time.sleep(0.2)
    raise AssertionError("processing did not finish within 120s")


def _conn():
    return store.connect()


def _items(meeting_id):
    conn = _conn()
    try:
        return store.items_for_meeting(conn, meeting_id)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Upload → record → review
# ---------------------------------------------------------------------------


def test_upload_produces_a_review_screen_with_the_structured_record(client):
    meeting_id = _upload(client)
    page = client.get(f"/meeting/{meeting_id}").text

    assert "Action items" in page
    assert "Executive summary" in page
    assert "payload preview" in page
    assert "DRY RUN" in page

    rows = _items(meeting_id)
    assert len(rows) >= 15
    # Weakest first (§16) — review effort lands where it is needed.
    confidences = [r["confidence"] for r in rows]
    assert confidences == sorted(confidences)


def test_the_payload_preview_is_the_payload_that_would_be_posted(client):
    """brief.md must-have #7 — "a person sees the exact payload"."""
    meeting_id = _upload(client)
    page = client.get(f"/meeting/{meeting_id}").text

    row = next(r for r in _items(meeting_id) if r["owner_resolved"] != "UNRESOLVED")
    assert "meeting-action" in page
    assert f"priority:{row['priority']}" in page
    # The hidden marker the remote-idempotency search looks for is in the body
    # the reviewer is shown, not added afterwards.
    assert f"meeting-assistant:fingerprint:{row['fingerprint']}" in page
    # The recap link is the one field that differs between preview and post, so
    # it is rendered as a visible placeholder rather than quietly omitted.
    assert "Part of the meeting recap" in page


def test_the_speaker_is_not_repeated_when_the_excerpt_already_names_them(client):
    """A transcript line often arrives as "[00:03:35] Daniel Okafor: …".

    Prefixing the speaker unconditionally produced the name twice in the issue
    body, which a reviewer checking the payload against the transcript has to
    stop and untangle.
    """
    from app.payload import issue_payload

    _upload(client)
    doubled = issue_payload(
        {
            "title": "t", "description": "d", "owner_resolved": "Daniel Okafor",
            "due_date": None, "priority": "low", "confidence": 0.4,
            "source": "primary", "fingerprint": "abc",
            "evidence": "[00:03:35] Daniel Okafor: I'll poke at it when I get a gap.",
            "evidence_speaker": "Daniel Okafor",
        }
    )
    assert doubled.body.count("Daniel Okafor:") == 1

    bare = issue_payload(
        {
            "title": "t", "description": "d", "owner_resolved": "Priya Sharma",
            "due_date": None, "priority": "low", "confidence": 0.9,
            "source": "primary", "fingerprint": "abc",
            "evidence": "I'll send the deck.", "evidence_speaker": "Priya Sharma",
        }
    )
    assert "> Priya Sharma: I'll send the deck." in bare.body


# ---------------------------------------------------------------------------
# The three review actions — spec.md §16
# ---------------------------------------------------------------------------


def test_an_unresolved_item_cannot_be_approved(client):
    """§6, and the reason it is a *server* check: the control is disabled in the
    template, but a POST that ignores that must still be refused."""
    meeting_id = _upload(client)
    unresolved = [r for r in _items(meeting_id) if r["owner_resolved"] == "UNRESOLVED"]
    assert unresolved, "the gold transcript seeds an owner who is not on the roster"
    item = unresolved[0]

    page = client.get(f"/meeting/{meeting_id}").text
    assert "UNRESOLVED" in page and "disabled" in page

    response = client.post(
        f"/meeting/{meeting_id}/items/{item['id']}/approve",
        data={"title": item["title"], "owner": "UNRESOLVED", "priority": item["priority"]},
        follow_redirects=True,
    )
    assert "UNRESOLVED" in response.text

    conn = _conn()
    try:
        after = store.get_item(conn, item["id"])
        assert after["status"] == "pending"
        approvals = [
            r
            for r in store.audit_for_meeting(conn, meeting_id, action="approved")
            if r["item_id"] == item["id"]
        ]
        assert not approvals
    finally:
        conn.close()


def test_editing_an_owner_then_approving_works(client):
    """The demo's "edit one owner" beat, in one click."""
    meeting_id = _upload(client)
    item = next(r for r in _items(meeting_id) if r["owner_resolved"] == "UNRESOLVED")

    client.post(
        f"/meeting/{meeting_id}/items/{item['id']}/approve",
        data={
            "title": item["title"],
            "owner": "UNRESOLVED",
            "owner_other": "Priya Sharma",
            "due_date": "2026-08-14",
            "priority": "high",
        },
        follow_redirects=True,
    )

    conn = _conn()
    try:
        after = store.get_item(conn, item["id"])
        assert after["owner_resolved"] == "Priya Sharma"
        assert after["due_date"] == "2026-08-14"
        assert after["status"] == "approved"

        actions = [
            r["action"]
            for r in store.audit_for_meeting(conn, meeting_id)
            if r["item_id"] == item["id"]
        ]
        # The edit is its own row, written before the approval it enabled.
        assert "edited" in actions and "approved" in actions
        assert "dry_run_previewed" in actions
        # The fingerprint is untouched by an owner edit (§9), so a re-run of the
        # same transcript still recognises this item.
        assert after["fingerprint"] == item["fingerprint"]
    finally:
        conn.close()


def test_rejecting_an_item_and_undoing_it(client):
    meeting_id = _upload(client)
    item = _items(meeting_id)[0]

    client.post(f"/meeting/{meeting_id}/items/{item['id']}/reject", follow_redirects=True)
    conn = _conn()
    try:
        assert store.get_item(conn, item["id"])["status"] == "rejected"
    finally:
        conn.close()

    page = client.get(f"/meeting/{meeting_id}").text
    assert "Undo" in page

    client.post(f"/meeting/{meeting_id}/items/{item['id']}/undo", follow_redirects=True)
    conn = _conn()
    try:
        assert store.get_item(conn, item["id"])["status"] == "pending"
        # An undo is another event, never the erasure of one — §11 is append-only.
        actions = [
            r["action"]
            for r in store.audit_for_meeting(conn, meeting_id)
            if r["item_id"] == item["id"]
        ]
        assert "rejected" in actions
    finally:
        conn.close()


def test_approve_all_remaining_skips_the_unresolved_and_the_rejected(client):
    meeting_id = _upload(client)
    rows = _items(meeting_id)
    rejected = next(r for r in rows if r["owner_resolved"] != "UNRESOLVED")
    client.post(f"/meeting/{meeting_id}/items/{rejected['id']}/reject", follow_redirects=True)

    confirm = client.get(f"/meeting/{meeting_id}/approve-all").text
    assert "Approve" in confirm and "Skipped" in confirm

    client.post(f"/meeting/{meeting_id}/approve-all", follow_redirects=True)

    conn = _conn()
    try:
        after = {r["id"]: r for r in store.items_for_meeting(conn, meeting_id)}
        assert after[rejected["id"]]["status"] == "rejected"
        for row in after.values():
            if row["owner_resolved"] == "UNRESOLVED":
                assert row["status"] == "pending"
            elif row["id"] != rejected["id"]:
                assert row["status"] == "approved"
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Dry run, idempotency, audit — the architectural metrics
# ---------------------------------------------------------------------------


def test_dry_run_records_the_payload_and_creates_nothing(client):
    meeting_id = _upload(client)
    item = next(r for r in _items(meeting_id) if r["owner_resolved"] != "UNRESOLVED")

    client.post(
        f"/meeting/{meeting_id}/items/{item['id']}/approve",
        data={"title": item["title"], "owner": item["owner_resolved"],
              "priority": item["priority"]},
        follow_redirects=True,
    )

    conn = _conn()
    try:
        after = store.get_item(conn, item["id"])
        assert after["status"] == "approved"
        assert after["github_issue_url"] is None
        assert store.get_meeting(conn, meeting_id)["recap_issue_number"] is None

        previews = store.audit_for_meeting(conn, meeting_id, action="dry_run_previewed")
        payload = json.loads(previews[0]["payload_json"])
        assert payload["would_post"]["title"] == item["title"]
        assert "meeting-action" in payload["would_post"]["labels"]
        # Nothing claims an issue exists.
        assert not store.audit_for_meeting(conn, meeting_id, action="issue_created")
    finally:
        conn.close()

    assert "simulated — nothing created" in client.get(f"/meeting/{meeting_id}").text


def test_re_uploading_the_same_file_creates_no_duplicates(client):
    """The judge's literal test (brief.md §B.3, duplicate suppression)."""
    meeting_id = _upload(client)
    before = len(_items(meeting_id))

    item = next(r for r in _items(meeting_id) if r["owner_resolved"] != "UNRESOLVED")
    client.post(f"/meeting/{meeting_id}/items/{item['id']}/reject", follow_redirects=True)

    with open(GOLD / "transcript.txt", "rb") as transcript:
        again = client.post(
            "/upload",
            files={"transcript": ("transcript.txt", transcript, "text/plain")},
            data={"meeting_date": MANIFEST["meeting_date"], "title": MANIFEST["title"]},
            follow_redirects=False,
        )

    # Straight back to the existing review page — no second extraction.
    assert again.headers["location"] == f"/meeting/{meeting_id}?rerun=1"
    assert "Already processed" in client.get(f"/meeting/{meeting_id}?rerun=1").text

    conn = _conn()
    try:
        assert len(store.items_for_meeting(conn, meeting_id)) == before
        assert store.count_items(conn) == before
        assert int(conn.execute("SELECT COUNT(*) FROM meetings").fetchone()[0]) == 1
        # A previously-rejected item stays rejected and is never re-offered.
        assert store.get_item(conn, item["id"])["status"] == "rejected"

        # §11: the second run is visibly distinct in the audit view — its own
        # run_id, and a row that says plainly it inserted nothing.
        runs = store.audit_for_meeting(conn, meeting_id, action="extracted")
        assert len(runs) == 2
        assert len({r["run_id"] for r in runs}) == 2
        rerun_row = json.loads(runs[0]["payload_json"])
        assert rerun_row["is_rerun"] and rerun_row["skipped_extraction"]
        assert rerun_row["items_inserted"] == 0
    finally:
        conn.close()


def test_a_corrected_transcript_lands_on_the_same_meeting_not_an_empty_page(
    client, monkeypatch
):
    """§9's other re-upload: same title and date, different bytes.

    A corrected file gets a new ``file_sha256``, so a new ``meetings`` row —
    but its items deduplicate by fingerprint onto the *original* row. A review
    page filtered on ``meeting_id`` would therefore render the correction's
    page completely empty while its items sat one row away, which on a demo
    reads as "the system lost everything".

    Extraction is stubbed here, and has to be: the corrected bytes have no
    cache entry, so letting it run would spend an API call on every test run —
    which is exactly what the cache exists to prevent (CLAUDE.md rule 5). The
    stub returns the original record plus one genuinely new commitment, which
    is the case worth proving: a correction must be able to *add* work, not
    just avoid duplicating it.
    """
    meeting_id = _upload(client)
    original = _items(meeting_id)
    assert original

    item = original[0]
    client.post(f"/meeting/{meeting_id}/items/{item['id']}/reject", follow_redirects=True)

    conn = _conn()
    try:
        stored = store.load_record(conn, meeting_id)
    finally:
        conn.close()

    from app import extract as extract_mod
    from app import pipeline
    from app.models import ExtractedRecord

    record = ExtractedRecord.model_validate(stored)
    record.action_items.append(
        record.action_items[0].model_copy(
            update={
                "title": "Book the venue for the offsite",
                "owner_raw": "Priya",
                "evidence": "Priya Sharma: I'll book the venue for the offsite.",
            }
        )
    )
    monkeypatch.setattr(
        pipeline.extract_mod,
        "extract_with_trace",
        lambda *a, **k: extract_mod.ExtractionTrace(
            record=record, model="(stub)", elapsed_s=0.0, cached=True,
            pass_count=2, cache_path=Path("."), prompt_sha="stub",
        ),
    )

    corrected = (GOLD / "transcript.txt").read_text() + (
        "\nPriya Sharma: [00:41:02] I'll book the venue for the offsite.\n"
    )
    response = client.post(
        "/upload",
        files={"transcript": ("transcript.txt", corrected.encode(), "text/plain")},
        data={"meeting_date": MANIFEST["meeting_date"], "title": MANIFEST["title"]},
        follow_redirects=False,
    )
    assert "corrected=1" in response.headers["location"], "the correction must not be silent"
    new_id = int(response.headers["location"].split("/meeting/")[1].split("/")[0])
    assert new_id != meeting_id, "a corrected file is a new upload of the same meeting"

    deadline = time.time() + 60
    while time.time() < deadline:
        state = client.get(f"/meeting/{new_id}/status").json()
        assert not state["error"], state["error"]
        if state["done"]:
            break
        time.sleep(0.1)

    conn = _conn()
    try:
        # Both pages show the same meeting, because they are the same meeting.
        after_new = store.items_for_meeting(conn, new_id)
        after_old = store.items_for_meeting(conn, meeting_id)
        assert [r["id"] for r in after_new] == [r["id"] for r in after_old]

        # Exactly one item was added: the new commitment. Nothing duplicated.
        assert len(after_new) == len(original) + 1
        assert "Book the venue for the offsite" in [r["title"] for r in after_new]

        # The rejection survives the correction — no duplicate human work (§9).
        assert store.get_item(conn, item["id"])["status"] == "rejected"

        # History lists one meeting, not two, and says how many uploads it took.
        listed = store.list_meetings(conn)
        assert len(listed) == 1 and listed[0]["upload_count"] == 2
        assert listed[0]["item_count"] == len(original) + 1
    finally:
        conn.close()

    assert "Corrected transcript" in client.get(f"/meeting/{new_id}?corrected=1").text


def test_the_audit_page_shows_a_row_per_decision_and_side_effect(client):
    meeting_id = _upload(client)
    item = next(r for r in _items(meeting_id) if r["owner_resolved"] != "UNRESOLVED")
    client.post(
        f"/meeting/{meeting_id}/items/{item['id']}/approve",
        data={"title": item["title"], "owner": item["owner_resolved"],
              "priority": item["priority"]},
        follow_redirects=True,
    )

    page = client.get(f"/meeting/{meeting_id}/audit").text
    for action in ("extracted", "approved", "dry_run_previewed"):
        assert action in page
    assert "Sanket" in page  # the named human on every decision row

    filtered = client.get(f"/meeting/{meeting_id}/audit?action=approved").text
    assert "approved" in filtered

    conn = _conn()
    try:
        rows = store.audit_for_meeting(conn, meeting_id)
        assert all(r["actor"] for r in rows)
        # Every row carries what it was based on — §11's third clause.
        assert all(r["evidence"] for r in rows if r["action"] in ("approved", "extracted"))
    finally:
        conn.close()


def test_history_lists_the_meeting(client):
    meeting_id = _upload(client)
    page = client.get("/meetings").text
    # Escaped, because the gold title carries an "&" — which is the templates
    # doing their job, not a mismatch.
    assert MANIFEST["title"].replace("&", "&amp;") in page
    assert f"/meeting/{meeting_id}" in page
    assert MANIFEST["meeting_date"] in page
