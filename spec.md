# SPEC — Agentic AI Meeting Assistant

**Requirements source:** [`brief.md`](./brief.md) — the frozen grading contract. This file holds build decisions only. Where the two disagree, `brief.md` wins.

**Author:** Sanket Bojewar · TechBharat Buildathon Cohort #2 · Use Case B
**Status:** decided via spec interview (23 decisions, 6 rounds), pre-implementation

---

## 1. Guiding principle

Seven metrics are scored. Four — zero unapproved actions, duplicate suppression, sub-3-minute latency, audit log — are **architectural**: free if designed in on day one, expensive to retrofit. Three — recall ≥80%, precision ≥75%, owner accuracy ≥85% — are a **tuning loop** that only converges if there's a scoring harness to tune against.

Therefore: build the eval harness before the feature work, and put the approval gate in the type system rather than in the UI.

---

## 2. Stack

| Layer | Choice | Rationale |
|---|---|---|
| Language | Python 3.12 | The only language I can debug unaided at hour 30 |
| Web | FastAPI + Jinja2 server-rendered HTML | Streamlit re-runs on every interaction, which breaks an editable approve/reject list and looks like a prototype on camera |
| Storage | SQLite | Idempotency and audit log need persistence; zero setup |
| **LLM** | **Gemini 2.5 Flash via `google-genai`** | Free tier, generous limits, native structured output. See §3 |
| Extraction | Native structured output → Pydantic | Schema validated at the SDK layer, not by hand-parsing JSON |
| Integration | GitHub Issues (REST) | FAQ: *"one deep, reliable integration beats four shallow ones"* |
| Transcription | Deferred | Phase 6 only — see §17 |

**Hard constraints:** no TypeScript/Next.js. No new service dependencies. No stretch goals until every must-have metric passes on gold.

---

## 3. Provider strategy

**Primary: Gemini 2.5 Flash, free tier.** Nothing is written yet, so starting free costs nothing — there is no migration to pay for. Flash's free limits comfortably exceed the ~40 runs this build needs, and it supports native structured output against a Pydantic schema.

**Comparison, once, at the end:** run the tuned prompt through **Gemini 2.5 Pro** on the gold transcript and record both scores. Pro's free limits are too tight for the tuning loop but fine for a single evaluation.

**Fallback:** $4.26 of Anthropic API credit is available. If Gemini stalls below target, run gold through Claude Sonnet 5 (~20 runs affordable) and decide with numbers.

### The provider seam

All model access goes through one file exposing one function:

```python
# app/extract.py
def extract(transcript: str, meeting_date: date) -> MeetingRecord: ...
```

Nothing else in the application imports a model SDK. Swapping providers is a one-file change. The seam costs ten minutes and is what makes the bake-off cheap.

Expected shape (**verify against current `google-genai` docs before writing**):

```python
response = client.models.generate_content(
    model="gemini-2.5-flash",
    contents=transcript,
    config={
        "system_instruction": EXTRACTION_PROMPT,
        "response_mime_type": "application/json",
        "response_schema": MeetingRecord,
    },
)
record = response.parsed
```

### Schema failure handling

Free models adhere to schemas less reliably than frontier models. On a validation error: **retry once**, feeding the validation error back and asking for a corrected response. If the retry also fails, **stop and surface the raw response**. Never salvage partial output — silently dropping items is invisible recall loss, which is the metric weighted highest.

### Cost rules

- Cache every extraction to `.cache/{file_sha}_{prompt_sha}.json`
- Iterating the matcher or scoring code re-reads cache — zero API calls
- Only a genuine prompt change triggers a new call

---

## 4. Data model

### Pydantic (extraction contract)

```python
class Priority(str, Enum):
    high = "high"; medium = "medium"; low = "low"

class ActionItem(BaseModel):
    title: str                      # imperative, <100 chars
    description: str
    owner_raw: str                  # as spoken: "Priya", "Speaker 2"
    due_date_raw: str | None        # as spoken: "next Friday"
    priority: Priority
    confidence: float               # 0.0–1.0, model self-rated
    evidence: str                   # verbatim transcript excerpt
    evidence_speaker: str | None

class MeetingRecord(BaseModel):
    executive_summary: str
    decisions: list[str]
    open_questions: list[str]
    risks: list[str]
    action_items: list[ActionItem]
```

Resolution happens **after** extraction, in Python. `owner_resolved`, `due_date` (ISO), `fingerprint` and `source` are derived, not model outputs. The model's job is reading the transcript; Python's job is resolving identities and dates. Both independently testable.

### SQLite

