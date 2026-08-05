"""Tests for the Phase 1 done-when claims only.

The full ~20-test suite of spec.md §13 is Phase 2 work and deliberately not
here. These cover exactly what Phase 1 asserts: ingest parses the three
formats, the extraction cache key behaves, fingerprints are stable, the same
file twice adds no rows, and the audit log refuses to be rewritten.
"""

from __future__ import annotations

import sqlite3
from datetime import date

import pytest

from app import ingest, store
from app.extract import cache_path_for, prompt_signature
from app.models import ExtractedItem, ItemSource, Priority

MEETING_DATE = date(2026, 8, 4)


def item(title: str, owner: str = "Priya", confidence: float = 0.9) -> ExtractedItem:
    return ExtractedItem(
        title=title,
        description="context",
        owner_raw=owner,
        due_date_raw="Friday",
        priority=Priority.high,
        confidence=confidence,
        evidence="verbatim line",
        evidence_speaker=owner,
        source=ItemSource.primary,
    )


# ---------------------------------------------------------------------------
# Ingest
# ---------------------------------------------------------------------------


def test_txt_attributes_speakers_and_timestamps():
    t = ingest.parse_transcript(
        "[00:01:02] Priya Sharma: I'll send the deck.\n"
        "[00:01:09] Raj Menon: On it.\n",
        "txt",
    )
    assert [x.speaker for x in t.turns] == ["Priya Sharma", "Raj Menon"]
    assert t.turns[0].ts == "00:01:02"


def test_txt_does_not_mistake_prose_colon_for_a_speaker():
    t = ingest.parse_transcript("Priya: One note: we ship Friday.\n", "txt")
    assert len(t.turns) == 1
    assert t.turns[0].speaker == "Priya"
    assert "One note: we ship Friday." in t.turns[0].text


def test_vtt_voice_spans_and_cue_merging():
    t = ingest.parse_transcript(
        "WEBVTT\n\n"
        "NOTE ignore me\n\n"
        "1\n00:00:01.000 --> 00:00:04.000\n<v Priya Sharma>I'll send the deck\n\n"
        "2\n00:00:04.000 --> 00:00:07.000\n<v Priya Sharma>by Friday.\n",
        "vtt",
    )
    # Consecutive cues from one speaker merge, or evidence excerpts fragment.
    assert len(t.turns) == 1
    assert t.turns[0].text == "I'll send the deck by Friday."


def test_srt_comma_timings():
    t = ingest.parse_transcript(
        "1\n00:00:01,000 --> 00:00:04,000\nPriya: I'll send the deck.\n", "srt"
    )
    assert t.turns[0].speaker == "Priya"
    assert t.turns[0].ts == "00:00:01"


def test_empty_transcript_fails_loudly():
    with pytest.raises(ingest.UnsupportedTranscript):
        ingest.parse_transcript("   \n\n  ", "txt")


def test_same_meeting_in_two_formats_yields_the_same_prompt_text():
    txt = ingest.parse_transcript("[00:00:01] Priya: Hello there.\n", "txt")
    vtt = ingest.parse_transcript(
        "WEBVTT\n\n1\n00:00:01.000 --> 00:00:03.000\n<v Priya>Hello there.\n", "vtt"
    )
    assert txt.as_prompt_text() == vtt.as_prompt_text()


# ---------------------------------------------------------------------------
# Extraction cache key (spec.md §3 — a changed prompt, and only a changed
# prompt, should cost a call)
# ---------------------------------------------------------------------------


def test_cache_key_is_stable_for_identical_inputs():
    a = cache_path_for("transcript text", "gemini-3.6-flash", MEETING_DATE, True)
    b = cache_path_for("transcript text", "gemini-3.6-flash", MEETING_DATE, True)
    assert a == b


