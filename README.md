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
*Baseline not yet recorded — awaiting the first live extraction run.*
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
