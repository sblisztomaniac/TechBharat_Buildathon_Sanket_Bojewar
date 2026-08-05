# Agentic AI Meeting Assistant

Reads a meeting transcript, extracts the decisions and the commitments — with
owners, real dates, priority and confidence — and creates GitHub issues **after
a human approves each one**.

TechBharat Buildathon Cohort #2 · Use Case B · Sanket Bojewar

- [`brief.md`](./brief.md) — the graded requirements. Frozen.
- [`spec.md`](./spec.md) — every build decision, and why.

> **Build status: Phase 1 of 6 complete.** Ingest, extraction and persistence
> work, and the eval harness prints numbers. There is no UI and no GitHub
> integration yet — those are Phase 3.

---

## Setup

```bash
git clone https://github.com/sblisztomaniac/TechBharat_Buildathon_Sanket_Bojewar
cd TechBharat_Buildathon_Sanket_Bojewar

python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env      # add GEMINI_API_KEY — free from https://aistudio.google.com/apikey
```

`GITHUB_TOKEN` stays empty until Phase 3. With `DRY_RUN=true` the whole flow
runs without one.

> **Model note.** `spec.md` §3 names Gemini 2.5 Flash. The API now rejects it
> for new keys — *"no longer available to new users"* — so the default is
> `gemini-3.6-flash`, the current free Flash. Set `GEMINI_MODEL` in `.env` to
> override. The provider seam is unchanged; this is a model id, not an
> architecture change. Pro models return 429 on this key's free tier, so §3's
> Flash-vs-Pro comparison needs quota that does not exist yet — that is a
> Phase 5 problem, flagged early.

## Commands

```bash
python eval/score.py                        # score extraction against the gold set
python -m app.pipeline <transcript.txt>     # ingest → extract → store one meeting
pytest                                      # unit tests
python -m app                               # the web app (Phase 3 — not built yet)
```

---

## How it works

```
transcript (.txt / .vtt / .srt)
        │
        ▼
  ingest.py ──── parse into speaker-attributed turns, one canonical rendering
        │
        ▼
  extract.py ─── PASS 1  structured extraction → MeetingRecord
        │        PASS 2  recall sweep: transcript + what pass 1 found,
        │                asked only "what was missed?" → source="sweep"
        │        cached to .cache/{file_sha}_{prompt_sha}.json
        ▼
  resolve.py ─── owners → roster · relative dates → ISO        [Phase 2]
        │
        ▼
  store.py ───── upsert by fingerprint; rejected items stay rejected
        │
        ▼
  review UI ──── weakest items first · edit · reject · approve  [Phase 3]
        │
        ▼
  THE GATE ───── ApprovedItem, constructed only after an audit row exists
        │
        ▼
  github.py ──── recap issue + child issues, or a dry-run preview [Phase 3]
```

### Three decisions worth calling out

**The eval harness was built before the features it grades.** Three of the seven
scored metrics are a tuning loop that only converges if there is something
honest to tune against. `eval/score.py` existed before `extract.py` did.

**The matcher is deterministic, and its thresholds are frozen.** Titles match on
Jaccard ≥ 0.5 over normalized token sets; each gold item matches at most one
extracted item. A semantic matcher would mean a 3-point move might be the
matcher rather than the prompt. If a threshold ever moves, the before and after
are recorded here.

**Idempotency is keyed on what survives an edit.** Items fingerprint on
`meeting_key` (title + date) rather than the database row, so a corrected
transcript re-uploaded does not duplicate the whole set; and on `owner_raw`
rather than `owner_resolved`, so a human editing an owner during review does not
cause a duplicate on the next run. Both were bugs in the spec's first draft.

---

## Metrics

Targets are from `brief.md` §B.3. Measured against the gold set with
`python eval/score.py`.

<!-- BASELINE:START -->
**Baseline — 5 Aug 2026, `gemini-3.6-flash`, two passes, no prompt tuning yet.**

| Metric | Target | Measured | |
|---|---|---|---|
| Action item recall | ≥ 0.80 | **0.85** (17/20) | PASS |
| Action item precision | ≥ 0.75 | **0.85** (17/20) | PASS |
| Owner accuracy | ≥ 0.85 | **1.00** (17/17) | PASS |
| Date resolution | ≥ 0.90 | *pending* | `resolve.py` is Phase 2 |
| End-to-end latency | < 180s | **57.4s** | PASS |
| Unapproved actions | 0 | *n/a* | no side effects exist yet |
| Duplicate suppression | no duplicates | **0 new rows on re-run** | PASS |

Reproduce with `python eval/score.py`. The first run costs one API call and
about a minute; every run after that reads `.cache/` and takes 0.1s, reporting
the latency the live call actually took rather than the time to read a file.

**Read the recall number carefully.** The extractor found all 20 commitments.
Three scored as *missed* because their titles fell below the frozen Jaccard 0.5
threshold against my wording — the model wrote "Consult counsel on RBI
reporting obligation", the label says "Check whether the double-charge triggers
an RBI reporting obligation". Those three also appear in the *invented* list, so
each costs both recall and precision. True extraction recall on this transcript
is 20/20; measured recall is 17/20.

The threshold stays at 0.5 anyway. Moving it now would raise the score without
changing the system, which is precisely the self-deception a deterministic
matcher exists to prevent. The honest fix is Phase 2's job: prompt the model
toward the verb the transcript actually used. If the threshold ever does move,
the before and after get recorded here.

**Three things the baseline surfaced for Phase 2:**

1. **The recall sweep added nothing.** All 20 items came from pass 1; pass 2
   returned an empty list. It is currently pure latency cost. Phase 2 has to
   make it earn its place or drop it.
2. **Confidence is barely calibrated.** 15 of 20 items came back at exactly
   0.95. Since confidence drives the review sort order, a flat distribution
   means the review screen has no signal to sort on.
3. **The generic-speaker path works.** `Speaker 5` resolved to Meera from her
   self-introduction, and all three of her items were correctly capped at 0.70.
<!-- BASELINE:END -->

### About the gold set

The real gold transcript and labels are released at kickoff. Until they land,
`eval/gold/` holds a **synthetic stand-in** — a 20-item meeting written against
`spec.md` §15 and seeded with an unresolvable owner, a generic speaker label, a
weak aspirational item, ten distinct relative-date forms, a code-switched
Hindi/English line, and three precision traps (completed work, a decision with
no work attached, an explicitly unassigned hypothetical).

**Numbers measured on it are not the graded numbers.** `eval/load_gold.py` is a
thin adapter so the real labels drop in without touching anything else; see
[`eval/gold/README.md`](./eval/gold/README.md).

---

## Phase status

| Phase | | |
|---|---|---|
| 0 | Setup — skeleton, models, `.env.example` | ✅ |
| 1 | Foundation — eval harness, ingest, extract, store | ✅ |
| 2 | Accuracy — `resolve.py`, prompt tuning, the §13 test suite | — |
| 3 | Close the loop — review screen, approval gate, GitHub | — |
| 4 | Evidence — GIFs, design pass, measured latency | — |
| 5 | Deliverables — README, demo video, Drive folder | — |
| 6 | Buffer — audio, then code-switched speech | — |

Phase 1 ships no UI, no GitHub integration and no owner/date resolution. That
is the phase boundary, not an omission.
