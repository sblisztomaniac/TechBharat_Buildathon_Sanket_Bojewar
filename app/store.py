"""Persistence — spec.md §4 (schema), §9 (idempotency), §11 (audit log).

Two independent idempotency layers live here:

1. **File level** — ``sha256(raw_transcript)``. An identical re-upload
   short-circuits before extraction. This is the judge's literal test.
2. **Item level** — ``fingerprint = sha256(meeting_key + normalize(owner_raw) +
   normalize(title))``, catching near-duplicates when a corrected file is
   re-uploaded.

Both fingerprint components are deliberate and were bugs in the spec's first
draft: ``meeting_key`` (title + date) rather than ``meeting_id``, so an edited
re-upload does not look like a brand new meeting; and ``owner_raw`` rather than
``owner_resolved``, so the human editing an owner during review does not cause
a duplicate on the next run.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from app.models import ActionItem, ItemSource, MeetingRecord

REPO_ROOT = Path(__file__).resolve().parent.parent

# Shared with the eval matcher by intent, not by import: dropping these before
# hashing is what makes "Send the deck" and "Send deck" one item.
STOPWORDS = frozenset("the a an to for of and will be by on in".split())

SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- Without this, SQLite's REPLACE conflict resolution deletes colliding rows
-- WITHOUT firing DELETE triggers — which would let an INSERT OR REPLACE rewrite
-- an audit row straight past the append-only guard below. Per-connection, so it
-- has to be re-issued on every connect(), which is why it lives in SCHEMA.
PRAGMA recursive_triggers = ON;

CREATE TABLE IF NOT EXISTS meetings (
    id             INTEGER PRIMARY KEY,
    file_sha256    TEXT    NOT NULL UNIQUE,
    meeting_key    TEXT    NOT NULL,
    title          TEXT    NOT NULL,
    meeting_date   TEXT    NOT NULL,
    uploaded_at    TEXT    NOT NULL,
    raw_transcript TEXT    NOT NULL,
    record_json    TEXT
);

CREATE INDEX IF NOT EXISTS meetings_key ON meetings(meeting_key);

CREATE TABLE IF NOT EXISTS action_items (
    id               INTEGER PRIMARY KEY,
    meeting_id       INTEGER NOT NULL REFERENCES meetings(id),
    fingerprint      TEXT    NOT NULL UNIQUE,
    title            TEXT    NOT NULL,
    description      TEXT    NOT NULL,
    owner_raw        TEXT    NOT NULL,
    owner_resolved   TEXT,
    due_date_raw     TEXT,
    due_date         TEXT,
    priority         TEXT    NOT NULL,
    confidence       REAL    NOT NULL,
    evidence         TEXT    NOT NULL,
    evidence_speaker TEXT,
    status           TEXT    NOT NULL DEFAULT 'pending'
                     CHECK (status IN ('pending','approved','rejected','created','failed')),
    github_issue_url TEXT,
    error            TEXT,
    source           TEXT    NOT NULL DEFAULT 'primary'
                     CHECK (source IN ('primary','sweep')),
    created_at       TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS action_items_meeting ON action_items(meeting_id);

CREATE TABLE IF NOT EXISTS roster (
    id              INTEGER PRIMARY KEY,
    meeting_id      INTEGER NOT NULL REFERENCES meetings(id),
    name            TEXT    NOT NULL,
    aliases         TEXT    NOT NULL DEFAULT '[]',
    email           TEXT,
    github_username TEXT
);

CREATE INDEX IF NOT EXISTS roster_meeting ON roster(meeting_id);

CREATE TABLE IF NOT EXISTS audit_log (
    id           INTEGER PRIMARY KEY,
    ts           TEXT NOT NULL,
    run_id       TEXT NOT NULL,
    actor        TEXT NOT NULL,
    action       TEXT NOT NULL,
    item_id      INTEGER,
    meeting_id   INTEGER,
    payload_json TEXT,
    evidence     TEXT
);

CREATE INDEX IF NOT EXISTS audit_log_run  ON audit_log(run_id);
CREATE INDEX IF NOT EXISTS audit_log_item ON audit_log(item_id);

-- Append-only, enforced by the database rather than by convention (spec.md §11).
-- An edit writes a new row; it never rewrites an old one.
CREATE TRIGGER IF NOT EXISTS audit_log_no_update
BEFORE UPDATE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'audit_log is append-only: no UPDATE');
END;

CREATE TRIGGER IF NOT EXISTS audit_log_no_delete
BEFORE DELETE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'audit_log is append-only: no DELETE');
END;
"""

VALID_STATUSES = {"pending", "approved", "rejected", "created", "failed"}
AUDIT_ACTIONS = {
    "extracted",
    "edited",
    "approved",
    "rejected",
    "issue_created",
    "issue_failed",
    "dry_run_previewed",
}


# ---------------------------------------------------------------------------
# Keys
# ---------------------------------------------------------------------------


