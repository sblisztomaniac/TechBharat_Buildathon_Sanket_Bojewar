"""Does the recall sweep actually recover missed commitments? — spec.md §5, §17 Phase 2.

    python eval/sweep_check.py

On the gold transcript, pass 1 currently finds everything, so pass 2 correctly
returns an empty list. That proves the sweep is *harmless*. It does not prove it
*works* — an implementation that always returned nothing would score identically.

So this holds pass 1's output back: it hides a sample of the items and asks the
sweep what was missed, then reports how many of the hidden ones came back. The
hidden set is chosen deterministically (every Nth item by position) so the
number is reproducible rather than a different sample each run.

Costs one API call per round. Results are not cached — the whole point is to
exercise the live sweep.
"""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from app import extract as extract_mod  # noqa: E402
from app import ingest  # noqa: E402
from app.models import ActionItem  # noqa: E402
from eval.score import jaccard, title_tokens  # noqa: E402

RECOVERY_THRESHOLD = 0.5
"""Same Jaccard bar the eval matcher uses, so "recovered" means the same thing
here as "matched" does there."""


def recovered(hidden: ActionItem, found: list[ActionItem]) -> ActionItem | None:
    """The best returned item that matches a hidden one, if any clears the bar."""
    best, best_score = None, 0.0
    for candidate in found:
        score = jaccard(title_tokens(hidden.title), title_tokens(candidate.title))
        if score > best_score:
            best, best_score = candidate, score
    return best if best_score >= RECOVERY_THRESHOLD else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--gold-dir", type=Path, default=REPO_ROOT / "eval" / "gold")
    parser.add_argument(
        "--hide-every",
        type=int,
        default=3,
        help="Hide every Nth item from the sweep (default: 3)",
    )
    parser.add_argument("--model")
    args = parser.parse_args(argv)

    import json

    manifest = json.loads((args.gold_dir / "manifest.json").read_text(encoding="utf-8"))
    meeting_date = date.fromisoformat(manifest["meeting_date"])
    transcript = ingest.load_transcript(args.gold_dir / manifest["transcript"])
    text = transcript.as_prompt_text()

    # Pass 1 comes from cache — this script should cost exactly one call.
    trace = extract_mod.extract_with_trace(text, meeting_date, model=args.model)
    all_items = list(trace.record.action_items)

    hidden = [item for i, item in enumerate(all_items) if i % args.hide_every == 0]
    shown = [item for i, item in enumerate(all_items) if i % args.hide_every != 0]

    print()
    print("=" * 72)
    print("  RECALL SWEEP CHECK — spec.md §5 pass 2")
    print("=" * 72)
    print(f"  pass 1 found      {len(all_items)} items ({'cached' if trace.cached else 'live'})")
    print(f"  shown to sweep    {len(shown)}")
    print(f"  hidden from sweep {len(hidden)}")
    print()

    found = extract_mod.run_sweep(text, meeting_date, shown, model=args.model)
    print(f"  sweep returned    {len(found)} item(s)")
    print()

    hits = 0
    for item in hidden:
        match = recovered(item, found)
        if match:
            hits += 1
            print(f"  ✓ recovered  {item.title}")
            if match.title != item.title:
                print(f"               (as: {match.title})")
        else:
            print(f"  ✗ missed     {item.title}")

    extra = [
        c for c in found if not any(recovered(h, [c]) for h in hidden)
    ]
    if extra:
        print()
        print(f"  {len(extra)} item(s) returned that were not among the hidden set:")
        for item in extra:
            print(f"    · {item.title}  ({item.owner_raw}, conf {item.confidence:.2f})")
        print("    Either genuine finds pass 1 missed, or sweep noise — read them.")

    rate = hits / len(hidden) if hidden else 0.0
    print()
    print(f"  RECOVERY {hits}/{len(hidden)} = {rate:.0%}")
    print()
    if hits:
        print("  The sweep demonstrably re-finds commitments absent from the list it")
        print("  was given, which is what spec.md §17 Phase 2 asks it to prove.")
    else:
        print("  The sweep recovered nothing. It is costing a call and a round trip")
        print("  for no recall — either fix the sweep prompt or drop pass 2.")
    print()
    return 0 if hits else 1


if __name__ == "__main__":
    raise SystemExit(main())
