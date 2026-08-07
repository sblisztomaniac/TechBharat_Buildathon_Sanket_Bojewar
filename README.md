# Agentic AI Meeting Assistant

Reads a meeting transcript, extracts the decisions and the commitments — with
owners, real dates, priority and confidence — and creates GitHub issues **after
a human approves each one**.

TechBharat Buildathon Cohort #2 · Use Case B · Sanket Bojewar

- [`brief.md`](./brief.md) — the graded requirements. Frozen.
- [`spec.md`](./spec.md) — every build decision, and why.

> **Build status: complete. All seven scored metrics pass.** Upload a
> transcript, review the extracted commitments on a server-rendered screen,
> edit or reject them, approve — and the approved ones become real GitHub
> issues. Re-run the same file and nothing duplicates.
>
> The evidence is committed rather than claimed:
> [`docs/verify-report.md`](./docs/verify-report.md) (driving the live app,
> including an approval-gate probe that bypasses the UI entirely),
> [`docs/real-run-evidence.md`](./docs/real-run-evidence.md) (issues created
> against a sandbox repo, and a defect only going live could find),
> [`docs/gifs/`](./docs/gifs/) (the four flows), and
> [`docs/presentation.md`](./docs/presentation.md).
>
> Phase 6's stretch goals were not attempted — see the note under
> [Phase status](#phase-status).

---

## Setup

```bash
git clone https://github.com/sblisztomaniac/TechBharat_Buildathon_Sanket_Bojewar
cd TechBharat_Buildathon_Sanket_Bojewar

python3.12 -m venv .venv && source .venv/bin/activate   # 3.12 or newer
pip install -r requirements.txt

cp .env.example .env      # add GEMINI_API_KEY — free from https://aistudio.google.com/apikey
python -m app             # http://127.0.0.1:8000
```

**Python 3.12 or newer is required** — the code uses `str | None` type syntax
that older versions reject at import. `GEMINI_API_KEY` is the only value you
must fill in; everything else has a working default. The first extraction takes
about a minute and needs network; every run after that reads `.cache/` and is
instant.

`GITHUB_TOKEN` can stay empty. With `DRY_RUN=true` — the default, and the
default in the wrong direction on purpose — the whole flow runs end to end
without one: items are approved, audit rows are written, and the review screen
shows the exact issue that *would* be posted, marked as simulated. Set
`DRY_RUN=false` plus `GITHUB_TOKEN` and `GITHUB_REPO` (a **sandbox** repo) to
create issues for real.

> **Model note.** `spec.md` §3 names Gemini 2.5 Flash. The API now rejects it
> for new keys — *"no longer available to new users"* — so the default is
> `gemini-3.6-flash`, the current free Flash. Set `GEMINI_MODEL` in `.env` to
> override. The provider seam is unchanged; this is a model id, not an
> architecture change.

> **The Flash-vs-Pro comparison in `spec.md` §3 was not run, and won't be.** Pro
> returns HTTP 429 on this key's free tier from the first call, so there is no
> quota for even one scored evaluation. Flash clears every accuracy target with
> margin, which makes the comparison a nice-to-have rather than a decision input.
> Recorded here as a gap rather than quietly dropped from the spec.

## Commands

```bash
python -m app                               # the web app on http://127.0.0.1:8000
python eval/score.py                        # score extraction against the gold set
python eval/sweep_check.py                  # prove pass 2 recovers what pass 1 missed
python -m app.pipeline <transcript.txt>     # ingest → extract → resolve → store, no UI
pytest                                      # 277 unit and end-to-end tests
```

---

## Reproduce the demo

Everything the demo uses is committed. `demo/` holds a synthetic standup — a
fake company, fake people, `.test` addresses — written against `spec.md` §15 and
seeded so that every behaviour worth showing has something to exercise it.

```bash
python -m app          # then open http://127.0.0.1:8000
```

On the upload page:

| Field | Value |
|---|---|
| Transcript | `demo/transcript-video.txt` |
| Roster | `demo/roster.json` |
| Meeting date | anything — `2026-08-13` is the date the transcript states |
| Title | anything |

The transcript is a 15-minute standup: 54 lines, four people on the roster and
one who is deliberately not.

**The roster is not optional in practice.** Upload the wrong one and every owner
resolves to `UNRESOLVED`, because the system refuses to map a name it cannot
find to a person it merely suspects. That is the intended behaviour and it is
easy to mistake for a bug.

### What you should see

**Eleven to thirteen action items**, sorted weakest-confidence first. The count
varies between runs — the model is not deterministic, and the recall sweep
sometimes finds a twelfth or thirteenth commitment the first pass phrased
differently. Everything below is stable across runs:

- **One `UNRESOLVED`** — Karthik, mentioned at `00:04:00` and given work at
  `00:04:28`, deliberately absent from the roster. He scores lowest, so he sorts
  to the top of the list. His Approve control is disabled; every other item
  approves normally. Name someone in the dropdown and it unlocks
- **`Speaker 4`** resolved to Divya Nair from her self-introduction at
  `00:05:26`, with confidence capped because the owner was inferred rather than
  named
- **A commitment made in Hindi** at `00:09:18` — *"bilkul simple fix hai, main
  isko aaj shaam tak sort kar dunga"* — extracted as a stale-cache-key fix.
  Nothing restates it in English anywhere in the transcript, so the extraction
  came from the Hindi
- **Relative dates resolved** against the meeting date: `tomorrow`,
  `end of day today`, `today`, `Monday`, `next Friday`, `the twentieth`,
  `the twenty second`
- **Four things correctly *not* extracted** — the webhook alerting already
  shipped at `00:08:44`, the Postgres 16 decision at `00:10:11` (it belongs in
  `decisions`, not `action_items`), the Celery-to-Temporal idea nobody accepted
  at `00:11:26`, and the coffee machine that Priya explicitly rules out at
  `00:03:45`

> **One date it refuses to resolve, on purpose.** `aaj shaam tak` — *"by this
> evening"* — comes back as **no date**, with a warning. The extractor read the
> Hindi correctly; the date resolver is English-only and would rather say
> nothing than guess a deadline. Same principle as `UNRESOLVED`: fail visibly
> rather than quietly. Code-switched *extraction* works; code-switched *date
> parsing* does not, and the two claims are kept separate.

### Creating issues for real

`DRY_RUN=true` is the default and the whole flow works without a GitHub token —
approvals are recorded, audit rows written, and the review screen shows the
exact issue that would be posted. To create real ones, set `DRY_RUN=false`,
`GITHUB_TOKEN` and `GITHUB_REPO` (a **sandbox** repo), then **restart the app** —
`.env` is read once at startup.

To prove duplicate suppression, upload the identical file a second time. It
short-circuits before extraction, creates nothing, and anything rejected stays
rejected.

**Expect the created issue to arrive without its labels or assignee.** The
payload preview shows `meeting-action`, `due:YYYY-MM-DD` and a GitHub username,
but `demo/roster.json` names people who do not exist — GitHub rejects an
assignee who is not a collaborator with a 422, and `spec.md` §10 chooses to
retry with title and body alone rather than lose the item over a label. Put a
real username in the roster and both stick. The gap between the preview and the
issue is that rule firing, not a mismatch between what is shown and what is
sent.

> **Note on the cache.** Extractions are cached by transcript *and* meeting
> date, so a second run of the same pair returns instantly and costs no API
> call. Change the meeting date to force a genuine live run — useful if you want
> to watch the elapsed counter rather than take the latency figure on trust.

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
  review UI ──── weakest items first · edit · reject · approve
        │
        ▼
  THE GATE ───── ApprovedItem, constructed only after an audit row exists
        │
        ▼
  github.py ──── recap issue + child issues, or a dry-run preview
```

## See it work

Recorded against the live app with Claude in Chrome. Full-size files in
[`docs/gifs/`](./docs/gifs/).

**The happy path** — upload, watch the elapsed counter, review the record,
approve.

![Upload through to approval](./docs/gifs/happy-path.gif)

**Editing an owner** — the off-roster name resolves to `UNRESOLVED`, its Approve
control is disabled, and picking a real owner releases it. Every other item on
the page stays approvable throughout.

![Editing an unresolved owner](./docs/gifs/edit-owner.gif)

**Rejecting a weak item** — it greys out rather than disappearing, and keeps an
`[Undo]`, so a mis-click during a live demo isn't fatal.

![Rejecting an item](./docs/gifs/reject-item.gif)

**Re-running the same file** — the banner says it's already processed, no
extraction runs, and nothing duplicates.

![Re-run showing no duplicates](./docs/gifs/rerun-no-duplicates.gif)

---

### Four decisions worth calling out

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

**The approval gate is enforced against the database, not the UI.**
`github.create_issue()` accepts only an `ApprovedItem`, a frozen dataclass
carrying the `audit_id` of the row recording its approval — and before doing
anything it asks SQLite whether that row exists, whether its action really is
`approved`, and whether the payload belongs to the item that row approved. That
last check reads the item's fingerprint back out of the database and looks for
its hidden marker in the body, rather than trusting an `item_id` the caller
supplied, so a payload swapped after approval is caught too. Python cannot make
a constructor private; what it can do is make the forgery useless, because
`audit_log` is append-only and nobody can fabricate an approval in it.

The check runs **before** the dry-run branch, deliberately. Everything here is
built and demonstrated with `DRY_RUN=true`; a gate that sat after that branch
would be absent in exactly the mode nobody exercises, and every test would still
pass. `tests/test_approval_gate.py` forges an `ApprovedItem` three ways *in dry
run* and asserts each is refused with no HTTP call attempted.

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
| Unapproved actions | 0 | **0** | PASS — see below |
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
| 3 | Close the loop — review screen, approval gate, GitHub | ✅ |
| 4 | Evidence — GIFs, design pass, measured latency | ✅ |
| 5 | Deliverables — README, presentation, demo video, Drive folder | ✅ |
| 6 | Buffer — audio, then code-switched speech | not attempted |

Phase 3 ships no visual polish. That is the phase boundary, not an omission —
the design pass runs over a screen whose flow already works, in Phase 4.

**Phase 6 was not attempted, and that was the plan.** `CLAUDE.md` rule 7 gates
every stretch goal behind all seven metrics passing. They pass — but audio
ingest and a scored code-switching set are each a day's work done properly, and
half of either would have been worth less than a finished build. The stretch
goals are listed in §18 of `spec.md` in the order I would pick them up.

The §13 clause carried over from Phase 2 is now closed: the runtime checks on
`create_issue` exist and are tested three ways, and the placeholder test that
stood in for them is gone.

## It has been run for real

Most of this README's numbers were measured with `DRY_RUN=true`. The side
effect was not. On 6 Aug the flag was flipped against a sandbox repo and the
loop was driven end to end: **[four live issues](https://github.com/sblisztomaniac/meeting-assistant-sandbox/issues)**
— one recap plus three children — created from `demo/transcript.txt` after
rejecting the weakest item and editing one owner. Re-uploading the identical
file afterwards produced zero new rows and zero new issues. Full transcript of
that run, with both issue-list captures, is in
[`docs/real-run-evidence.md`](./docs/real-run-evidence.md).

**Going live immediately paid for itself.** Crash-safe adoption — `spec.md`
§10's guard against creating a duplicate when the process dies between GitHub
accepting an issue and SQLite recording its URL — was **silently a no-op.**
`_find_by_marker` searched with `repo:{repo} in:body "{marker}"`, and GitHub's
search API now rejects any query lacking an explicit `is:issue` qualifier. Every
search returned HTTP 422; the `except GitHubError` branch treats a failed search
as "proceed and create", which is right for a rare outage and catastrophic when
it fires every time. The fake remote in `tests/test_github_integration.py`
matches on path and never validated query syntax, so all 277 tests stayed green
while the layer did nothing.

Fixed by adding `is:issue`, then re-verified with the crash simulation itself:

```sql
-- after issue #2 existed for item 5, simulate losing the URL
UPDATE action_items SET status='pending', github_issue_url=NULL WHERE id=5;
```

Re-approving through the UI reported *"Existing issue adopted"* and the repo
stayed at four issues. Before the fix the same simulation would have created a
fifth — a duplicate neither local idempotency layer could catch, because both
only know about their own database.

This is the argument for the phase existing at all. A test double cannot settle
what a real API does, and the only defect that could have cost the
duplicate-suppression metric was invisible to a green suite.

### Reproducing it

Set `DRY_RUN=false`, `GITHUB_TOKEN` (fine-grained PAT, Issues read & write) and
`GITHUB_REPO` to a **sandbox** repo, then approve one item.
