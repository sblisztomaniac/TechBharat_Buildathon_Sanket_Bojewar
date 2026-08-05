"""Ingest → extract → store, wired together. spec.md §5.

Phase 1 stops here: owner and date resolution (``resolve.py``) is Phase 2, and
nothing in this file talks to GitHub. What it does provide is the runnable form
of the Phase 1 claim — the same file ingested twice produces zero new rows.

    python -m app.pipeline eval/gold/transcript.txt --title "Product & Platform Sync"
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from app import extract as extract_mod
from app import ingest, store
from app.models import ExtractedRecord

REPO_ROOT = Path(__file__).resolve().parent.parent


@dataclass
class RunResult:
    run_id: str
    meeting_id: int
    is_rerun: bool
    record: ExtractedRecord
    stats: store.UpsertStats
    elapsed_s: float
    cached: bool
    model: str
    skipped_extraction: bool


def run(
    transcript_path: str | Path,
    *,
    title: str | None = None,
    meeting_date: date | None = None,
    roster_path: str | Path | None = None,
    db: str | Path | None = None,
    actor: str = "system",
    model: str | None = None,
    sweep: bool = True,
) -> RunResult:
    """Process one transcript into the database.

    Two short-circuits, in order of cost. A file whose sha256 is already in
    ``meetings`` *and* already has a stored record skips extraction entirely —
    that is idempotency layer 1, and it is what the judge tests by uploading the
    same file twice. A file that is new but whose items were seen under the same
    meeting key is caught by layer 2, in ``upsert_items``.
    """
    transcript_path = Path(transcript_path)
    transcript = ingest.load_transcript(transcript_path)

    if meeting_date is None:
        mtime = datetime.fromtimestamp(transcript_path.stat().st_mtime)
        meeting_date = mtime.date()
    if title is None:
        title = transcript_path.stem.replace("_", " ").replace("-", " ").strip()

    conn = store.connect(db)
    try:
        return _run_within(
            conn,
            transcript=transcript,
            transcript_path=transcript_path,
            title=title,
            meeting_date=meeting_date,
            roster_path=roster_path,
            actor=actor,
            model=model,
            sweep=sweep,
        )
    finally:
        # An extraction failure or a lost fingerprint race must not leak the
        # connection — Phase 3 runs this inside a long-lived FastAPI process.
        conn.close()


def _run_within(
    conn,
    *,
    transcript,
    transcript_path: Path,
    title: str,
    meeting_date: date,
    roster_path: str | Path | None,
    actor: str,
    model: str | None,
    sweep: bool,
) -> RunResult:
    run_id = store.new_run_id()

    meeting = store.upsert_meeting(
        conn,
        file_sha256=transcript.sha256,
        title=title,
        meeting_date=meeting_date,
        raw_transcript=transcript.raw,
    )

    if roster_path is not None:
        people = json.loads(Path(roster_path).read_text(encoding="utf-8"))
        store.save_roster(conn, meeting.id, people)

    stored = store.load_record(conn, meeting.id) if meeting.is_rerun else None
    if stored is not None:
        record = ExtractedRecord.model_validate(stored)
        trace_model = model or "(stored)"
        elapsed, cached, skipped = 0.0, True, True
    else:
        trace = extract_mod.extract_with_trace(
            transcript.as_prompt_text(), meeting_date, model=model, sweep=sweep
        )
        record = trace.record
        trace_model, elapsed, cached, skipped = trace.model, trace.elapsed_s, trace.cached, False
        store.save_record(conn, meeting.id, record)

    stats = store.upsert_items(
        conn, meeting_id=meeting.id, mkey=meeting.meeting_key, items=record.action_items
    )

    store.log_audit(
        conn,
        run_id=run_id,
        actor=actor,
        action="extracted",
        meeting_id=meeting.id,
        payload={
            "transcript": transcript_path.name,
            "file_sha256": transcript.sha256,
            "is_rerun": meeting.is_rerun,
            "skipped_extraction": skipped,
            "model": trace_model,
            "items_extracted": len(record.action_items),
            "items_inserted": stats.inserted,
            "items_already_present": stats.already_present,
            "items_kept_rejected": stats.kept_rejected,
        },
        evidence=f"{len(transcript.turns)} turns, {transcript.word_count} words",
    )

    return RunResult(
        run_id=run_id,
        meeting_id=meeting.id,
        is_rerun=meeting.is_rerun,
        record=record,
        stats=stats,
        elapsed_s=elapsed,
        cached=cached,
        model=trace_model,
        skipped_extraction=skipped,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("transcript", type=Path)
    parser.add_argument("--title")
    parser.add_argument("--meeting-date", help="YYYY-MM-DD (default: file mtime)")
    parser.add_argument("--roster", type=Path)
    parser.add_argument("--db", type=Path, help="Override DB_PATH")
    parser.add_argument("--actor", default="cli")
    parser.add_argument("--model")
    parser.add_argument("--no-sweep", action="store_true")
    args = parser.parse_args(argv)

    result = run(
        args.transcript,
        title=args.title,
        meeting_date=date.fromisoformat(args.meeting_date) if args.meeting_date else None,
        roster_path=args.roster,
        db=args.db,
        actor=args.actor,
        model=args.model,
        sweep=not args.no_sweep,
    )

    print(f"run_id     {result.run_id}")
    print(f"meeting    #{result.meeting_id}  {'RE-RUN' if result.is_rerun else 'new'}")
    print(
        f"extraction {'skipped (stored record)' if result.skipped_extraction else result.model}"
        f"{'' if result.skipped_extraction else (' [cached]' if result.cached else f' [live, {result.elapsed_s:.1f}s]')}"
    )
    print(f"items      {len(result.record.action_items)} extracted")
    print(
        f"           {result.stats.inserted} inserted · "
        f"{result.stats.already_present} already present · "
        f"{result.stats.kept_rejected} kept rejected"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
