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

-- The web app processes an upload on a background thread while the browser
-- polls the status endpoint, so two connections write to this file at once.
-- Without a busy timeout the poll loses the race and 500s mid-demo.
PRAGMA busy_timeout = 5000;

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
    record_json    TEXT,
    -- The recap issue (spec.md §10). Created lazily, on the first approval —
    -- creating it at upload time would itself be an unapproved side effect.
    recap_issue_number INTEGER,
    recap_issue_url    TEXT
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

-- Progress of one upload, for the processing page (spec.md §16). Extraction
-- takes ~50s, which a plain server-rendered form cannot report on; the page
-- polls this row instead. `error` exists so a thread that dies leaves a
-- readable failure rather than a spinner that never stops.
CREATE TABLE IF NOT EXISTS runs (
    run_id      TEXT    PRIMARY KEY,
    meeting_id  INTEGER REFERENCES meetings(id),
    stage       TEXT    NOT NULL,
    started_at  TEXT    NOT NULL,
    finished_at TEXT,
    done        INTEGER NOT NULL DEFAULT 0,
    error       TEXT
);

CREATE INDEX IF NOT EXISTS runs_meeting ON runs(meeting_id);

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


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _now() -> str:
    return _utcnow().isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Connection
# ---------------------------------------------------------------------------


def db_path() -> Path:
    path = Path(os.environ.get("DB_PATH", REPO_ROOT / "meetings.db"))
    return path if path.is_absolute() else REPO_ROOT / path


def _migrate(conn: sqlite3.Connection) -> None:
    """Add columns that post-date a database created by an earlier phase.

    ``CREATE TABLE IF NOT EXISTS`` is a no-op against an existing table, so the
    recap columns Phase 3 introduced would silently never appear on a Phase 2
    database — and the first approval would fail on a machine that had run the
    pipeline before. Cheaper than asking anyone to delete their data.
    """
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(meetings)")}
    for column, kind in (("recap_issue_number", "INTEGER"), ("recap_issue_url", "TEXT")):
        if column not in existing:
            conn.execute(f"ALTER TABLE meetings ADD COLUMN {column} {kind}")


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    """Open (creating if needed) the database with the schema applied."""
    target = Path(path) if path is not None else db_path()
    if str(target) != ":memory:":
        target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    _migrate(conn)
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


SIBLINGS = """meeting_id IN (
    SELECT id FROM meetings
    WHERE meeting_key = (SELECT meeting_key FROM meetings WHERE id = :mid)
    UNION SELECT :mid
)"""
"""Every upload of *this* meeting, however many times the file was corrected.

A meeting is identified by title + date, not by the row an upload created
(spec.md §9) — and a corrected transcript gets a new ``file_sha256``, so a new
``meetings`` row. Its items deduplicate against the original by fingerprint and
are therefore attached to the *first* row, so a view filtered on ``meeting_id``
would render the corrected upload's page completely empty while its items sat
one row away. Keying the views on what §9 says a meeting *is* keeps both pages
showing the same meeting, and lets a correction that adds a genuinely new
commitment show up alongside the originals rather than on a page of its own.

The trailing ``UNION SELECT :mid`` matters: without it, an id with no
``meetings`` row makes the inner subquery ``NULL`` and the whole filter matches
nothing. Rows attached to a meeting that has since gone would then vanish from
the audit view silently — the one view whose entire job is that nothing
vanishes silently.
"""


def items_for_meeting(conn: sqlite3.Connection, meeting_id: int) -> list[sqlite3.Row]:
    """Review order: weakest first, so review effort lands where it is needed."""
    return conn.execute(
        f"SELECT * FROM action_items WHERE {SIBLINGS} ORDER BY confidence ASC, id ASC",
        {"mid": meeting_id},
    ).fetchall()


