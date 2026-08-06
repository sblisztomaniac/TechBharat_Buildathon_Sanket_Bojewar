# Phase 4 — /verify report

**Date:** 6 Aug 2026
**Surface:** the web app on `http://127.0.0.1:8000`, `DRY_RUN=true`, driven through Chrome (Claude in Chrome) plus direct `curl` probes against the running server.
**Fixture:** `demo/transcript.txt` + `demo/roster.json` (see §1 for why this file exists).

Startup banner confirmed the mode for every run in this report:

```
Agentic AI Meeting Assistant · DRY RUN — nothing will be created · target sblisztomaniac/meeting-assistant-sandbox
```

---

## 1. Happy path — upload → extract → review → decide → audit

Uploaded `demo/transcript.txt` + `demo/roster.json`, meeting date pre-filled to today, through the browser.

| Step | Result |
|---|---|
| Upload → processing page | Live elapsed-seconds counter, polls `/meeting/{id}/status`, stage labels (`Extracting` → `Recall Sweep`) — as spec'd |
| Extraction completed | **51.0s**, 17 action items, 4 decisions, 3 open questions, 4 risks, 2 low-confidence items, 1 unresolved owner |
| Redirect | Automatic, straight to the review screen on completion |
| Edit an owner | Changed "Chase the staging disk issue" from Imran Sheikh → Rahul Verma via the dropdown, **Save edits** → `Saved: owner_resolved.` confirmed in the flash banner and in SQLite |
| Reject a weak item | Rejected the lowest-confidence card (0.35, "widget accessibility audit") → card greys out, shows `Rejected — not created, and it stays rejected on a re-run.`, offers **Undo** |
| Approve all remaining | Confirmation screen listed all 16 approvable items with resolved owner/date/confidence, correctly **skipped** the just-rejected item under "Skipped" → confirmed `16 approved (simulated — DRY_RUN)` |
| Audit page | Reverse-chronological, evidence shown per row, filterable by action (`approved`, `dry_run_previewed`, `edited`, `extracted`, `rejected`); every `dry_run_previewed` row paired with a preceding `approved` row |

**Verdict: PASS.** The full Phase 3 flow works end to end exactly as `spec.md` §16 describes.

---

## 2. The approval-gate probe — POSTing around the disabled button

The instruction was specific: don't just click through the UI — try to approve an `UNRESOLVED` item (the seeded "Karthik" item, not on `demo/roster.json`) by POSTing the approve endpoint directly, the way someone bypassing a disabled control in devtools would. If the server accepts it, the gate is cosmetic.

**Probe A — bare POST, no body** (`curl -X POST .../items/5/approve -d ""`, with only a reviewer cookie):

```
303 See Other → err=This item's owner is UNRESOLVED. Pick an owner before approving...
```

Item stayed `pending`. No `approved` audit row. **Gate held.**

But the DB told a second story. Before any fix, this same probe left item 5 with `title=''` and `owner_resolved=''` — the `UNRESOLVED` sentinel and the extracted title were both silently wiped, even though the approval itself was correctly refused. Root cause: `web.approve()` calls `approval.edit_item()` with whatever the POST body yields *before* it calls `approve_item()`. A normal browser submission always carries the current values (the form pre-fills every input), so this path is invisible in normal use — but a bare POST computes `title=""`, `owner_resolved=""` from the empty body, and `store.update_item()` writes those blanks unconditionally. The gate that matters (§5's runtime check) held; a secondary one didn't exist.

**Fix applied** (`app/approval.py::edit_item`): refuse an edit that would blank `title` or `owner_resolved`, the same way the module already refuses other invalid decisions — `raise ApprovalRefused(...)`, caught by the existing route handlers, surfaced as a flash error. Added `tests/test_a_request_that_bypasses_the_form_cannot_blank_title_or_owner` to `tests/test_approval_gate.py`. Full suite re-run: **277 passed.**

Re-ran the probe against the fixed server, plus two more:

**Probe A (re-run)** — bare POST, no body:
```
303 See Other → err=Title cannot be blank.
```
Item unchanged, `pending`, title and owner intact.

**Probe B** — POST reproducing the form's own current values (`owner=UNRESOLVED`, the literal value the "— select… —" option carries), simulating someone clicking Approve without touching the dropdown:
```
303 See Other → err=This item's owner is UNRESOLVED. Pick an owner before approving...
```
Correctly refused — no title/owner corruption this time either, since the submitted values matched what was already stored.

**Probe C** — POST supplying a real owner via `owner_other=Karthik` (the legitimate off-roster free-text field) in the *same* request:
```
303 See Other → msg=Approved. DRY_RUN=true, so nothing was created.
```
This **is not a bypass** — it's the designed "resolve, then approve" path (`spec.md` §6: "the box wins when it has content, which is how someone off the roster gets named without any JavaScript"). Approving after supplying an owner is the intended behaviour; the gate is specifically about approving *while* unresolved, and that held in A and B.

**Probe D** — approve with no reviewer cookie at all:
```
303 See Other → err=Set a reviewer name before deciding anything — every approval is stamped with who made it (spec.md §11).
```
Anonymous approval correctly refused.

Cross-checked the database after each probe: `audit_log` gained only the rows a legitimate approval would produce (`approved` immediately followed by `dry_run_previewed`, both stamped with the actor), no `issue_created` row anywhere, `action_items.status` only ever moved to `approved` when an audit row backed it.

**Verdict: PASS, after one fix.** The layer-3 runtime gate (`spec.md` §5) was never bypassable — no unauthorized issue was ever at risk. The defect was adjacent: an unrelated code path could corrupt review-screen data as a side effect of a malformed direct POST. `grep -r "import github"` still finds it only in `app/approval.py`.

---

## 3. Regression check

```
$ pytest -q
277 passed
```

(276 pre-existing + 1 new: `test_a_request_that_bypasses_the_form_cannot_blank_title_or_owner`.)

---

## 4. Not covered here

- Duplicate-suppression and real GitHub issue creation — exercised in the Phase 4 "real run" against the sandbox repo (`DRY_RUN=false`), reported separately in [`docs/real-run-evidence.md`](./real-run-evidence.md).
- Latency on the full demo transcript — the 51.0s extraction above is one data point; the target (<180s) is restated in `docs/real-run-evidence.md` and this session's summary.

**Update from that run:** the real run against the live GitHub API surfaced a second, more significant defect than anything this DRY_RUN-only pass could reach — the crash-safe issue-adoption search (`spec.md` §10) was silently a no-op because its query was missing a qualifier GitHub's search API now requires, so every search 422'd and fell through to "create anyway." Full details, the fix, and the re-verification (simulated crash → re-approve → adopts the existing issue, no duplicate) are in `docs/real-run-evidence.md` §2. Nothing in this section's DRY_RUN-only testing could have found it — the fake remote in `tests/test_github_integration.py` doesn't validate query syntax the way GitHub's real API does, which is exactly why the "real run" step exists as a separate check.