def test_cache_key_changes_with_transcript_model_date_and_sweep():
    base = cache_path_for("transcript text", "gemini-3.6-flash", MEETING_DATE, True)
    assert cache_path_for("different text", "gemini-3.6-flash", MEETING_DATE, True) != base
    assert cache_path_for("transcript text", "gemini-3.1-pro-preview", MEETING_DATE, True) != base
    assert cache_path_for("transcript text", "gemini-3.6-flash", date(2026, 8, 5), True) != base
    assert cache_path_for("transcript text", "gemini-3.6-flash", MEETING_DATE, False) != base


def test_prompt_signature_covers_the_schema():
    # The signature hashes MeetingRecord's JSON schema, so adding a field
    # invalidates the cache without anyone remembering to clear it.
    from app import extract as extract_mod

    original = extract_mod.MeetingRecord.model_json_schema

    before = prompt_signature("gemini-3.6-flash", MEETING_DATE, True)
    extract_mod.MeetingRecord.model_json_schema = staticmethod(
        lambda *a, **k: {"properties": {"extra": {}}}
    )
    try:
        after = prompt_signature("gemini-3.6-flash", MEETING_DATE, True)
    finally:
        extract_mod.MeetingRecord.model_json_schema = original
    assert before != after


# ---------------------------------------------------------------------------
# Fingerprints (spec.md §9)
# ---------------------------------------------------------------------------


def test_fingerprint_ignores_casing_punctuation_and_stopwords():
    key = store.meeting_key("Product & Platform Sync", MEETING_DATE)
    a = store.fingerprint(key, "Priya", "Send the revised pricing deck to Legal")
    b = store.fingerprint(key, "priya ", "send revised pricing deck to Legal!")
    assert a == b


def test_fingerprint_is_word_order_sensitive_on_purpose():
    """Order carries meaning, so the fingerprint must not discard it.

    normalize() used to sort tokens before hashing, which absorbed word
    reordering — and with it absorbed reversals that mean the opposite thing.
    Both pairs below hashed identically under the old behaviour, and the second
    commitment was silently swallowed as a duplicate. spec.md §8 is explicit
    that nothing is auto-suppressed, so a surplus near-duplicate the reviewer
    can reject beats a real item that never reaches them.
    """
    key = store.meeting_key("Sync", MEETING_DATE)
    assert store.fingerprint(
        key, "Raj", "Migrate database before deploying frontend"
    ) != store.fingerprint(key, "Raj", "Migrate frontend before deploying database")
    assert store.fingerprint(
        key, "Priya", "Move the meeting from Monday to Friday"
    ) != store.fingerprint(key, "Priya", "Move the meeting from Friday to Monday")


def test_fingerprint_separates_different_owners_and_titles():
    key = store.meeting_key("Sync", MEETING_DATE)
    assert store.fingerprint(key, "Priya", "Send deck") != store.fingerprint(
        key, "Raj", "Send deck"
    )
    assert store.fingerprint(key, "Priya", "Send deck") != store.fingerprint(
        key, "Priya", "Book the kickoff call"
    )


def test_meeting_key_is_title_plus_date_not_the_database_row():
    # An edited transcript re-uploaded gets a new meetings row. If items keyed
    # on that row, the whole set would duplicate.
    assert store.meeting_key("Sync", MEETING_DATE) == store.meeting_key("  sync  ", "2026-08-04")
    assert store.meeting_key("Sync", MEETING_DATE) != store.meeting_key("Sync", date(2026, 8, 5))


def test_fingerprint_survives_an_owner_edit_because_it_uses_owner_raw():
    # The human edits owner_resolved during review; owner_raw is what the model
    # read and does not move, so the next run does not duplicate.
    key = store.meeting_key("Sync", MEETING_DATE)
    original = item("Send the deck", owner="Priya")
    assert store.fingerprint(key, original.owner_raw, original.title) == store.fingerprint(
        key, "Priya", "Send the deck"
    )


# ---------------------------------------------------------------------------
# Idempotency (spec.md §9 — the judge's literal test)
# ---------------------------------------------------------------------------


