# Use Case B: Agentic AI Meeting Assistant

> **Source:** verbatim extract of Use Case B (the second use case) from
> *TechBharat Cohort #2 Buildathon Use Cases.pdf* — pages 4–5, plus the
> Use Case B FAQ from page 8.
>
> **This file is the grading contract. Do not edit it.** Build decisions,
> assumptions, and interview answers belong in `SPEC.md`.
>
> ⚠️ **Contradiction in the brief — resolve toward 3 minutes.** The constraints
> section says a 45-minute meeting must be handled *"in under 5 minutes"*; the
> scored metrics table says *"Under 3 minutes."* The table is what judges
> measure against, so build to 3. Worth confirming at an AMA.

---

## B.1 The problem

Meetings generate two things worth keeping: decisions and commitments. Both are routinely lost. Someone volunteers to do something on a Tuesday, nobody writes it down, and three weeks later the work has not started and no one can remember who owned it.

Transcription tools have largely solved capture. A transcript, though, is just the meeting again in text form, and nobody reads it. The gap is between the transcript and the tracker. Something has to read what was said, work out who agreed to do what by when, and put it where the team actually works.

This track asks for an agent, not a summarizer. The difference is that it takes action in the real world, under human supervision.

---

## B.2 What you are building

A system that ingests a meeting, produces a structured record of what was decided, extracts action items with real owners and real dates, and then creates those items in an actual tool after a human approves them.

### Must-have requirements

1. **Ingest** a transcript file (txt, vtt or srt) or an audio or video recording. If you take audio, you own the transcription step.
2. **Attribute statements to speakers**, either from provided labels or through diarization.
3. **Produce a structured meeting record** containing: an executive summary, the decisions made, open questions, risks or blockers raised, and the action items.
4. **Extract action items** with an owner, a due date, a priority and a confidence score. Resolve relative dates such as "by next Friday" or "end of the quarter" into actual dates using the meeting date.
5. **Resolve owners to real identities.** "Priya will take this" must map to a specific person or email, and must fail loudly when it cannot.
6. **At least one genuine side effect** through a tool integration: create issues in Jira, Linear, Asana or GitHub, post a recap into Slack or Teams, create calendar follow ups, or send a recap email.
7. **A human in the loop review screen.** Nothing is created, sent or posted until a person sees the exact payload and approves it. Individual items must be editable or rejectable before approval.
8. **Idempotency.** Running the same meeting twice must not create duplicate tasks.
9. **An audit log** showing every action the agent took, what it was based on, and who approved it.

### Stretch goals

- **Code switched speech.** Indian standups routinely mix English with Hindi, Telugu or Tamil in a single sentence. Handling that well is a genuine differentiator.
- **Cross meeting memory.** For a recurring meeting, carry forward open items, mark ones that were completed, and flag commitments that have slipped twice.
- **Automated follow up.** Nudge an owner before a due date, and detect in the next meeting whether the item was actually addressed.
- **Evidence links.** Every action item points back to the exact transcript timestamp where it was agreed.
- **Disagreement detection.** Surface where the room did not actually reach consensus, instead of flattening it into a decision.
- **Meeting health analytics:** talk time distribution, decision count, proportion of time on agenda.
- **Live mode** that runs during the meeting and surfaces action items as they are committed to.

### Constraints and non-functional requirements

- **No unapproved side effects, ever.** An agent that emails the wrong person fails the track regardless of everything else.
- Handle a 45 minute meeting end to end in under 5 minutes. *(See the contradiction note at the top — the scored metric is 3 minutes.)*
- Use test or sandbox workspaces for integrations. Do not connect to a live production tracker for the demo.
- Do not use recordings of real meetings containing confidential or personal information without consent.

---

## B.3 Success metrics

A gold standard transcript with human labelled action items is released at kickoff. Judges will run your system against it and against one unseen transcript.

| Metric | Target | How it is measured |
|---|---|---|
| Action item recall | 80 percent or more of labelled items found | Against the gold transcript |
| Action item precision | 75 percent or more, few invented tasks | Against the gold transcript |
| Owner accuracy | 85 percent or more correctly attributed | Against the gold transcript |
| Date resolution | 90 percent of relative dates resolved correctly | Spot check of five items |
| End to end latency | Under 3 minutes for a 45 minute meeting | Timed during the demo |
| Unapproved actions | Exactly zero | Audit log review |
| Duplicate suppression | Re-run creates no duplicates | Judge runs the same file twice |

---

## B.4 Suggested demo narrative

Drop in a messy 40 minute transcript the judges have not seen. Show the structured record. Show the review screen, edit one owner, reject one weak item, approve the rest. Show the tickets appearing in the tracker and the recap in Slack. Then re-run the same file and show that nothing duplicates.

---

## Frequently Asked Questions — Use Case B specifics

*From page 8 of the PDF. This section sits at the end of the document covering all three use cases, separate from the Use Case B body.*

**Do we need to build our own speech to text?**
No. Using a transcription API or an open model is expected. You can also accept transcripts directly and skip audio entirely, though handling audio scores better on technical depth.

**Which tracker should we integrate with?**
Any one of Jira, Linear, Asana, GitHub Issues, Slack, Teams, Google Calendar or email. One deep, reliable integration beats four shallow ones.

**What counts as agentic here?**
The system decides what actions are needed and executes them through tools, rather than only producing text for a human to copy. The human approval step does not make it less agentic. It makes it safe.

**Can we auto-send without approval if the user opts in?**
Not for the demo. Zero unapproved actions is a hard metric on this track.