| Table | Key columns |
|---|---|
| `meetings` | `id`, `file_sha256` (unique), `title`, `meeting_date`, `uploaded_at`, `raw_transcript`, `record_json` |
| `action_items` | `id`, `meeting_id`, `fingerprint` (unique), `title`, `description`, `owner_raw`, `owner_resolved`, `due_date`, `priority`, `confidence`, `evidence`, `status`, `github_issue_url`, `error`, `source` |
| `roster` | `id`, `meeting_id`, `name`, `aliases`, `email`, `github_username` |
| `audit_log` | `id`, `ts`, `actor`, `action`, `item_id`, `meeting_id`, `payload_json`, `evidence` |

`status` ∈ `pending` · `approved` · `rejected` · `created` · `failed`
`source` ∈ `primary` · `sweep`

---

## 5. Pipeline

```
upload: transcript + roster + meeting_date
   │
   ├─► sha256(transcript) ──► seen before? ──► load stored record, skip extraction
   │
   ▼
ingest.py    parse txt / vtt / srt → [{speaker, ts, text}]
   │
   ▼
extract.py   PASS 1: structured extraction → MeetingRecord
             PASS 2: recall sweep — transcript + items already found,
                     asked only "what commitments were missed?"
                     new items merged with source="sweep"
   │
   ▼
resolve.py   owners → roster lookup      (§6)
             dates  → anchored to meeting_date  (§7)
             fingerprint = sha256(meeting_id + owner_resolved + normalize(title))
   │
   ▼
store.py     upsert by fingerprint; previously-rejected items stay rejected
   │
   ▼
review UI    sorted by confidence ASC — weakest first
   │         edit · reject · approve-the-rest
   ▼
THE GATE     ApprovedItem constructed only by the approval handler,
             only after an audit row is written
   │
   ▼
github.py    issue per item · then parent recap issue   (or dry-run preview)
```

### The approval gate

`github.create_issue()` accepts **only** an `ApprovedItem` — a frozen dataclass whose constructor is private to the approval handler and cannot be built without first writing an audit row. There is no other code path from the application into the GitHub API.

"Zero unapproved actions" is a property of the type system, not of developer discipline.

**Verification:** grep for any import of `github` outside the approval handler. Must return nothing. Covered by a unit test (§13).

---

## 6. Owner resolution

**Roster** is uploaded alongside the transcript — CSV or JSON with `name`, `aliases[]`, `email`, `github_username`.

Matching order: exact name → alias → case-insensitive first name (only if unambiguous within the roster) → `UNRESOLVED`.

**Unresolved behaviour:** the item renders with a red `UNRESOLVED` badge and its approve control is **disabled**. Other items approve normally. Fails loudly without holding the batch hostage — and it's the demo beat for *"edit one owner."*

**Speaker labels:** named labels map straight to the roster. Generic labels (`Speaker 2`) are resolved by asking the model to infer identity from conversational context — self-introductions, being addressed by name — and any item whose owner came from an inferred speaker is capped at `confidence ≤ 0.7` and tagged in the UI.

---

## 7. Date resolution

Meeting date is a **required field on upload**, pre-filled from file mtime, editable before submit. A dedicated pass converts `due_date_raw` → ISO date anchored to it.

Handled: `next Friday`, `end of the quarter`, `EOD`, `tomorrow`, `in two weeks`, `by the 15th`, bare weekdays. Unresolvable → `due_date = None`, shown as `no date`, still approvable.

Demo beat: change the meeting date and show every relative date shift.

---

## 8. Confidence

Model self-rates 0.0–1.0 in the same structured call. Used for exactly two things:

1. **Sort order** — review list ascending, weakest first
2. **A flag** — below 0.6 gets a `low confidence` chip

Nothing is auto-suppressed. Recall (80%) outweighs precision (75%), so the extractor stays permissive and the **human** filters.

**Extraction boundary:** anything resembling future work becomes an item. *"We should probably look into X"* is extracted at low confidence rather than dropped.

---

## 9. Idempotency

Two independent layers:

1. **File level** — `sha256(raw_transcript)`. Identical re-upload short-circuits before extraction. This is the judge's literal test.
2. **Item level** — `fingerprint = sha256(meeting_id + owner_resolved + normalize(title))`. Catches near-duplicates when a file is re-uploaded with edits.

**Rejections persist by fingerprint.** A re-run recognises a previously-rejected item, marks it rejected, and never re-enters it into the queue. Idempotency covers *no duplicate human work*, not just *no duplicate issues*.

---

## 10. GitHub integration

**Per action item:**

| Field | Value |
|---|---|
| Title | item title |
| Body | description · owner · due date · priority · confidence · verbatim excerpt · link to recap |
| Labels | `meeting-action`, `due:YYYY-MM-DD`, `priority:<level>` |
| Assignee | resolved `github_username` |

GitHub Issues has no native due-date field, so the date lives in a label — queryable, visible, REST-only.

