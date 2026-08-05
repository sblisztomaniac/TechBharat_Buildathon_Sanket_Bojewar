"""Regression tests for defects found by the Phase 1 verification pass.

Each test here corresponds to a real defect that shipped and was caught by
adversarial review rather than by the happy-path suite. They exist so the same
hole cannot reopen quietly.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date

import pytest

from app import extract as extract_mod
from app import store
from eval.score import (
    MATCH_THRESHOLD,
    NEAR_MISS_FLOOR,
    ambiguous_first_names,
    match_items,
    owners_match,
)
from app.models import ExtractedItem, ItemSource, Priority

MEETING_DATE = date(2026, 8, 4)


@pytest.fixture
def conn():
    connection = store.connect(":memory:")
    yield connection
    connection.close()


# ---------------------------------------------------------------------------
# Audit log — the append-only guarantee (spec.md §11)
# ---------------------------------------------------------------------------


def test_insert_or_replace_cannot_rewrite_an_audit_row(conn):
    """SQLite's REPLACE deletes colliding rows without firing DELETE triggers
    unless recursive_triggers is on. Without that pragma the append-only claim
    has a hole that does not require dropping the trigger to exploit — and
    "no issue exists without an approval row" is exactly what a judge checks.
    """
    audit_id = store.log_audit(
        conn, run_id="r1", actor="Sanket", action="approved", meeting_id=None
    )
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute(
            """INSERT OR REPLACE INTO audit_log
                   (id, ts, run_id, actor, action, item_id, meeting_id, payload_json, evidence)
               VALUES (?, '2026-01-01T00:00:00+00:00', 'r1', 'impostor', 'approved',
                       NULL, NULL, NULL, NULL)""",
            (audit_id,),
        )
    row = conn.execute("SELECT actor FROM audit_log WHERE id = ?", (audit_id,)).fetchone()
    assert row["actor"] == "Sanket"


def test_recursive_triggers_is_enabled_on_every_connection(conn):
    assert conn.execute("PRAGMA recursive_triggers").fetchone()[0] == 1


# ---------------------------------------------------------------------------
# Column constraints (spec.md §4)
# ---------------------------------------------------------------------------


def _insert_raw(conn, *, status="pending", source="primary"):
    conn.execute(
        """INSERT INTO meetings (file_sha256, meeting_key, title, meeting_date,
                                 uploaded_at, raw_transcript)
           VALUES ('sha','key','t','2026-08-04','now','raw')"""
    )
    conn.execute(
        f"""INSERT INTO action_items
                (meeting_id, fingerprint, title, description, owner_raw, priority,
                 confidence, evidence, status, source, created_at)
            VALUES (1, 'fp-{status}-{source}', 't', 'd', 'Priya', 'high', 0.9, 'e', ?, ?, 'now')""",
        (status, source),
    )


def test_status_is_constrained_to_the_spec_values(conn):
    with pytest.raises(sqlite3.IntegrityError):
        _insert_raw(conn, status="totally_bogus_status")


def test_source_is_constrained_to_the_spec_values(conn):
    with pytest.raises(sqlite3.IntegrityError):
        _insert_raw(conn, source="bogus_source")


@pytest.mark.parametrize("status", sorted(store.VALID_STATUSES))
def test_every_spec_status_is_accepted(conn, status):
    _insert_raw(conn, status=status)


# ---------------------------------------------------------------------------
# upsert_items under a lost race (spec.md §9)
# ---------------------------------------------------------------------------


def test_a_lost_fingerprint_race_is_reported_as_already_present(conn):
    """The SELECT and the INSERT are not atomic, so a concurrent upload of the
    same corrected file can slip between them. The UNIQUE index prevents the
    duplicate; losing the race must not crash the request.
    """
    item = ExtractedItem(
        title="Send the deck",
        description="d",
        owner_raw="Priya",
        due_date_raw=None,
        priority=Priority.high,
        confidence=0.9,
        evidence="e",
        evidence_speaker="Priya",
        source=ItemSource.primary,
    )
    meeting = store.upsert_meeting(
        conn, file_sha256="a", title="Sync", meeting_date=MEETING_DATE, raw_transcript="r"
    )
    store.upsert_items(conn, meeting_id=meeting.id, mkey=meeting.meeting_key, items=[item])

    # Simulate losing the race: the row is already committed, but this writer's
    # existence check comes back empty because it ran before the other insert.
    class _RacyConn:
        """Blinds only the existence check, so the INSERT hits UNIQUE for real."""

        def __init__(self, real):
            self._real = real

        def execute(self, sql, *args):
            if sql.strip().startswith("SELECT id, status FROM action_items"):
                return _NoRow()
            return self._real.execute(sql, *args)

        def commit(self):
            return self._real.commit()

    class _NoRow:
        def fetchone(self):
            return None

    stats = store.upsert_items(
        _RacyConn(conn), meeting_id=meeting.id, mkey=meeting.meeting_key, items=[item]
    )

    assert stats.inserted == 0
    assert stats.already_present == 1
    assert store.count_items(conn) == 1


# ---------------------------------------------------------------------------
# Cache robustness (spec.md §3)
# ---------------------------------------------------------------------------


def test_a_corrupt_cache_entry_raises_a_named_error_not_a_traceback(tmp_path, monkeypatch):
    monkeypatch.setenv("CACHE_DIR", str(tmp_path))
    path = extract_mod.cache_path_for("transcript", "gemini-3.6-flash", MEETING_DATE, True)
    path.write_text("{ this is not json", encoding="utf-8")
    with pytest.raises(extract_mod.CorruptCacheError, match="could not be read"):
        extract_mod.extract_with_trace("transcript", MEETING_DATE, model="gemini-3.6-flash")


def test_a_cache_entry_missing_the_record_key_raises_too(tmp_path, monkeypatch):
    monkeypatch.setenv("CACHE_DIR", str(tmp_path))
    path = extract_mod.cache_path_for("transcript", "gemini-3.6-flash", MEETING_DATE, True)
    path.write_text(json.dumps({"model": "x"}), encoding="utf-8")
    with pytest.raises(extract_mod.CorruptCacheError):
        extract_mod.extract_with_trace("transcript", MEETING_DATE, model="gemini-3.6-flash")


def test_cache_writes_leave_no_temp_files_behind(tmp_path):
    target = tmp_path / "entry.json"
    extract_mod._write_cache_atomically(target, {"record": {}, "model": "m"})
    assert json.loads(target.read_text())["model"] == "m"
    assert list(tmp_path.glob("*.tmp")) == []


# ---------------------------------------------------------------------------
# Owner ambiguity (spec.md §6)
# ---------------------------------------------------------------------------


ROSTER_TWO_PRIYAS = [
    {"name": "Priya Sharma", "aliases": ["Priya"]},
    {"name": "Priya Nair", "aliases": []},
    {"name": "Raj Menon", "aliases": ["Raj"]},
]


def test_ambiguous_first_names_are_detected():
    assert ambiguous_first_names(ROSTER_TWO_PRIYAS) == frozenset({"priya"})
    assert ambiguous_first_names(None) == frozenset()


def test_a_bare_first_name_shared_by_two_people_is_not_a_match():
    """spec.md §6 permits first-name matching only when unambiguous.

    Without this the eval would score "Priya" as correctly attributed in a
    meeting with two of them, silently inflating a graded metric.
    """
    ambiguous = ambiguous_first_names(ROSTER_TWO_PRIYAS)
    assert owners_match("Priya Sharma", "Priya", ambiguous) is False
    assert owners_match("Priya Sharma", "Priya Sharma", ambiguous) is True
    # An unambiguous first name still matches.
    assert owners_match("Raj Menon", "Raj", ambiguous) is True


def test_a_bare_first_name_matches_when_the_roster_is_unambiguous():
    roster = [{"name": "Priya Sharma", "aliases": ["Priya"]}, {"name": "Raj Menon"}]
    assert owners_match("Priya Sharma", "Priya", ambiguous_first_names(roster)) is True


# ---------------------------------------------------------------------------
# NEAR MISS list (spec.md §12)
# ---------------------------------------------------------------------------


def _item(title: str, owner: str = "Priya") -> ExtractedItem:
    return ExtractedItem(
        title=title,
        description="d",
        owner_raw=owner,
        due_date_raw=None,
        priority=Priority.medium,
        confidence=0.8,
        evidence="e",
        evidence_speaker=None,
        source=ItemSource.primary,
    )


def test_near_miss_is_reported_even_when_the_gold_item_matched_something_else():
    """§12: "anything scoring 0.3–0.5 prints to a NEAR MISS list."

    The greedy assignment used to consume a near-miss pair before recording it,
    so the pair that explains an invented item — the one most worth eyeballing
    during tuning — was exactly the one that disappeared.
    """
    gold = [{"title": "alpha bravo charlie delta echo", "owner": "Priya", "due_date": None}]
    got = [
        _item("alpha bravo charlie delta"),               # j=0.80 — claims the gold item
        _item("alpha bravo charlie foxtrot golf"),        # j=0.43 — in the near-miss band
    ]
    result = match_items(gold, got)
    assert len(result.matched) == 1
    assert result.invented == [1]
    assert any(p.got_index == 1 for p in result.near_misses), (
        "the near miss explaining the invented item was dropped"
    )
    for pair in result.near_misses:
        assert NEAR_MISS_FLOOR <= pair.score < MATCH_THRESHOLD


def test_near_misses_never_count_as_matches():
    gold = [{"title": "alpha bravo charlie delta", "owner": "Priya", "due_date": None}]
    got = [_item("alpha bravo yankee zulu")]
    result = match_items(gold, got)
    assert result.matched == []
    assert result.missed_gold == [0]
    assert result.invented == [0]
    assert len(result.near_misses) == 1
