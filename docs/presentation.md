# Final presentation — 4 slides

Content for the required submission deck. Paste into Google Slides. Keep the
words on screen short; the detail below the line is what you *say*, not what
you show.

---

## Slide 1 — Problem Statement

### On the slide

**Meetings produce two things worth keeping. Both get lost.**

- Decisions, and commitments — who agreed to do what, by when
- Transcription already solved capture. A transcript is just the meeting again
- **The gap is between the transcript and the tracker**
- Nobody reads a transcript. Three weeks later the work hasn't started and
  nobody remembers who owned it

**Why this one:** it's the only track where the hard part isn't the AI — it's
the safety. An agent that files work into a real system must never file the
wrong work. That's a design problem, not a model problem.

### What you say

The extraction is the easy half. Any decent model reads a transcript and finds
commitments. The difficult half is that this thing *acts* — it creates real
records in a real tracker — and one wrong issue assigned to the wrong person
destroys the trust that makes it useful at all.

That's also why this track is scored on seven measurable metrics rather than a
demo impression. It made the work verifiable instead of subjective.

---

## Slide 2 — Solution Overview

### On the slide

**Transcript in → structured record → a human approves → GitHub issues out.**

```
transcript (.txt / .vtt / .srt)
      ↓
  ingest      parse into speaker-attributed turns
      ↓
  extract     two passes to Gemini — find commitments,
              then "what did you miss?"
      ↓
  resolve     names → real people (or a loud UNRESOLVED)
              "next Friday" → 2026-08-14
      ↓
  store       save, fingerprint, write the audit log
      ↓
  REVIEW      a human edits, rejects, approves
      ↓
  ═══ THE GATE ═══  no approval row, no side effect
      ↓
  github      recap issue + one issue per commitment
```

**Stack:** Python 3.12 · FastAPI + Jinja2 · SQLite · Gemini Flash (free tier) ·
GitHub REST API. No containers, no broker, no second process — `pip install`
and run.

### What you say

Two design choices carry the whole thing.

First, the model only reads English. Looking people up and doing date
arithmetic happens in ordinary Python afterwards, so the unpredictable part is
one file and everything around it gives the same answer every time.

Second, the approval gate is enforced by the database, not the screen. Greying
out a button only stops someone using the page — anyone can send a request
straight to the server. So the function that creates an issue goes back to the
database and checks that a real approval was recorded for this exact item. The
audit table only accepts new rows, never edits, so an approval can't be
invented.

---

## Slide 3 — Key Features & Demo

### On the slide

**All seven scored metrics pass.**

| Metric | Target | Measured |
|---|---|---|
| Action item recall | ≥ 0.80 | **0.95** |
| Action item precision | ≥ 0.75 | **0.95** |
| Owner accuracy | ≥ 0.85 | **1.00** |
| Date resolution | ≥ 0.90 | **1.00** |
| Latency, 45-min meeting | < 180s | **51s** |
| Unapproved actions | 0 | **0** |
| Duplicate suppression | none | **0 new issues on re-run** |

*Measured against a labelled stand-in set, documented as such in the repo.*

**Core features**

- **Human-in-the-loop review** — every field editable, weakest items sorted
  first, the exact GitHub payload previewed before approval
- **Fails loudly** — an owner not on the roster becomes `UNRESOLVED` and cannot
  be approved. It never guesses a person
- **Idempotent three ways** — file hash, item fingerprint, and a hidden marker
  in the issue body so even a crash mid-creation can't duplicate
- **Audit log** — append-only, enforced by the database. Every created issue
  sits behind an approval row naming a human
- **Dry-run by default** — the whole flow runs with no GitHub token at all

**Demo:** *[link to your video]* · **Live issues:** *[link to sandbox repo]*

### What you say

Point at the audit page when you say "zero unapproved actions." It isn't a
promise, it's a query — every created-issue row has an approval row behind it
with a named reviewer and the transcript line it was based on.

---

## Slide 4 — Impact & Future Scope

### On the slide

**What I learned**

- **Build the scorer before the thing it scores.** `eval/score.py` existed
  before the extraction code did. Its matching rules were fixed on day one and
  never touched — so every improvement came from changing the model's
  instructions, never from loosening the marking
- **A test double cannot settle what a real API does.** 277 tests passed while
  the duplicate-protection layer did nothing. GitHub's search now requires a
  qualifier the code was missing, so every search failed, and a failed search
  fell through to "create it anyway." Only switching to the real API found it
- **Prompt tuning is a faithfulness problem, not a scoring trick.** Recall went
  0.85 → 0.95 by telling the model to keep the speaker's own words — better
  behaviour regardless of scoring, because a reviewer can then check the title
  against the quoted line

**What's next**

- **Audio ingest** — transcription is a solved API call; it was ranked below
  every scored requirement
- **Code-switched speech, measured properly** — the model is already
  multilingual, and a full Hinglish commitment in the test transcript
  (*"bilkul simple fix hai, main isko aaj shaam tak sort kar dunga"*) extracts
  correctly. What's missing is a *measurement*: that same commitment is
  restated in English later in the meeting, so one line can't prove the Hindi
  was what got read. A scored code-switched set would settle it
- **Cross-meeting memory** — carry open items forward, flag anything that has
  slipped twice
- **Automated follow-up** — nudge before a due date, and detect in the next
  meeting whether it was actually done

### What you say

Close on the honest gap. Audio isn't built, and code-switching works but isn't
*measured* — those are different claims and the difference matters. Saying so
is cheaper than being caught overclaiming, and the same discipline is why every
number on slide 3 is one I can reproduce in front of you.

If someone asks whether it handles Hindi: yes, and show them line 74 of the
transcript. Then say what you don't know — that the same commitment appears in
English later, so you can't prove which one the model used. That answer is
stronger than a confident yes.

---

## Submission checklist

- [ ] Deck uploaded to the Buildathon Google Drive folder
- [ ] Folder sharing set to **Anyone with the link · Viewer**
- [ ] Demo video in the same folder
- [ ] Repo public, `main` carries every phase
- [ ] Video and sandbox-repo links filled in on slide 3
