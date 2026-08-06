"""The eval harness — spec.md §12. Built before the features it grades.

Runs the extraction pipeline over the gold transcript and prints the scored
metrics with PASS/FAIL, plus the matched / missed / invented lists that tell you
*why* a number moved.

    python eval/score.py

Matching is deterministic on purpose. A semantic matcher would mean a 3-point
move might be the matcher rather than the prompt, which poisons the tuning loop
the whole plan rests on.

Two matcher constants are frozen after day-one calibration. If either moves, the
README records the before and after — changing a threshold mid-tuning changes
the score without changing the system.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from app import extract as extract_mod  # noqa: E402
from app import ingest  # noqa: E402
from app.models import ActionItem  # noqa: E402
from app.resolve import UNRESOLVED, Roster, resolve_record  # noqa: E402
from eval.load_gold import load_gold  # noqa: E402

# --------------------------------------------------------------------------
# Frozen matcher constants (spec.md §12)
# --------------------------------------------------------------------------

MATCH_THRESHOLD = 0.5
"""Jaccard on normalized title tokens at or above which a pair counts as matched."""

NEAR_MISS_FLOOR = 0.3
"""Below MATCH_THRESHOLD but at or above this prints to NEAR MISS. Counts as unmatched."""

STOPWORDS = frozenset("the a an to for of and will be by on in".split())

# --------------------------------------------------------------------------
# Scored targets (brief.md §B.3)
# --------------------------------------------------------------------------

TARGET_RECALL = 0.80
TARGET_PRECISION = 0.75
TARGET_OWNER_ACC = 0.85
TARGET_DATE_RES = 0.90
TARGET_LATENCY_S = 180.0


# --------------------------------------------------------------------------
# Normalisation
# --------------------------------------------------------------------------

_PUNCT = re.compile(r"[^\w\s]")
_WS = re.compile(r"\s+")


def title_tokens(title: str) -> frozenset[str]:
    """Lowercase, strip punctuation, drop stopwords, return the token set.

    A *set*, so word order is discarded — that is what spec.md §12 specifies,
    and it is what keeps the tuning signal stable when the model rephrases a
    title harmlessly.

    Note this is the opposite choice from ``store.normalize``, which preserves
    token order when building the §9 fingerprint. Not an inconsistency: an
    over-merging matcher costs a little measurement accuracy, whereas an
    over-merging fingerprint silently discards a real action item. See §12.
    """
    cleaned = _PUNCT.sub(" ", title.lower())
    return frozenset(t for t in _WS.split(cleaned) if t and t not in STOPWORDS)


def jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    if not a and not b:
        return 0.0
    union = a | b
    return len(a & b) / len(union) if union else 0.0


def normalize_owner(owner: str | None) -> str:
    """Canonical form for owner comparison.

    Emails compare exactly (lowercased); names compare on lowercased alphabetic
    tokens with punctuation and titles stripped.
    """
    if owner is None:
        return ""
    text = owner.strip().lower()
    if "@" in text:
        return text
    text = _PUNCT.sub(" ", text)
    return _WS.sub(" ", text).strip()


def ambiguous_first_names(roster: list[dict[str, Any]] | None) -> frozenset[str]:
    """First names shared by two or more people on the roster.

    spec.md §6 allows first-name matching *"only if unambiguous within the
    roster."* Without the roster there is nothing to check against, so a bare
    "Priya" would be scored correct even in a meeting with two of them —
    silently inflating owner accuracy, which is a graded metric.
    """
    if not roster:
        return frozenset()
    counts: dict[str, int] = {}
    for person in roster:
        names = [person.get("name", "")] + list(person.get("aliases", []) or [])
        first_tokens = {
            normalize_owner(n).split()[0] for n in names if normalize_owner(n).split()
        }
        for token in first_tokens:
            counts[token] = counts.get(token, 0) + 1
    return frozenset(token for token, n in counts.items() if n > 1)


def owners_match(
    gold_owner: str,
    extracted_owner: str | None,
    ambiguous: frozenset[str] = frozenset(),
) -> bool:
    """Compare on resolved email where gold supplies one, otherwise on name.

    Names match on equality or on an **unambiguous** first-name basis — gold
    says "Priya Sharma", the transcript said "Priya". A partial name is only
    accepted when none of its tokens are shared by two people on the roster;
    where they are, only a full match counts, because "Priya" genuinely does
    not identify anyone.
    """
    gold = normalize_owner(gold_owner)
    got = normalize_owner(extracted_owner)
    if not gold or not got:
        return False
    if gold == got:
        return True
    if "@" in gold or "@" in got:
        # One side is an email and they are not equal — no name inference here.
        # Resolution to email is resolve.py's job (Phase 2); until it exists the
        # extractor only ever produces names, so this is correctly a miss.
        return False
    gold_parts = set(gold.split())
    got_parts = set(got.split())
    if not (got_parts <= gold_parts or gold_parts <= got_parts):
        return False
    # A subset match rests entirely on the shared tokens. If any of them is a
    # first name two people answer to, the match proves nothing.
    return not (got_parts & gold_parts & ambiguous)


# --------------------------------------------------------------------------
# Matching
# --------------------------------------------------------------------------


@dataclass
class Pair:
    gold_index: int
    got_index: int
    score: float


@dataclass
class MatchResult:
    matched: list[Pair] = field(default_factory=list)
    near_misses: list[Pair] = field(default_factory=list)
    missed_gold: list[int] = field(default_factory=list)
    invented: list[int] = field(default_factory=list)


def match_items(gold: list[dict[str, Any]], got: list[ActionItem]) -> MatchResult:
    """One-to-one alignment of extracted items against gold labels.

    Every gold item matches at most one extracted item and vice versa, so a
    single extracted item cannot satisfy two labels. Ties resolve to the highest
    Jaccard; the assignment is greedy over pairs sorted by score descending,
    which is safe because every above-threshold pair is considered before every
    near miss.
    """
    gold_tokens = [title_tokens(g["title"]) for g in gold]
    got_tokens = [title_tokens(item.title) for item in got]

    candidates: list[Pair] = []
    for gi, gt in enumerate(gold_tokens):
        for xi, xt in enumerate(got_tokens):
            score = jaccard(gt, xt)
            if score >= NEAR_MISS_FLOOR:
                candidates.append(Pair(gi, xi, score))

    # Deterministic ordering: score desc, then indices asc so equal scores never
    # depend on dict or set iteration order.
    candidates.sort(key=lambda p: (-p.score, p.gold_index, p.got_index))

    result = MatchResult()
    used_gold: set[int] = set()
    used_got: set[int] = set()
    for pair in candidates:
        if pair.gold_index in used_gold or pair.got_index in used_got:
            continue
        if pair.score >= MATCH_THRESHOLD:
            used_gold.add(pair.gold_index)
            used_got.add(pair.got_index)
            result.matched.append(pair)

    matched_gold = {p.gold_index for p in result.matched}
    matched_got = {p.got_index for p in result.matched}
    result.missed_gold = [i for i in range(len(gold)) if i not in matched_gold]
    result.invented = [i for i in range(len(got)) if i not in matched_got]

    # §12: "anything scoring 0.3–0.5 prints to a NEAR MISS list for eyeballing."
    # Scanned over the whole band rather than over the survivors of the greedy
    # assignment — an earlier version let the assignment loop consume a pair
    # before it was ever recorded, so the near miss most worth eyeballing (the
    # one explaining an invented item) was the one that vanished. Restricted to
    # pairs where a side actually went unmatched, since that is the question
    # the list exists to answer: why didn't these two find each other?
    result.near_misses = [
        pair
        for pair in candidates
        if pair.score < MATCH_THRESHOLD
        and (pair.gold_index not in matched_gold or pair.got_index not in matched_got)
    ]
    return result


# --------------------------------------------------------------------------
# Metrics
# --------------------------------------------------------------------------


@dataclass
class Metric:
    name: str
    value: float | None
    numerator: int | None
    denominator: int | None
    target: float
    higher_is_better: bool = True
    note: str = ""

    @property
    def status(self) -> str:
        if self.value is None:
            return "PENDING"
        if self.higher_is_better:
            return "PASS" if self.value >= self.target else "FAIL"
        return "PASS" if self.value <= self.target else "FAIL"


def score_run(
    gold: list[dict[str, Any]],
    got: list[ActionItem],
    match: MatchResult,
    elapsed_s: float,
    ambiguous: frozenset[str] = frozenset(),
) -> list[Metric]:
    """Compute the five printed metrics.

    Note on owner accuracy: the alignment is on title alone, and owner accuracy
    is then the share of aligned pairs whose owner is also right. Gating the
    match on the owner would make the metric 100%% by construction — and it is
    the reading that reproduces spec.md §12's own worked example, where recall
    and precision share a numerator of 21 while owner accuracy is 18/21.
    """
    n_matched = len(match.matched)

    recall = n_matched / len(gold) if gold else 0.0
    precision = n_matched / len(got) if got else 0.0

    owner_correct = sum(
        1
        for p in match.matched
        if owners_match(
            gold[p.gold_index]["owner"], _extracted_owner(got[p.got_index]), ambiguous
        )
    )
    owner_acc = owner_correct / n_matched if n_matched else None

    date_metric = _score_dates(gold, got, match)

    return [
        Metric("recall", recall, n_matched, len(gold), TARGET_RECALL),
        Metric("precision", precision, n_matched, len(got), TARGET_PRECISION),
        Metric("owner acc", owner_acc, owner_correct, n_matched, TARGET_OWNER_ACC),
        date_metric,
        Metric(
            "latency",
            elapsed_s,
            None,
            None,
            TARGET_LATENCY_S,
            higher_is_better=False,
        ),
    ]


def source_of(item: ActionItem) -> str:
    """``source`` as a plain string. A str-Enum member renders as
    "ItemSource.sweep" under an f-string, which is noise in a report."""
    source = getattr(item, "source", "primary")
    return getattr(source, "value", str(source))


def _extracted_owner(item: ActionItem) -> str | None:
    """Owner to compare against gold.

    Prefers the resolved identity, falling back to what the model read off the
    transcript — including when resolution returned ``UNRESOLVED``.

    That fallback is deliberate and worth defending. The metric brief.md §B.3
    scores is *"correctly attributed"*. Reading "Vikram will get us the SOC 2"
    and saying the owner is Vikram **is** correct attribution, even though he
    is not on the roster and so cannot be mapped to an email or a GitHub
    handle. `UNRESOLVED` is a safety state — it disables that item's approve
    control (§6) so nothing is created against a person the system cannot
    identify — not an admission that the attribution was wrong. Scoring it as
    wrong would penalise the system precisely for failing loudly, which is
    what must-have #5 asks it to do.
    """
    resolved = getattr(item, "owner_resolved", None)
    if resolved and resolved != UNRESOLVED:
        return resolved
    return item.owner_raw


def _score_dates(
    gold: list[dict[str, Any]], got: list[ActionItem], match: MatchResult
) -> Metric:
    """Date resolution over matched pairs where gold supplies a date.

    Resolution itself is resolve.py — Phase 2. Until that module exists the
    extractor only carries ``due_date_raw`` as spoken, so this reports PENDING
    rather than a misleading zero.
    """
    resolvable = [p for p in match.matched if gold[p.gold_index].get("due_date")]
    have_resolver = any(
        getattr(got[p.got_index], "due_date", None) is not None for p in resolvable
    )
    if not resolvable:
        return Metric(
            "date res", None, 0, 0, TARGET_DATE_RES, note="no dated gold items matched"
        )
    if not have_resolver:
        return Metric(
            "date res",
            None,
            None,
            len(resolvable),
            TARGET_DATE_RES,
            note=f"resolve.py is Phase 2 — {len(resolvable)} dated items awaiting it",
        )
    correct = 0
    for p in resolvable:
        want = str(gold[p.gold_index]["due_date"]).strip()
        have = getattr(got[p.got_index], "due_date", None)
        if have is not None and str(have).strip() == want:
            correct += 1
    return Metric(
        "date res", correct / len(resolvable), correct, len(resolvable), TARGET_DATE_RES
    )


# --------------------------------------------------------------------------
# Reporting
# --------------------------------------------------------------------------


def _fmt_metric(m: Metric) -> str:
    if m.name == "latency":
        value = f"{m.value:.1f}s" if m.value is not None else "—"
        target = f"<{m.target:.0f}s"
        return f"  {m.name:<10} {value:<10} {'':<10} target {target:<8} {m.status}"
    if m.value is None:
        detail = f"({m.note})" if m.note else ""
        return f"  {m.name:<10} {'—':<10} {detail:<28} {m.status}"
    fraction = (
        f"({m.numerator}/{m.denominator})"
        if m.numerator is not None and m.denominator is not None
        else ""
    )
    return (
        f"  {m.name:<10} {m.value:<10.2f} {fraction:<10} "
        f"target ≥{m.target:<7.2f} {m.status}"
    )


def print_report(
    metrics: list[Metric],
    gold: list[dict[str, Any]],
    got: list[ActionItem],
    match: MatchResult,
    meta: dict[str, Any],
    ambiguous: frozenset[str] = frozenset(),
) -> None:
    print()
    print("=" * 72)
    print(f"  EVAL — {meta['title']}  ({meta['meeting_date']})")
    print(
        f"  model {meta['model']} · {meta['pass_count']} pass(es) · "
        f"{'CACHED' if meta['cached'] else 'LIVE CALL'}"
    )
    print("=" * 72)
    print()
    for m in metrics:
        print(_fmt_metric(m))
    print()

    print(f"MATCHED ({len(match.matched)})")
    if not match.matched:
        print("  — none —")
    for p in sorted(match.matched, key=lambda x: x.gold_index):
        g, x = gold[p.gold_index], got[p.got_index]
        owner_ok = owners_match(g["owner"], _extracted_owner(x), ambiguous)
        flag = " " if owner_ok else "✗"
        print(f"  [j={p.score:.2f}] {x.title}")
        print(f"      gold: {g['title']}")
        print(
            f"      owner {flag} got {_extracted_owner(x)!r} · gold {g['owner']!r}"
            f" · conf {x.confidence:.2f} · {source_of(x)}"
        )
    print()

    print(f"MISSED — in gold, not extracted ({len(match.missed_gold)})")
    if not match.missed_gold:
        print("  — none —")
    for i in match.missed_gold:
        g = gold[i]
        print(f"  {g['title']}  ({g['owner']}, due {g['due_date'] or 'no date'})")
    print()

    print(f"INVENTED — extracted, not in gold ({len(match.invented)})")
    if not match.invented:
        print("  — none —")
    for i in match.invented:
        x = got[i]
        print(
            f"  {x.title}  ({x.owner_raw}, conf {x.confidence:.2f},"
            f" {source_of(x)})"
        )
    print()

    if match.near_misses:
        print(f"NEAR MISS — {NEAR_MISS_FLOOR} ≤ jaccard < {MATCH_THRESHOLD}, counted as unmatched ({len(match.near_misses)})")
        for p in sorted(match.near_misses, key=lambda x: -x.score):
            print(f"  [j={p.score:.2f}] got:  {got[p.got_index].title}")
            print(f"              gold: {gold[p.gold_index]['title']}")
        print()

    failing = [m.name for m in metrics if m.status == "FAIL"]
    pending = [m.name for m in metrics if m.status == "PENDING"]
    if failing:
        print(f"RESULT: FAIL — {', '.join(failing)} below target")
    elif pending:
        print(f"RESULT: PASS on all measured metrics ({', '.join(pending)} pending)")
    else:
        print("RESULT: PASS — all metrics at or above target")
    print()


def metrics_to_dict(metrics: list[Metric], meta: dict[str, Any]) -> dict[str, Any]:
    return {
        "meta": meta,
        "metrics": {
            m.name: {
                "value": m.value,
                "numerator": m.numerator,
                "denominator": m.denominator,
                "target": m.target,
                "status": m.status,
                "note": m.note,
            }
            for m in metrics
        },
    }


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------


def _display_path(path: Path) -> str:
    """Repo-relative when possible; the gold set may live anywhere."""
    try:
        return str(path.resolve().relative_to(REPO_ROOT))
    except ValueError:
        return str(path)


def load_manifest(gold_dir: Path) -> dict[str, Any]:
    manifest_path = gold_dir / "manifest.json"
    if not manifest_path.exists():
        raise SystemExit(
            f"No manifest at {manifest_path}. It names the transcript, the labels "
            "and the meeting date. See eval/gold/manifest.json for the shape."
        )
    return json.loads(manifest_path.read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--gold-dir",
        type=Path,
        default=REPO_ROOT / "eval" / "gold",
        help="Directory holding manifest.json (default: eval/gold)",
    )
    parser.add_argument("--transcript", type=Path, help="Override the manifest transcript")
    parser.add_argument("--labels", type=Path, help="Override the manifest labels")
    parser.add_argument("--meeting-date", help="Override the manifest meeting date (YYYY-MM-DD)")
    parser.add_argument("--roster", type=Path, help="Override the manifest roster")
    parser.add_argument("--model", help="Override GEMINI_MODEL for this run")
    parser.add_argument(
        "--no-sweep", action="store_true", help="Skip pass 2, the recall sweep"
    )
    parser.add_argument(
        "--refresh-cache",
        action="store_true",
        help="Force a live API call even if a cache entry exists",
    )
    parser.add_argument("--json", type=Path, help="Also write the metrics as JSON here")
    args = parser.parse_args(argv)

    manifest = load_manifest(args.gold_dir)
    transcript_path = args.transcript or args.gold_dir / manifest["transcript"]
    labels_path = args.labels or args.gold_dir / manifest["labels"]
    meeting_date = date.fromisoformat(args.meeting_date or manifest["meeting_date"])
    title = manifest.get("title", transcript_path.stem)

    roster_name = manifest.get("roster")
    roster_path = args.roster or (args.gold_dir / roster_name if roster_name else None)
    roster = Roster.load(roster_path)
    ambiguous = roster.ambiguous_first_names

    # Latency is a scored metric, so the clock covers everything the system
    # does — reading the files included, not just the model call.
    started = time.perf_counter()
    gold = load_gold(labels_path)
    transcript = ingest.load_transcript(transcript_path)
    try:
        trace = extract_mod.extract_with_trace(
            transcript.as_prompt_text(),
            meeting_date,
            model=args.model,
            sweep=not args.no_sweep,
            refresh_cache=args.refresh_cache,
        )
    except extract_mod.ExtractionError as error:
        # A stack trace here tells the reader nothing they need. The message
        # does, and the raw response is what makes a schema failure debuggable.
        print(f"\nextraction failed\n\n  {error}\n", file=sys.stderr)
        if error.raw:
            print(f"raw response (first 2000 chars):\n{error.raw[:2000]}\n", file=sys.stderr)
        return 2
    wall_clock = time.perf_counter() - started

    # A cache hit measures disk, not the system. Report the latency the live
    # call actually took — recorded in the cache entry when it was written.
    elapsed = trace.elapsed_s if trace.cached else wall_clock

    record = resolve_record(trace.record, roster, meeting_date)
    got = record.action_items
    match = match_items(gold, got)
    metrics = score_run(gold, got, match, elapsed, ambiguous)

    meta = {
        "title": title,
        "meeting_date": meeting_date.isoformat(),
        "transcript": _display_path(transcript_path),
        "labels": _display_path(labels_path),
        "model": trace.model,
        "cached": trace.cached,
        "pass_count": trace.pass_count,
        "wall_clock_s": round(wall_clock, 2),
        "measured_latency_s": round(elapsed, 2),
        "transcript_turns": len(transcript.turns),
        "transcript_words": transcript.word_count,
        "gold_items": len(gold),
        "extracted_items": len(got),
        "sweep_items": sum(1 for i in got if source_of(i) == "sweep"),
        "roster": str(roster_path) if roster else None,
        "roster_size": len(roster),
        "unresolved_owners": sum(1 for i in got if i.owner_resolved == UNRESOLVED),
        "unresolved_dates": sum(
            1 for i in got if i.due_date_raw and i.due_date is None
        ),
        "ambiguous_first_names": sorted(ambiguous),
        "match_threshold": MATCH_THRESHOLD,
        "near_miss_floor": NEAR_MISS_FLOOR,
    }

    print_report(metrics, gold, got, match, meta, ambiguous)

    if args.json:
        args.json.write_text(
            json.dumps(metrics_to_dict(metrics, meta), indent=2), encoding="utf-8"
        )
        print(f"wrote {args.json}")

    return 1 if any(m.status == "FAIL" for m in metrics) else 0


if __name__ == "__main__":
    raise SystemExit(main())