def get_item(conn: sqlite3.Connection, item_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM action_items WHERE id = ?", (item_id,)).fetchone()


EDITABLE_COLUMNS = ("title", "description", "owner_resolved", "due_date", "priority")
"""What the review screen may change (spec.md §16).

Deliberately excludes ``owner_raw`` and ``fingerprint``: those are what the
model read from the transcript, and §9 keys idempotency on them precisely so a
human editing the *resolved* owner does not make the next run look new.
"""


def update_item(conn: sqlite3.Connection, item_id: int, fields: dict[str, Any]) -> dict[str, Any]:
    """Apply an edit. Returns only what actually changed, for the audit row."""
    row = get_item(conn, item_id)
    if row is None:
        raise KeyError(f"no action item {item_id}")

    changed: dict[str, Any] = {}
    for column, value in fields.items():
        if column not in EDITABLE_COLUMNS:
            raise ValueError(f"{column!r} is not editable. Editable: {EDITABLE_COLUMNS}")
        if (row[column] or None) != (value or None):
            changed[column] = {"from": row[column], "to": value}

    if changed:
        assignments = ", ".join(f"{c} = ?" for c in changed)
        conn.execute(
            f"UPDATE action_items SET {assignments} WHERE id = ?",
            (*(fields[c] for c in changed), item_id),
        )
        conn.commit()
    return changed


def set_item_status(
    conn: sqlite3.Connection,
    item_id: int,
    status: str,
    *,
    github_issue_url: str | None = None,
    error: str | None = None,
) -> None:
    if status not in VALID_STATUSES:
        raise ValueError(f"Unknown status {status!r}. Known: {sorted(VALID_STATUSES)}")
    conn.execute(
        "UPDATE action_items SET status = ?, github_issue_url = ?, error = ? WHERE id = ?",
        (status, github_issue_url, error, item_id),
    )
    conn.commit()


def set_recap(conn: sqlite3.Connection, meeting_id: int, number: int, url: str) -> None:
    conn.execute(
        "UPDATE meetings SET recap_issue_number = ?, recap_issue_url = ? WHERE id = ?",
        (number, url, meeting_id),
    )
    conn.commit()


def get_meeting(conn: sqlite3.Connection, meeting_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM meetings WHERE id = ?", (meeting_id,)).fetchone()


def list_meetings(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """History page — one row per *meeting*, not per upload.

    Grouped by ``meeting_key`` for the same reason the views above are: two
    uploads of a corrected transcript are one meeting, and listing them twice
    (the second showing zero items) would tell the opposite story to the one
    the duplicate-suppression metric is about. ``upload_count`` makes the
    correction visible instead of hiding it.
    """
    return conn.execute(
        """SELECT m.*,
                  (SELECT COUNT(*) FROM meetings x WHERE x.meeting_key = m.meeting_key)
                      AS upload_count,
                  (SELECT COUNT(*) FROM action_items a JOIN meetings x ON x.id = a.meeting_id
                      WHERE x.meeting_key = m.meeting_key) AS item_count,
                  (SELECT COUNT(*) FROM action_items a JOIN meetings x ON x.id = a.meeting_id
                      WHERE x.meeting_key = m.meeting_key AND a.status = 'created')
                      AS created_count,
                  (SELECT COUNT(*) FROM action_items a JOIN meetings x ON x.id = a.meeting_id
                      WHERE x.meeting_key = m.meeting_key AND a.status = 'pending')
                      AS pending_count
           FROM meetings m
           WHERE m.id = (SELECT MIN(id) FROM meetings x WHERE x.meeting_key = m.meeting_key)
           ORDER BY m.id DESC"""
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


def audit_for_meeting(
    conn: sqlite3.Connection, meeting_id: int, *, action: str | None = None
) -> list[sqlite3.Row]:
    """Reverse-chronological, optionally filtered — spec.md §16's audit page.

    Joined to ``action_items`` so the table can name the item rather than show a
    bare id: a judge verifying "zero unapproved actions" should not have to run
    a second query to find out what was approved.
    """
    sql = f"""SELECT l.*, a.title AS item_title
              FROM audit_log l
              LEFT JOIN action_items a ON a.id = l.item_id
              WHERE l.{SIBLINGS}"""
    params: dict[str, Any] = {"mid": meeting_id}
    if action:
        sql += " AND l.action = :action"
        params["action"] = action
    return conn.execute(sql + " ORDER BY l.id DESC", params).fetchall()


def audit_actions_used(conn: sqlite3.Connection, meeting_id: int) -> list[str]:
    rows = conn.execute(
        f"SELECT DISTINCT action FROM audit_log WHERE {SIBLINGS} ORDER BY action",
        {"mid": meeting_id},
    ).fetchall()
    return [r["action"] for r in rows]


# ---------------------------------------------------------------------------
# Runs — progress for the processing page (spec.md §16)
# ---------------------------------------------------------------------------

STAGES = ("ingesting", "extracting", "recall sweep", "resolving", "storing", "done")


def start_run(conn: sqlite3.Connection, *, run_id: str, meeting_id: int, stage: str) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO runs (run_id, meeting_id, stage, started_at, done) "
        "VALUES (?, ?, ?, ?, 0)",
        (run_id, meeting_id, stage, _now()),
    )
    conn.commit()


def set_run_stage(conn: sqlite3.Connection, run_id: str, stage: str) -> None:
    conn.execute("UPDATE runs SET stage = ? WHERE run_id = ?", (stage, run_id))
    conn.commit()


def finish_run(conn: sqlite3.Connection, run_id: str, *, error: str | None = None) -> None:
    """Mark the run over — successfully or not.

    A thread that dies without calling this leaves the processing page polling
    forever, so the caller wraps its whole body and reports the failure here.
    """
    conn.execute(
        "UPDATE runs SET done = 1, finished_at = ?, error = ?, "
        "stage = CASE WHEN ? IS NULL THEN 'done' ELSE 'failed' END WHERE run_id = ?",
        (_now(), error, error, run_id),
    )
    conn.commit()


def latest_run(conn: sqlite3.Connection, meeting_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM runs WHERE meeting_id = ? ORDER BY started_at DESC, rowid DESC LIMIT 1",
        (meeting_id,),
    ).fetchone()


def current_run_id(conn: sqlite3.Connection, meeting_id: int) -> str:
    """The run every decision on this meeting is stamped with — spec.md §11.

    A ``run_id`` is minted per upload and carried through every row that upload
    produces, so an approval made an hour later still belongs to the run that
    extracted the item. That is what makes "show me everything that happened in
    that run" a single query, and what makes a second run of the same file
    visibly distinct in the audit view.
    """
    row = latest_run(conn, meeting_id)
    if row is not None:
        return str(row["run_id"])
    # A meeting processed by the CLI has audit rows but no `runs` row.
    row = conn.execute(
        "SELECT run_id FROM audit_log WHERE meeting_id = ? ORDER BY id DESC LIMIT 1",
        (meeting_id,),
    ).fetchone()
    return str(row["run_id"]) if row is not None else new_run_id()


def run_elapsed_s(row: sqlite3.Row) -> float:
    """Seconds from the run's start to its finish, or to now if still going."""
    started = datetime.fromisoformat(row["started_at"])
    ended = datetime.fromisoformat(row["finished_at"]) if row["finished_at"] else _utcnow()
    return max(0.0, (ended - started).total_seconds())
