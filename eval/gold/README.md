# Gold set — **synthetic stand-in**

The real gold transcript and labels are released at kickoff. Until they land,
this directory holds a synthetic meeting written for the purpose so that
`eval/score.py` has something to grade and the tuning loop can start.

**These numbers are not the graded numbers.** Anything the README reports from
this set is labelled as such.

## Swapping in the real gold set

1. Drop the real transcript and labels into this directory.
2. Update `manifest.json` to point at them and set the real meeting date.
3. If the labels are not JSON — CSV, a markdown table, different key names —
   `eval/load_gold.py` already handles those. If it raises `GoldFormatError`,
   the message names the missing column; add the spelling to `_TITLE_KEYS`,
   `_OWNER_KEYS` or `_DUE_KEYS`. That file is the only thing that changes.

## What this transcript deliberately contains

Written against `spec.md` §15, so every demo beat and every failure mode has
something to exercise it.

| Seeded | Where | Why |
|---|---|---|
| Unresolvable owner | Vikram, `00:05:04` | Not on the roster. Must fail loudly as `UNRESOLVED`, not silently drop. |
| Generic speaker label | `Speaker 5`, self-identifies at `00:03:48` | Owner must be inferred from context, and confidence capped at 0.7. |
| Weak aspirational item | caching layer, `00:03:22` | Must be extracted at low confidence, not dropped. The item to reject on camera. |
| Firm commitment | duplicate-charge fix, `00:01:32` | The unambiguous high-confidence baseline. |
| Code-switched line | `00:09:44` | Hindi/English in one sentence, then restated in English. Stretch-goal story. |
| Relative dates | throughout | `tomorrow`, `this Friday`, `next Friday`, `Monday`, `Tuesday next week`, `in two weeks`, `by the fifteenth`, `end of the month`, `end of the quarter`, `EOD today`. |
| Completed work | apology emails, `00:00:57` | Past tense. Extracting it is a precision error. |
| Decision without work | Postgres 16, `00:05:40` | Belongs in `decisions`, not `action_items`. |
| Unowned hypothetical | feature flags, `00:10:27` | Explicitly not assigned. Extracting it is a precision error. |
| Unresolved question | hiring, `00:10:44` | Belongs in `open_questions`. |

Meeting date is **Tuesday 4 August 2026**, which fixes every relative date:

| Spoken | Resolves to |
|---|---|
| EOD today | 2026-08-04 |
| tomorrow | 2026-08-05 |
| this Friday | 2026-08-07 |
| Monday | 2026-08-10 |
| Tuesday next week | 2026-08-11 |
| Thursday next week | 2026-08-13 |
| next Friday | 2026-08-14 |
| by the fifteenth | 2026-08-15 |
| in two weeks | 2026-08-18 |
| end of the month | 2026-08-31 |
| end of the quarter | 2026-09-30 |

20 labelled action items. No real meeting, no real people, no real company.
