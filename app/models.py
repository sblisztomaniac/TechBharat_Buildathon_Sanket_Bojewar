"""The extraction contract — spec.md §4.

These models are what the LLM is asked to fill in, and nothing more. The model's
job is reading the transcript; Python's job is resolving identities and dates.
``owner_resolved``, ``due_date`` (ISO), ``fingerprint`` and ``source`` are
derived downstream and deliberately absent here, so that extraction quality and
resolution quality are independently testable.

Gemini's structured-output mode builds its JSON schema from these classes, so
two constraints apply:

* no field defaults — the API rejects schemas carrying them
* field order is the order the model emits, so reasoning-bearing fields
  (evidence) sit near the fields they justify
"""

from __future__ import annotations

import datetime as dt
from enum import Enum

from pydantic import BaseModel, Field


class Priority(str, Enum):
    high = "high"
    medium = "medium"
    low = "low"


class ItemStatus(str, Enum):
    """Lifecycle of an action item. spec.md §4."""

    pending = "pending"
    approved = "approved"
    rejected = "rejected"
    created = "created"
    failed = "failed"


class ItemSource(str, Enum):
    """Which extraction pass found the item. spec.md §5."""

    primary = "primary"
    sweep = "sweep"


class ActionItem(BaseModel):
    """One commitment made in the meeting, exactly as the model read it."""

    title: str = Field(
        description="Imperative, under 100 characters. 'Send the revised pricing deck', not 'Priya said she would send the deck'."
    )
    description: str = Field(
        description="One or two sentences of context: what the work actually is and why it was raised."
    )
    owner_raw: str = Field(
        description="The owner exactly as the transcript names them — 'Priya', 'Speaker 2'. Do not guess a full name or an email."
    )
    due_date_raw: str | None = Field(
        description="The deadline exactly as spoken — 'next Friday', 'end of the quarter', 'EOD'. Null if no deadline was mentioned. Do not compute a calendar date."
    )
    priority: Priority = Field(
        description="How urgent the room treated it, not how important it sounds."
    )
    confidence: float = Field(
        ge=0.0,
        le=1.0,
        description="How confident you are this is a real commitment with this owner. A firm 'I'll do X by Friday' is near 1.0; a vague 'we should probably look into X' is near 0.3.",
    )
    evidence: str = Field(
        description="The verbatim transcript excerpt this was taken from. Copy it exactly; do not paraphrase."
    )
    evidence_speaker: str | None = Field(
        description="The speaker label attached to that excerpt, or null if the transcript is unlabelled."
    )


class MeetingRecord(BaseModel):
    """The structured meeting record — brief.md must-have #3."""

    executive_summary: str = Field(
        description="Three to five sentences covering what the meeting was for and what came out of it."
    )
    decisions: list[str] = Field(
        description="Choices the room actually settled on. Not proposals, not open debate."
    )
    open_questions: list[str] = Field(
        description="Questions raised and left unanswered."
    )
    risks: list[str] = Field(
        description="Risks, blockers and dependencies flagged by anyone in the room."
    )
    action_items: list[ActionItem] = Field(
        description="Every commitment to future work. Be permissive: extract weak or aspirational items at low confidence rather than dropping them."
    )


class ExtractedItem(ActionItem):
    """An ``ActionItem`` tagged with the pass that found it.

    Deliberately *not* part of the model-facing schema: only ``ActionItem``,
    ``MeetingRecord`` and ``SweepResult`` are ever handed to Gemini. ``source``
    is stamped by Python after the fact, which is what makes "the recall sweep
    demonstrably adds items the first pass missed" a checkable claim.
    """

    source: ItemSource


class ExtractedRecord(MeetingRecord):
    """What ``extract()`` returns: the record, with per-item provenance."""

    action_items: list[ExtractedItem]


class ResolvedItem(ExtractedItem):
    """An extracted item after ``resolve.py`` has run — spec.md §6, §7.

    Every field here is derived in Python, never asked of the model.
    ``owner_resolved`` is a full roster name or the ``UNRESOLVED`` sentinel;
    ``due_date`` is ``None`` when nothing parseable was said. The ``_rule``
    fields record *which* rule fired, so a wrong date is traceable to the rule
    that produced it rather than blamed on extraction.
    """

    owner_resolved: str
    owner_email: str | None
    owner_github: str | None
    owner_rule: str
    due_date: dt.date | None
    date_rule: str


class ResolvedRecord(ExtractedRecord):
    """The record as the review screen sees it: identities and dates settled."""

    action_items: list[ResolvedItem]


class SweepResult(BaseModel):
    """Pass 2 of extraction — the recall sweep. spec.md §5.

    Handed the transcript plus the items pass 1 already found, and asked only
    what was missed. A separate model keeps the sweep from re-emitting (and
    subtly rewriting) the whole record.
    """

    missed_items: list[ActionItem] = Field(
        description="Commitments present in the transcript but absent from the list you were given. Empty if the first pass caught everything."
    )