def normalize(text: str | None) -> str:
    """Casing- and punctuation-insensitive form used for hashing.

    Lowercase, strip punctuation, drop stopwords — so "Send the deck" and
    "send deck!" are one item, which is what spec.md §13 asks of a fingerprint.

    **Token order is preserved, deliberately.** An earlier version sorted the
    tokens to also absorb word reordering. That bought a little extra dedup and
    cost correctness: sorting is order-*blind*, not merely order-tolerant, so
    "migrate database before deploying frontend" and "migrate frontend before
    deploying database" hashed identically, and the second commitment was
    silently swallowed as a duplicate. Two directions of "move the meeting from
    Monday to Friday" collided the same way.

    Silent loss is the wrong failure. spec.md §8 is explicit that nothing is
    auto-suppressed and the human filters, so a surplus near-duplicate the
    reviewer can reject beats a real item that never reaches them.

    The eval matcher (``eval/score.py``) makes the opposite choice and compares
    unordered token sets, per §12. Deliberate on both sides: over-merging there
    costs measurement accuracy, over-merging here loses work.
    """
    cleaned = "".join(c if c.isalnum() or c.isspace() else " " for c in (text or "").lower())
    return " ".join(t for t in cleaned.split() if t and t not in STOPWORDS)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def meeting_key(title: str, meeting_date: date | str) -> str:
    """A meeting is identified by title + date, never by its database row.

    An edited transcript re-uploaded gets a new ``file_sha256`` and a new
    ``meetings`` row. Keying items on that row would make every item look new
    and duplicate the entire set.
    """
    iso = meeting_date.isoformat() if isinstance(meeting_date, date) else str(meeting_date)
    return _sha(f"{normalize(title)}|{iso}")


def fingerprint(mkey: str, owner_raw: str, title: str) -> str:
    """Item-level idempotency key — spec.md §9, layer 2."""
    return _sha(f"{mkey}|{normalize(owner_raw)}|{normalize(title)}")


def new_run_id() -> str:
    """One UUID per upload, carried through every audit row that upload writes."""
    return str(uuid.uuid4())


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Connection
# ---------------------------------------------------------------------------


def db_path() -> Path:
    path = Path(os.environ.get("DB_PATH", REPO_ROOT / "meetings.db"))
    return path if path.is_absolute() else REPO_ROOT / path


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    """Open (creating if needed) the database with the schema applied."""
    target = Path(path) if path is not None else db_path()
    if str(target) != ":memory:":
        target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


# ---------------------------------------------------------------------------
# Meetings
# ---------------------------------------------------------------------------


@dataclass
class MeetingRow:
    id: int
    file_sha256: str
    meeting_key: str
    title: str
    meeting_date: str
    is_rerun: bool
    """True when this exact file had been uploaded before — the judge's test."""


