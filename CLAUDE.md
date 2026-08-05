# Agentic AI Meeting Assistant

Reads a meeting transcript, extracts decisions and action items with owners and
real dates, and creates GitHub issues **after a human approves each one**.

Built for the TechBharat Buildathon, Use Case B. Scored against seven metrics.

- `brief.md` — the graded requirements. **Frozen. Never edit.**
- `spec.md` — all build decisions. Read before writing code.

## Commands

```bash
python -m app              # run the web app on :8000
python eval/score.py       # score extraction against the gold transcript
pytest                     # unit tests
```

## Rules

1. **Python only.** No TypeScript, no Next.js, no frontend framework. Server-rendered
   Jinja2 templates.
2. **No new service dependencies.** SQLite on disk, one LLM provider, one tracker.
   Nothing that needs a container, a broker, a daemon or a second process to run.
   A judge must get this working with `pip install -r requirements.txt`.
3. **The eval harness comes before features.** `eval/score.py` is built and printing
   numbers before any UI or integration work starts.
4. **Nothing reaches the GitHub API except through `ApprovedItem`.** Its constructor is
   private to the approval handler. No other module imports `github`.
5. **Cache every extraction to `.cache/`.** API credits are limited. Re-running the
   scoring code must not cost a call — only a changed prompt should.
6. **Stop at the phase boundary.** Build the phase you were asked for, check it against
   its done-when list in `spec.md` §17, and report back. Do not continue into the next
   phase.
7. **No stretch goals until all seven metrics pass** on the gold transcript.