**Recap issue:** one `Meeting Recap — <date>` issue with the executive summary, decisions, open questions and risks, plus a checkbox list linking every child item. Delivers the recap beat while staying on one integration.

**Partial failure:** creation continues past an error. Each item stores its own status plus issue URL or error text. A re-run recognises successes as duplicates and offers only failures again.

**Dry-run mode:** `DRY_RUN=true` in `.env`. Approval still runs, audit rows are still written, and the UI shows the **exact payload that would be posted**, clearly marked as simulated. Lets a judge see the entire flow with zero credentials, and keeps my own test runs out of a real repo.

Target repo is always a **sandbox repo**, per the constraints.

---

## 11. Audit log

One row per **side effect** and per **human decision**, each carrying source evidence:

`ts · actor · action · item_id · payload_json · evidence`

Actions: `extracted`, `edited`, `approved`, `rejected`, `issue_created`, `issue_failed`, `dry_run_previewed`.

Answers all three clauses of requirement 9 — what the agent did, what it was based on, who approved it — without burying the judge in per-call noise.

**Approver identity:** reviewer name set once per session (prompt on first load, session cookie), shown in the header, stamped on every decision row.

---

## 12. Eval harness — built first

`eval/score.py` loads the gold transcript and labels, runs the pipeline, prints:

```
recall     0.84  (21/25)   target ≥0.80  PASS
precision  0.78  (21/27)   target ≥0.75  PASS
owner acc  0.86  (18/21)   target ≥0.85  PASS
date res   0.90  (9/10)    target ≥0.90  PASS
latency    38s             target <180s  PASS
```

plus explicit **matched / missed / invented** lists.

**Matching is deterministic:** resolved owner must match, normalized title must clear a token-overlap threshold. Near-misses printed for manual review, never silently counted.

Deterministic matters more than semantic here: a non-deterministic matcher means a 3-point move might be the matcher rather than the prompt — which poisons the tuning loop the whole plan rests on.

Baseline recorded in the README before tuning starts. Final table compares Flash / Pro (/ Sonnet if used).

---

## 13. Tests

Unit tests for the four **deterministic scored behaviours** only — roughly 20 tests:

1. **Date resolution** — each supported relative form against a fixed meeting date
2. **Fingerprint stability** — same item, different phrasing/casing → same fingerprint
3. **Idempotency** — same file twice produces zero new items and zero new issues
4. **The approval gate** — `create_issue` cannot be called without an `ApprovedItem`; no module outside the approval handler imports `github`

Everything else is covered by the eval harness or verified manually. These four are exactly what judges probe, and they're the regressions that would silently cost a metric.

---

## 14. Running it

Judges run it **locally**:

```bash
git clone <repo> && cd <repo>
pip install -r requirements.txt
cp .env.example .env      # add GEMINI_API_KEY; GITHUB_TOKEN optional
python -m app
```

`.env.example` documents every variable. With `DRY_RUN=true` and no GitHub token, the full flow still works end to end. No hosting to expire, no keys in public, and the README carries the setup — which it needs to anyway as a graded artifact.

---

## 15. Demo assets

**Synthetic transcript**, ~40 minutes of realistic standup, written for the demo and deliberately seeded with:

- one **unresolvable owner** (someone not on the roster)
- one **relative date** (`next Friday`)
- one **weak aspirational item** to reject on camera
- one **clear firm commitment**
- one **code-switched line** (English + Hindi), for the stretch-goal story

Every beat in the brief's suggested narrative is then rehearsable. Claude Code drafts it; I edit for messiness.

Demo video follows the brief's own narrative: unseen transcript → structured record → edit one owner → reject one weak item → approve the rest → tickets appear → re-run, nothing duplicates.

Evidence captured as GIFs via Claude in Chrome, embedded in the README and uploaded to Drive.

---

## 16. Phases

Each phase has an explicit **done-when** checklist. A build session stops at the end of its phase and reports back — it does not roll into the next one. After each phase, spawn Explore subagents to verify the checklist against the code before moving on.

### Phase 0 — Setup · *Wed 3–5 PM*

**Build:** repo, `CLAUDE.md`, `.env.example`, folder skeleton, `app/models.py`

**Done when:**
- Public repo contains `brief.md`, `spec.md`, `.gitignore` — pushed
- `CLAUDE.md` states the locked constraints: Python only, no TypeScript/Next.js, no new services, no stretch goals until metrics pass
- `app/models.py` contains the Pydantic models from §4, field-for-field
- `.env.example` documents every variable (`GEMINI_API_KEY`, `GITHUB_TOKEN`, `GITHUB_REPO`, `DRY_RUN`)

**Not in this phase:** no logic, no API calls.

---

### Phase 1 — Foundation · *Wed 5 PM–1 AM*

