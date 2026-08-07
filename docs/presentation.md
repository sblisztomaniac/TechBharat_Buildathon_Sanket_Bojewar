# Final presentation — 4 slides

Three sections per slide:

- **ON THE SLIDE** — the words that appear. Keep them short.
- **IMAGE** — what picture goes there.
- **SAY THIS** — short lines you speak. Not read aloud; these are the points,
  in your own words. Roughly 45–60 seconds per slide.

---

## Slide 1 — Problem Statement

### ON THE SLIDE

# Meetings produce commitments. Commitments get lost.

- Transcription already solved **capture**
- A transcript is just the meeting again — nobody reads it
- The gap is between **the transcript and the tracker**

> *Someone volunteers on a Tuesday. Nobody writes it down. Three weeks later
> the work hasn't started and nobody remembers who owned it.*

### IMAGE

None, or something plain. This slide is you talking.

### SAY THIS

1. "I've been on the wrong end of this. I've worked in QA — chasing
   commitments nobody wrote down is most of the job some weeks."

2. "But that's not the only reason I picked it. This is a **complete
   workflow**: the AI does the reading, and a human stays in the loop for
   the deciding."

3. "That's the pattern I think actually ships. Not AI replacing the
   decision — AI doing the work, a person keeping the judgement."

4. "And it was the only one of the three with a scoreboard. Seven numeric
   metrics and a labelled transcript. I'd know whether it worked instead
   of hoping it looked good."

---

## Slide 2 — Solution Overview

### ON THE SLIDE

# Transcript in → human approves → issues out

```
transcript
    ↓
ingest      who said what, when
    ↓
extract     two passes to Gemini —
            find commitments, then "what did you miss?"
    ↓
resolve     names → real people, or a loud UNRESOLVED
            "next Friday" → 2026-08-14
    ↓
store       save · fingerprint · audit log
    ↓
REVIEW      a human edits, rejects, approves
    ↓
═══ THE GATE ═══   no approval on record, no side effect
    ↓
github      recap issue + one issue per commitment
```

**Python · FastAPI · SQLite · Gemini Flash (free) · GitHub API**
No containers, no broker. `pip install` and run.

### IMAGE

The pipeline block above, as the slide's main visual. Make the GATE row
visually distinct — a different colour or a box around it.

### SAY THIS

1. "Left to right: it reads the file, asks Gemini twice, resolves the names
   and dates in plain Python, saves it, and shows a human."

2. "Two design choices carry the whole thing."

3. "First — the model only reads English. Looking people up and doing date
   arithmetic happens in ordinary code afterwards. So the unpredictable part
   is one file, and everything around it gives the same answer every time."

4. "Second — that gate. Nothing reaches GitHub without an approval recorded
   in the database first. Not a disabled button. A database check."

---

## Slide 3 — Key Features & Demo

### ON THE SLIDE

# All seven scored metrics pass

| Metric | Target | Measured |
|---|---|---|
| Recall | ≥ 0.80 | **0.95** |
| Precision | ≥ 0.75 | **0.95** |
| Owner accuracy | ≥ 0.85 | **1.00** |
| Date resolution | ≥ 0.90 | **1.00** |
| Latency, 45-min meeting | < 180s | **51s** |
| Unapproved actions | 0 | **0** |
| Duplicates on re-run | none | **0** |

- **Fails loudly** — an owner not on the roster becomes `UNRESOLVED` and
  cannot be approved. It never guesses a person
- **Idempotent three ways** — file hash, item fingerprint, and a hidden
  marker in the issue body
- **Audit log** — append-only. Every issue sits behind a named human's approval
- **Dry-run by default** — the whole flow runs with no GitHub token

**Demo:** *[video link]* · **Live issues:** *[sandbox repo link]*

### IMAGE

Two screenshots, side by side:

1. **The review screen** — with the red `UNRESOLVED` badge and its greyed-out
   Approve button visible. Pull the still from `docs/gifs/edit-owner.gif`.
2. **The sandbox repo issue list** — the issues that actually got created.

If only one fits, use the review screen. That's the screen the whole track
is about.

### SAY THIS

1. "Seven metrics, all passing. These are measured against a labelled set,
   and every one is reproducible with one command."

2. *(point at the screenshot)* "This item's owner wasn't on the roster. The
   badge is red and Approve is switched off — it refuses to guess a person.
   Everything else on the page still approves normally."

3. "And zero unapproved actions isn't a promise, it's a query. Every created
   issue has an approval row behind it, with a named reviewer and the
   transcript line it came from."

---

## Slide 4 — Impact & Future Scope

### ON THE SLIDE

# What I learned

- **Build the scorer before the thing it scores.** Its rules were fixed on
  day one and never touched — so every gain came from changing the model's
  instructions, never from loosening the marking
- **A test double can't settle what a real API does.** 277 tests passed while
  the duplicate-protection layer did nothing
- **I finished instead of impressing.** Seven metrics, all passing, no stretch
  goals attempted

# What's next

- **Audio input** — a solved API call, ranked below every scored requirement
- **Code-switching, measured** — the model already handles Hinglish; what's
  missing is a scored set to prove it
- **Cross-meeting memory** — carry open items forward, flag what's slipped twice
- **Automated follow-up** — nudge before the due date, check the next meeting

### IMAGE

None needed. Or the metrics table again, small, as a closing reminder.

### SAY THIS

1. "The thing I'd do again: I built the scoring harness before the feature it
   scores, and then never touched its rules. So when the score moved, I knew
   it was the system improving and not the marking getting easier."

2. "The thing that surprised me: 277 tests passing while a safety layer did
   nothing at all. GitHub's search needed a keyword my query was missing, so
   every search failed silently. Only switching to the real API found it."

3. "And what I'd want you to take from this: **I scoped it ruthlessly.**
   Seven metrics, all passing, and I attempted no stretch goals. Finishing
   was the goal."

4. "What's honestly not built: audio. And code-switching works but I haven't
   measured it — those are different claims and I'd rather say which is which."

---

## If they ask questions after

The full question-and-answer prep is in the demo brief artifact. The four most
likely:

- **"How do I know nothing was created without approval?"** → open the audit
  page. Every issue has an approval row behind it, and the table refuses edits
  and deletions.
- **"Your recall is 0.95 — against what?"** → a labelled stand-in set,
  documented as such. The defensible claim is the scorer, not the score.
- **"Does it handle Hindi?"** → yes, show line 74 of the transcript. Then say
  what you don't know: the same commitment is restated in English later, so
  you can't prove which one it read.
- **"What's the weakest part?"** → audio isn't built; code-switching isn't
  measured; the Flash-vs-Pro comparison never ran because Pro has no free quota.

---

## Submission checklist

- [ ] Deck uploaded to the Buildathon Google Drive folder
- [ ] Folder sharing set to **Anyone with the link · Viewer** — test it in a
      private browser window
- [ ] Demo video in the same folder
- [ ] Video and sandbox-repo links filled in on slide 3
- [ ] Screenshots pulled from `docs/gifs/` onto slide 3
- [ ] Repo public, `main` carries every phase