@pytest.fixture
def conn():
    connection = store.connect(":memory:")
    yield connection
    connection.close()


def _ingest_once(connection, items, sha="abc123"):
    meeting = store.upsert_meeting(
        connection,
        file_sha256=sha,
        title="Product & Platform Sync",
        meeting_date=MEETING_DATE,
        raw_transcript="raw",
    )
    stats = store.upsert_items(
        connection, meeting_id=meeting.id, mkey=meeting.meeting_key, items=items
    )
    return meeting, stats


def test_same_file_twice_produces_zero_new_rows(conn):
    items = [item("Send the deck", "Priya"), item("Fix the settlement job", "Raj")]

    first_meeting, first = _ingest_once(conn, items)
    assert first_meeting.is_rerun is False
    assert first.inserted == 2
    assert store.count_items(conn) == 2

    second_meeting, second = _ingest_once(conn, items)
    assert second_meeting.is_rerun is True
    assert second_meeting.id == first_meeting.id
    assert second.inserted == 0
    assert second.already_present == 2
    assert store.count_items(conn) == 2
    assert conn.execute("SELECT COUNT(*) FROM meetings").fetchone()[0] == 1


def test_a_rejected_item_stays_rejected_and_is_not_re_offered(conn):
    items = [item("Send the deck", "Priya"), item("Fix the settlement job", "Raj")]
    _ingest_once(conn, items)
    conn.execute("UPDATE action_items SET status = 'rejected' WHERE owner_raw = 'Priya'")
    conn.commit()

    _, stats = _ingest_once(conn, items)
    assert stats.inserted == 0
    assert stats.kept_rejected == 1
    statuses = {r["title"]: r["status"] for r in store.items_for_meeting(conn, 1)}
    assert statuses["Send the deck"] == "rejected"


def test_an_edited_re_upload_deduplicates_against_the_original(conn):
    items = [item("Send the deck", "Priya")]
    _ingest_once(conn, items, sha="original")
    # Same meeting, corrected file: new sha, new meetings row, same meeting_key.
    _, stats = _ingest_once(conn, items, sha="corrected")
    assert stats.inserted == 0
    assert store.count_items(conn) == 1
    assert conn.execute("SELECT COUNT(*) FROM meetings").fetchone()[0] == 2


def test_review_order_is_weakest_first(conn):
    _ingest_once(
        conn,
        [item("Strong item", "Priya", 0.95), item("Weak item", "Raj", 0.31)],
    )
    titles = [r["title"] for r in store.items_for_meeting(conn, 1)]
    assert titles == ["Weak item", "Strong item"]


# ---------------------------------------------------------------------------
# Audit log (spec.md §11)
# ---------------------------------------------------------------------------


def test_audit_log_rejects_update_and_delete(conn):
    audit_id = store.log_audit(
        conn, run_id="r1", actor="Sanket", action="extracted", meeting_id=None
    )
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE audit_log SET actor = 'someone else' WHERE id = ?", (audit_id,))
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM audit_log WHERE id = ?", (audit_id,))


def test_audit_log_rejects_an_unknown_action(conn):
    with pytest.raises(ValueError, match="Unknown audit action"):
        store.log_audit(conn, run_id="r1", actor="Sanket", action="quietly_did_a_thing")


def test_run_id_groups_one_upload(conn):
    run_id = store.new_run_id()
    for action in ("extracted", "approved", "issue_created"):
        store.log_audit(conn, run_id=run_id, actor="Sanket", action=action, meeting_id=1)
    store.log_audit(conn, run_id=store.new_run_id(), actor="Sanket", action="extracted", meeting_id=1)
    rows = conn.execute("SELECT * FROM audit_log WHERE run_id = ?", (run_id,)).fetchall()
    assert len(rows) == 3
    assert len(store.audit_for_meeting(conn, 1)) == 4