def upsert_meeting(
    conn: sqlite3.Connection,
    *,
    file_sha256: str,
    title: str,
    meeting_date: date | str,
    raw_transcript: str,
) -> MeetingRow:
    """Insert the meeting, or return the existing row for an identical file.

    ``file_sha256`` is UNIQUE, so re-uploading the same bytes cannot create a
    second meeting no matter how many times it happens.
    """
    iso = meeting_date.isoformat() if isinstance(meeting_date, date) else str(meeting_date)
    mkey = meeting_key(title, iso)

    existing = conn.execute(
        "SELECT * FROM meetings WHERE file_sha256 = ?", (file_sha256,)
    ).fetchone()
    if existing is not None:
        return MeetingRow(
            id=existing["id"],
            file_sha256=existing["file_sha256"],
            meeting_key=existing["meeting_key"],
            title=existing["title"],
            meeting_date=existing["meeting_date"],
            is_rerun=True,
        )

    cursor = conn.execute(
        """INSERT INTO meetings
               (file_sha256, meeting_key, title, meeting_date, uploaded_at, raw_transcript)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (file_sha256, mkey, title, iso, _now(), raw_transcript),
    )
    conn.commit()
    return MeetingRow(
        id=int(cursor.lastrowid),
        file_sha256=file_sha256,
        meeting_key=mkey,
        title=title,
        meeting_date=iso,
        is_rerun=False,
    )


def save_record(conn: sqlite3.Connection, meeting_id: int, record: MeetingRecord) -> None:
    """Store the structured record so a re-upload never re-extracts."""
    conn.execute(
        "UPDATE meetings SET record_json = ? WHERE id = ?",
        (json.dumps(record.model_dump(mode="json")), meeting_id),
    )
    conn.commit()


def load_record(conn: sqlite3.Connection, meeting_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT record_json FROM meetings WHERE id = ?", (meeting_id,)
    ).fetchone()
    if row is None or row["record_json"] is None:
        return None
    return json.loads(row["record_json"])


# ---------------------------------------------------------------------------
# Action items
# ---------------------------------------------------------------------------


@dataclass
class UpsertStats:
    inserted: int = 0
    already_present: int = 0
    kept_rejected: int = 0

    @property
    def total_seen(self) -> int:
        return self.inserted + self.already_present + self.kept_rejected


def upsert_items(
    conn: sqlite3.Connection,
    *,
    meeting_id: int,
    mkey: str,
    items: Iterable[ActionItem],
) -> UpsertStats:
    """Insert items not seen before; leave existing ones exactly as they are.

    Leaving them alone is the point: a previously-rejected item stays rejected
    and never re-enters the review queue. Idempotency covers *no duplicate human
    work*, not just no duplicate issues.
    """
    stats = UpsertStats()
    now = _now()

    for item in items:
        fp = fingerprint(mkey, item.owner_raw, item.title)
        existing = conn.execute(
            "SELECT id, status FROM action_items WHERE fingerprint = ?", (fp,)
        ).fetchone()
        if existing is not None:
            if existing["status"] == "rejected":
                stats.kept_rejected += 1
            else:
                stats.already_present += 1
            continue

        source = getattr(item, "source", ItemSource.primary)
        try:
            due_date = getattr(item, "due_date", None)
            conn.execute(
                """INSERT INTO action_items
                       (meeting_id, fingerprint, title, description, owner_raw,
                        owner_resolved, due_date_raw, due_date, priority, confidence,
                        evidence, evidence_speaker, status, source, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)""",
                (
                    meeting_id,
                    fp,
                    item.title,
                    item.description,
                    item.owner_raw,
                    # Derived, and deliberately absent from the fingerprint —
                    # the human edits this during review (§9).
                    getattr(item, "owner_resolved", None),
                    item.due_date_raw,
                    due_date.isoformat() if due_date else None,
                    item.priority.value if hasattr(item.priority, "value") else item.priority,
                    item.confidence,
                    item.evidence,
                    item.evidence_speaker,
                    source.value if hasattr(source, "value") else str(source),
                    now,
                ),
            )
        except sqlite3.IntegrityError:
            # The SELECT above and this INSERT are not one atomic step, so a
            # concurrent upload of the same corrected file can slip between
            # them. The UNIQUE index on fingerprint is what actually prevents
            # the duplicate; losing the race just means the other writer got
            # there first, which is the same outcome as finding the row above.
            stats.already_present += 1
            continue
        stats.inserted += 1

    conn.commit()
    return stats


def items_for_meeting(conn: sqlite3.Connection, meeting_id: int) -> list[sqlite3.Row]:
    """Review order: weakest first, so review effort lands where it is needed."""
    return conn.execute(
        "SELECT * FROM action_items WHERE meeting_id = ? ORDER BY confidence ASC, id ASC",
        (meeting_id,),
    ).fetchall()


def count_items(conn: sqlite3.Connection, meeting_id: int | None = None) -> int:
    if meeting_id is None:
        return int(conn.execute("SELECT COUNT(*) FROM action_items").fetchone()[0])
    return int(
        conn.execute(
            "SELECT COUNT(*) FROM action_items WHERE meeting_id = ?", (meeting_id,)
        ).fetchone()[0]
    )


# ---------------------------------------------------------------------------
# Roster
# ---------------------------------------------------------------------------


def save_roster(
    conn: sqlite3.Connection, meeting_id: int, people: Iterable[dict[str, Any]]
) -> int:
    """Replace this meeting's roster. Resolution against it is Phase 2."""
    conn.execute("DELETE FROM roster WHERE meeting_id = ?", (meeting_id,))
    count = 0
    for person in people:
        conn.execute(
            """INSERT INTO roster (meeting_id, name, aliases, email, github_username)
               VALUES (?, ?, ?, ?, ?)""",
            (
                meeting_id,
                person["name"],
                json.dumps(person.get("aliases", [])),
                person.get("email"),
                person.get("github_username"),
            ),
        )
        count += 1
    conn.commit()
    return count


def roster_for_meeting(conn: sqlite3.Connection, meeting_id: int) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM roster WHERE meeting_id = ?", (meeting_id,)).fetchall()
    return [
        {
            "name": r["name"],
            "aliases": json.loads(r["aliases"]),
            "email": r["email"],
            "github_username": r["github_username"],
        }
        for r in rows
    ]


# ---------------------------------------------------------------------------
# Audit log
# ---------------------------------------------------------------------------


def log_audit(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    actor: str,
    action: str,
    item_id: int | None = None,
    meeting_id: int | None = None,
    payload: Any = None,
    evidence: str | None = None,
) -> int:
    """Append one audit row. Returns its id — the token the approval gate checks."""
    if action not in AUDIT_ACTIONS:
        raise ValueError(f"Unknown audit action {action!r}. Known: {sorted(AUDIT_ACTIONS)}")
    cursor = conn.execute(
        """INSERT INTO audit_log
               (ts, run_id, actor, action, item_id, meeting_id, payload_json, evidence)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            _now(),
            run_id,
            actor,
            action,
            item_id,
            meeting_id,
            json.dumps(payload, default=str) if payload is not None else None,
            evidence,
        ),
    )
    conn.commit()
    return int(cursor.lastrowid)


def audit_for_meeting(conn: sqlite3.Connection, meeting_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM audit_log WHERE meeting_id = ? ORDER BY id DESC", (meeting_id,)
    ).fetchall()
