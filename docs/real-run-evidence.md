# Phase 4 — real run against the sandbox repo

**Date:** 6 Aug 2026
**Repo:** [`sblisztomaniac/meeting-assistant-sandbox`](https://github.com/sblisztomaniac/meeting-assistant-sandbox) (public, empty at the start of this run — 0 open issues)
**Config:** `DRY_RUN=false`, real `GITHUB_TOKEN` + `GITHUB_REPO`, LIVE banner confirmed in the app header.

---

## 1. Process → approve → real issues appear

Uploaded `demo/transcript.txt` + `demo/roster.json` (17 items extracted, cached from the Phase 4 verify run — 0.0s). Rejected the weakest item, edited one owner, then approved three items individually (not the whole batch, to leave "approve the rest" for later) via **Create the issue**. Those three produced issues #2–#4; #1 is the recap, which the run generates rather than the reviewer approving.

**Issue list — first capture, right after approval:**

| # | Title | URL |
|---|---|---|
| 1 | Meeting Recap — 2026-08-06 — transcript | https://github.com/sblisztomaniac/meeting-assistant-sandbox/issues/1 |
| 2 | Get the on-call runbook updated for the new region (Karthik, off-roster) | https://github.com/sblisztomaniac/meeting-assistant-sandbox/issues/2 |
| 3 | Handle the customer email once rate limiting is live | https://github.com/sblisztomaniac/meeting-assistant-sandbox/issues/3 |
| 4 | Chase the staging disk issue (owner edited Imran → Rahul before approval) | https://github.com/sblisztomaniac/meeting-assistant-sandbox/issues/4 |

Recap-first-then-children ordering held: issue #1 was created before #2–#4, and its body was updated afterward with the checklist (confirmed via the `recap #1` link on the review screen and the review screen's item count `3 created`).

Issues #3 and #4 came back **without labels or an assignee**, while #2 kept its labels. This is `spec.md` §10's documented degrade-once-on-422 behaviour, not a bug: `demo/roster.json`'s GitHub usernames (`rahulverma`, `divyanair`, …) are fictional and aren't real collaborators on the sandbox repo, so GitHub rejected the assignee with a 422 and `_create_issue_at_remote` retried bare (title + body only) rather than losing the item. Confirmed in the audit log's `issue_created` payload — the two bare issues just carry no `warning` because the *assignee* rejection, unlike the *search* one below, isn't currently surfaced as a warning string. (Worth a `warning` message here too, but it doesn't affect correctness — the alternative, given `spec.md` §10, is losing the whole item over a label.)

## 2. A real defect the fake remote couldn't catch — crash-safe adoption was silently a no-op

Creating issue #1 (the recap) logged this in the audit trail:

```
duplicate search unavailable (GET https://api.github.com/search/issues → HTTP 422:
{"message":"Query must include 'is:issue' or 'is:pull-request', ...
```

`app/github.py::_find_by_marker` built its query as `repo:{repo} in:body "{marker}"` — GitHub's search API now requires an explicit `is:issue` (or `is:pull-request`) qualifier, or it 422s the whole call. Every single search therefore failed, and the `except GitHubError` branch treats a failed search the same as "proceed and create" — which is the right fallback for a *rare* outage, but here it fired on **every** call, silently turning the crash-safe adoption layer (`spec.md` §10) into a no-op. `tests/test_github_integration.py`'s fake remote matches on path only and doesn't reproduce GitHub's real query validation, so the suite was green while this was broken — exactly the gap the README's own "Going live" section warned about ("a fake remote cannot settle" this).

**Fix:** added `is:issue` to the query in `app/github.py::_find_by_marker`. Confirmed against the real API directly before touching the code:

```
current query (as shipped):     422 "Query must include 'is:issue' or 'is:pull-request'"
with is:issue qualifier added:  200, 3 hits
```

**Re-verified with the exact crash simulation the README suggests:**

```sql
-- after issue #2 existed for item 5 (Karthik / on-call runbook)
UPDATE action_items SET status='pending', github_issue_url=NULL WHERE id=5;
```

Re-approved item 5 through the UI → **"Existing issue adopted."** GitHub issue count stayed at 4 (checked via the API before and after). Before the fix, this same simulation would have created a 5th issue — a real duplicate that neither local idempotency layer could have caught, because both only know about their own database.

`pytest -q` after the fix: **277 passed** (unchanged — this defect was never covered by the test double, and adding real-API coverage isn't practical for a unit suite; the regression protection here is this document plus the corrected query).

## 3. Re-run — zero duplicates

Re-uploaded the **identical** `demo/transcript.txt` + `demo/roster.json`, same meeting date and (default) title.

```
Already processed on 06 Aug 13:56:44 — showing the existing record.
No extraction ran, no items were re-created, and anything you rejected before is still rejected.
```

**Issue list — second capture, after the re-run:**

| Metric | Before re-run | After re-run |
|---|---|---|
| `action_items` rows (DB) | 17 | **17** (unchanged) |
| `meetings` rows (DB) | 1 | **1** (unchanged) |
| GitHub issues (API) | 4 | **4** (unchanged) |

Zero new rows, zero new issues, on both the DB-level fingerprint check and the GitHub-remote marker check now that §2's fix is in.

## 4. What's left in the sandbox repo

4 issues remain (1 recap + 3 children) as a live, inspectable artifact — left as-is rather than cleaned up, since the sandbox repo exists precisely to hold exactly this.
