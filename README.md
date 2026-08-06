# Agentic AI Meeting Assistant

Reads a meeting transcript, extracts the decisions and the commitments — with
owners, real dates, priority and confidence — and creates GitHub issues **after
a human approves each one**.

TechBharat Buildathon Cohort #2 · Use Case B · Sanket Bojewar

- [`brief.md`](./brief.md) — the graded requirements. Frozen.
- [`spec.md`](./spec.md) — every build decision, and why.

> **Build status: Phase 2 of 6 complete.** Ingest, extraction, resolution and
> persistence work, and all five scored metrics pass on the gold set. There is
> no UI and no GitHub integration yet — those are Phase 3.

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
python eval/sweep_check.py                  # prove pass 2 recovers what pass 1 missed
python -m app.pipeline <transcript.txt>     # ingest → extract → resolve → store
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
  resolve.py ─── owners → roster (loud UNRESOLVED on a miss)
        │        relative dates → ISO, anchored to the meeting date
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
**After Phase 2 — 6 Aug 2026, `gemini-3.6-flash`, two passes, tuned prompt.**

| Metric | Target | Measured | |
|---|---|---|---|
| Action item recall | ≥ 0.80 | **0.95** (19/20) | PASS |
| Action item precision | ≥ 0.75 | **0.95** (19/20) | PASS |
| Owner accuracy | ≥ 0.85 | **1.00** (19/19) | PASS |
| Date resolution | ≥ 0.90 | **1.00** (15/15) | PASS |
| End-to-end latency | < 180s | **52.7s** | PASS |
| Unapproved actions | 0 | *n/a* | no side effects exist yet — Phase 3 |
| Duplicate suppression | no duplicates | **0 new rows on re-run** | PASS |

Reproduce with `python eval/score.py`. The first run costs one API call and
about a minute; every run after that reads `.cache/` and takes 0.1s, reporting
the latency the live call actually took rather than the time to read a file.

### What moved, and why

| | Phase 1 baseline | After tuning |
|---|---|---|
| Recall | 0.85 (17/20) | **0.95** (19/20) |
| Precision | 0.85 (17/20) | **0.95** (19/20) |
| Distinct confidence values | 4 | **8** |
| Items sharing the modal confidence | 15 / 20 | **8 / 20** |

Two prompt changes, no matcher changes:

**Use the speaker's own verb and object.** Every one of the three baseline
misses was the model paraphrasing away from wording the transcript supplied
verbatim — it wrote "Complete security questionnaire for Axis" where Ananya had
said "I'll follow up with the Axis security team on the questionnaire". This is
a faithfulness fix rather than a scoring trick: a title in the room's own words
is one a reviewer can check against the evidence excerpt directly.

**Spread the confidence scores.** 15 of 20 items came back at exactly 0.95,
which is not a calibration but a refusal to rank — and the review screen sorts
on this field, so a flat distribution wastes reviewer attention on the items
least likely to need it.

**The one remaining miss is my label, not a missed commitment.** The model
titled it "Check with counsel regarding RBI reporting obligation", following
the transcript's actual words; my gold label reads "Check whether the
double-charge triggers an RBI reporting obligation", written from the
surrounding discussion. Jaccard 0.36, so it counts against both recall and
precision. **The label stays as written** — editing gold to match output is the
self-deception the frozen matcher exists to prevent. The matcher constants have
not moved from 0.5 / 0.3.

### The recall sweep

On this transcript pass 2 adds **nothing**: pass 1 finds all 20 commitments, so
the sweep correctly returns an empty list. That proves it is harmless, not that
it works — an implementation that always returned nothing would score the same.

`python eval/sweep_check.py` settles it. It hides every third item from pass 1's
output and asks the sweep what was missed:

```
shown to sweep    13
hidden from sweep 7
sweep returned    7 item(s)
RECOVERY 7/7 = 100%
```

Seven recovered, seven returned, no noise.

### Owner resolution

19 of 20 owners resolve. The twentieth is **Vikram**, seeded into the transcript
precisely because he is absent from the roster: he resolves to `UNRESOLVED` via
the `not-on-roster` rule, and `brief.md` must-have #5 asks the system to fail
loudly there rather than guess. `Speaker 5` resolves to Meera Krishnan from her
in-line self-introduction.

Owner accuracy scores `UNRESOLVED` items against what the model read, not
against the sentinel. Reading "Vikram will get us the SOC 2" and saying the
owner is Vikram *is* correct attribution; `UNRESOLVED` is a safety state that
disables approval, not an admission the attribution was wrong. Scoring it as
wrong would penalise the system for failing loudly.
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
| 2 | Accuracy — `resolve.py`, prompt tuning, the §13 test suite | ✅ |
| 3 | Close the loop — review screen, approval gate, GitHub | — |
| 4 | Evidence — GIFs, design pass, measured latency | — |
| 5 | Deliverables — README, demo video, Drive folder | — |
| 6 | Buffer — audio, then code-switched speech | — |

Phase 2 ships no UI and no GitHub integration. That is the phase boundary, not
an omission. One §13 clause is genuinely deferred rather than done: the runtime
checks on `create_issue` cannot be written until `github.py` exists in Phase 3.
`tests/test_approval_gate.py` holds the import-boundary half of that test now —
passing vacuously, as a tripwire laid before the thing it guards.