**Build:** `eval/score.py` **first**, then `ingest.py`, `extract.py`, `store.py`

**Done when:**
- `python eval/score.py` runs against the gold transcript and prints all five metrics with PASS/FAIL against targets
- It also prints **matched / missed / invented** lists
- Extractions are cached to `.cache/`; a second run of the same file+prompt makes **zero API calls**
- The same file ingested twice produces **zero new rows** in `action_items`
- Baseline numbers are written into the README

**Not in this phase:** no UI, no GitHub, no owner/date resolution.

---

### Phase 2 — Accuracy · *Thu → Checkpoint 1, 11 AM*

**Build:** `resolve.py` (dates + owners), prompt tuning, unit tests

**Done when:**
- On gold: recall **≥0.80**, precision **≥0.75**, owner accuracy **≥0.85**, date resolution **≥0.90**
- All 20 unit tests from §13 pass
- An owner absent from the roster produces `UNRESOLVED` — not a crash, not a silent drop
- The recall sweep (pass 2) demonstrably adds items the first pass missed

**Not in this phase:** no UI, no GitHub.

---

### Phase 3 — Close the loop · *Thu → Checkpoint 2, 5 PM*

**Build:** FastAPI + Jinja2 review screen, `ApprovedItem` gate, `github.py`, recap issue, dry-run mode

**Done when:**
- Upload → record → review → approve → a real GitHub issue appears, end to end
- Editing an owner, rejecting an item, and approving the rest all work
- An `UNRESOLVED` item **cannot** be approved — the control is disabled
- `DRY_RUN=true` shows the exact payload and creates nothing
- Re-running the same file creates **zero duplicate issues**, and a previously-rejected item stays rejected without being re-offered
- The audit log has a row per side effect and per human decision, each with its evidence
- `grep -r "import github"` finds it only in the approval handler

**Not in this phase:** no visual polish, no audio.

---

### Phase 4 — Evidence · *Thu evening*

**Build:** nothing new.

**Done when:**
- `/verify` has been run against the running app and its report is captured
- GIFs exist for: the full happy path · editing an owner · rejecting an item · re-run showing no duplicates
- Frontend Design skill pass applied to the review screen
- End-to-end latency measured on a 45-minute transcript and confirmed **under 3 minutes**

---

### Phase 5 — Deliverables · *Fri → Checkpoint 3, 11 AM*

**Done when:**
- README contains: what it is · architecture diagram · metrics table with **real measured numbers** · model comparison (Flash vs Pro) · setup steps · embedded GIFs
- Demo video follows the brief's narrative in §B.4 of `brief.md`
- Public Drive folder holds the video and supporting docs
- Everything pushed; Checkpoint 3 met

---

### Phase 6 — Buffer · *Fri 11 AM–3 PM*

**Only start if every Phase 2 metric still passes.** In priority order: audio via Whisper → confidence-threshold suppression → code-switched Hindi/Telugu.

**Done when:** whatever was attempted leaves **all Phase 2 metrics still passing.**

**Hard rule:** if a stretch goal drops any metric below target, revert it. A scored must-have always outranks an unscored bonus.

---

## 17. Scope

**In:** txt/vtt/srt ingest · speaker attribution · structured record · action items with owner/date/priority/confidence · owner resolution with loud failure · GitHub Issues + recap issue · review screen with edit/reject/approve · two-layer idempotency · audit log · dry-run mode.

**Deferred to Friday buffer, in order:** audio via Whisper → confidence-threshold suppression → code-switched Hindi/Telugu.

**Explicitly out:** cross-meeting memory · automated follow-up · disagreement detection · meeting health analytics · live mode · Slack/Teams · OAuth.

---

## 18. Open questions for the AMA

1. **Latency:** constraints say under 5 minutes, metrics table says under 3. Building to 3 — confirm the table governs.
2. **Precision measurement point:** scored against everything extracted, or only what a human approved? Building for the stricter reading.
3. **Gold transcript format:** speakers named, generic (`Speaker 1`), or unlabelled?
4. **Roster:** is a participant list supplied with the gold transcript, or is inferring identity part of the task?

---

## 19. Risks

| Risk | Mitigation |
|---|---|
| Chasing audio early | Transcript-first is locked; audio is Phase 6 or never |
| Skipping the eval harness | It's Phase 1, before any feature work |
| Free model underperforms | Provider seam makes the swap one file; $4.26 Claude credit held in reserve |
| Free-tier throttling mid-tune | Flash limits far exceed ~40 runs; disk cache cuts calls 5–10× |
| Stretch-goal drift | Nothing in §17 "deferred" starts until all seven metrics pass on gold |
| Review UI over-polish | One screen; design pass only after the loop works end to end |
