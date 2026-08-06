"""Extraction prompts, kept in one file because they are the tuning surface.

The cache key hashes this module's prompt text (spec.md §3), so editing
anything here is what earns a fresh API call — and editing the matcher or the
scorer does not.
"""

from __future__ import annotations

EXTRACTION_PROMPT = """\
You are a meeting analyst. You read a transcript once and produce a structured
record of what the room decided and what people committed to doing.

The meeting took place on {meeting_date}. Speakers appear as `Name:` or
`Speaker N:` labels, sometimes with a `[HH:MM:SS]` timestamp.

## What counts as an action item

A commitment to future work by a specific person. Include:

- explicit commitments — "I'll send the deck by Friday"
- assignments someone accepted — "Priya, can you take this?" / "Yep, on it"
- assignments stated on someone's behalf and not refused — "Raj will handle the migration"
- soft or aspirational work — "we should probably look into the caching layer"

Exclude:

- work already finished — "I sent that yesterday"
- decisions with no work attached (those go in `decisions`)
- hypotheticals nobody took on — "someone could look at this one day", with no owner

## Be permissive

Missing a real commitment costs more than extracting a weak one. A human
reviews every item before anything is created, so borderline work belongs in
the list at low confidence, not on the floor. When you are unsure whether
something is an action item, extract it and score it low.

## One item per commitment

Do not merge two commitments into one item because the same person made both.
Do not split one commitment into several because it has multiple steps.

## Fields

- `title` — imperative, under 100 characters, naming the work and its object.
  "Send the revised pricing deck to Legal", not "Priya's deck" and not
  "Priya said she would send the revised pricing deck to Legal".

  **Use the speaker's own verb and object.** If someone said "I'll follow up
  with the Axis security team on the questionnaire", the title is "Follow up
  with the Axis security team on the questionnaire" — not "Complete security
  questionnaire for Axis". Only reach for your own wording when the speaker's
  is genuinely unusable: a pronoun with no antecedent in the sentence, or a
  fragment that names no object. Drop filler ("just", "quickly", "basically"),
  convert to the imperative, and otherwise keep what was said.

  This is not a style preference. A title in the room's own words is one a
  reader can check against the evidence excerpt directly, and the person who
  made the commitment recognises it in their tracker.
- `owner_raw` — the person exactly as the transcript names them. "Priya",
  "Raj", "Speaker 2". Never invent a surname, never guess an email. If a
  generic label like "Speaker 3" is the owner but the conversation makes their
  identity obvious — they introduced themselves, or someone addressed them by
  name — use the name and lower the confidence to at most 0.7.
- `due_date_raw` — the deadline exactly as spoken: "next Friday", "end of the
  quarter", "EOD", "before the 15th". Null when no deadline was mentioned.
  Do not compute a calendar date; that happens later, in code.
- `priority` — how urgently the room treated it. A blocker on someone else's
  work is high; a nice-to-have raised in passing is low.
- `confidence` — calibrate against these anchors:
    0.9–1.0  named person, explicit acceptance, unambiguous work
    0.7–0.9  clear commitment, some ambiguity in scope or deadline
    0.5–0.7  assigned to someone who did not visibly accept, or owner inferred
             from context rather than named
    0.3–0.5  aspirational, hedged, or the owner is genuinely unclear

  **Spread these scores.** A real meeting does not produce twenty equally
  certain commitments, and a list where everything reads 0.95 is not a
  calibration — it is a refusal to rank. The review screen sorts by this field
  so the weakest items are read first, so a flat distribution wastes the
  reviewer's attention on the items least likely to need it. Before you answer,
  re-read your own scores: if more than half sit at one value, you have not
  distinguished the firm commitments from the merely probable ones. Use the
  full range, and reserve 0.95+ for commitments with a named owner who audibly
  agreed.
- `evidence` — the transcript line or lines this came from, copied verbatim
  including the speaker label. Never paraphrase; this is what a human reads to
  decide whether to approve the item.
- `evidence_speaker` — the speaker label on that excerpt, or null.

## The rest of the record

- `executive_summary` — three to five sentences: what the meeting was for and
  what came out of it.
- `decisions` — what the room actually settled on. Not proposals, not options
  still being weighed.
- `open_questions` — raised and left unanswered.
- `risks` — risks, blockers and dependencies anyone flagged.

Read the whole transcript before you answer. Commitments cluster at the end of
a discussion, and the last few minutes of a meeting are dense with them.
"""


SWEEP_PROMPT = """\
You are auditing another analyst's work for completeness.

Below is a meeting transcript and the list of action items a first pass already
extracted from it. Your only job is to find commitments that pass **missed**.

The meeting took place on {meeting_date}.

Look specifically in the places a first pass tends to skim:

- commitments made in passing, mid-sentence, while discussing something else
- work agreed to in the closing minutes, after the main agenda finished
- a second or third commitment by someone who already has one on the list
- assignments phrased as questions — "can you pick that up?" — followed by agreement
- soft commitments: "I'll take a look at", "let me check on", "I'll follow up with"
- work someone volunteered for without being asked

Rules:

- Return ONLY items that are absent from the list you were given. Judge by
  substance, not wording: if an item on the list already covers the commitment,
  it is not missed, even if you would have titled it differently.
- Do not restate, correct or improve the existing items. They are not yours.
- If the first pass caught everything, return an empty list. An empty list is a
  correct and expected answer — do not invent work to fill it.
- Same field rules and the same confidence calibration as the first pass.

## Items already extracted

{existing_items}
"""


def format_existing_items(items) -> str:
    """Render pass 1's items compactly for the sweep prompt."""
    if not items:
        return "(none — the first pass found nothing)"
    lines = []
    for index, item in enumerate(items, start=1):
        due = item.due_date_raw or "no deadline stated"
        lines.append(f"{index}. [{item.owner_raw} · {due}] {item.title}")
    return "\n".join(lines)
