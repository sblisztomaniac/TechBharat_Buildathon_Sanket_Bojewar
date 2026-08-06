"""The provider seam — spec.md §3. The only module that imports a model SDK.

Two passes (spec.md §5):

1. structured extraction into ``MeetingRecord``
2. a recall sweep handed the transcript plus what pass 1 found, asked only what
   was missed; new items merge in tagged ``source="sweep"``

Every result is cached to ``.cache/{file_sha}_{prompt_sha}.json``. Iterating the
matcher or the scorer re-reads that cache and costs nothing; only a genuine
prompt, model or schema change earns a new call.

On a schema validation failure: retry once with the error fed back, then stop
and surface the raw response. Never salvage partial output — silently dropping
items is invisible recall loss, and recall is the metric weighted highest.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from app.models import (
    ActionItem,
    ExtractedItem,
    ExtractedRecord,
    ItemSource,
    MeetingRecord,
    SweepResult,
)
from app.prompts import EXTRACTION_PROMPT, SWEEP_PROMPT, format_existing_items

REPO_ROOT = Path(__file__).resolve().parent.parent

TRANSIENT_STATUS = frozenset({429, 500, 502, 503, 504})
"""Server-side and rate-limit failures worth waiting out. A 400 or 404 is a bug
in our request and retrying it just wastes the latency budget."""

TRANSIENT_RETRIES = 3
TRANSIENT_BACKOFF_S = 4.0

DEFAULT_MODEL = "gemini-3.6-flash"
"""spec.md §3 names Gemini 2.5 Flash. The API now 404s that model for new keys
— "no longer available to new users" — so the current free Flash stands in.
The seam is unchanged; this is a model id, not an architecture change."""

T = TypeVar("T", bound=BaseModel)


class ExtractionError(RuntimeError):
    """Extraction failed. Carries the raw response so the failure is inspectable."""

    def __init__(
        self, message: str, raw: str | None = None, finish_reason: str | None = None
    ) -> None:
        super().__init__(message)
        self.raw = raw
        self.finish_reason = finish_reason
        """Structured, not just interpolated into the message: MAX_TOKENS is a
        "raise the limit" problem and SAFETY is a "rewrite the prompt" problem,
        and a caller should be able to tell them apart without regexing text."""


class CorruptCacheError(ExtractionError):
    """A cache entry exists but could not be read.

    Its own type because the fix is different from a model failure: delete the
    file and re-run. Writes are atomic now, so this should only appear for an
    entry written before that change, or one edited by hand.
    """


@dataclass
class ExtractionTrace:
    """What ``extract_with_trace`` reports back to the eval harness."""

    record: ExtractedRecord
    model: str
    elapsed_s: float
    cached: bool
    pass_count: int
    cache_path: Path
    prompt_sha: str


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def _load_env() -> None:
    """Read .env if python-dotenv is installed. Real env vars always win."""
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv(REPO_ROOT / ".env", override=False)


def _cache_dir() -> Path:
    path = Path(os.environ.get("CACHE_DIR", REPO_ROOT / ".cache"))
    if not path.is_absolute():
        path = REPO_ROOT / path
    path.mkdir(parents=True, exist_ok=True)
    return path


def _resolve_model(model: str | None) -> str:
    return model or os.environ.get("GEMINI_MODEL") or DEFAULT_MODEL


# ---------------------------------------------------------------------------
# Cache keys
# ---------------------------------------------------------------------------


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def prompt_signature(model: str, meeting_date: date, sweep: bool) -> str:
    """Hash of everything that would change the model's answer but is not the file.

    Includes the schemas, so adding a field to ``ActionItem`` invalidates the
    cache without anyone having to remember to clear it.
    """
    payload = json.dumps(
        {
            "extraction_prompt": EXTRACTION_PROMPT,
            "sweep_prompt": SWEEP_PROMPT if sweep else None,
            "record_schema": MeetingRecord.model_json_schema(),
            "sweep_schema": SweepResult.model_json_schema() if sweep else None,
            "model": model,
            "meeting_date": meeting_date.isoformat(),
            "sweep": sweep,
        },
        sort_keys=True,
    )
    return _sha(payload)[:16]


def cache_path_for(transcript: str, model: str, meeting_date: date, sweep: bool) -> Path:
    file_sha = _sha(transcript)[:16]
    return _cache_dir() / f"{file_sha}_{prompt_signature(model, meeting_date, sweep)}.json"


def _write_cache_atomically(path: Path, payload: dict[str, Any]) -> None:
    """Write to a temp file in the same directory, then rename over the target.

    ``rename`` within a directory is atomic on POSIX, so a crash mid-write
    leaves either the old entry or the new one — never a truncated file that
    the next run would choke on. An extraction costs a minute and an API call;
    losing one to a Ctrl-C at the wrong moment is worth two lines of care.
    """
    temp = path.with_suffix(f".{os.getpid()}.tmp")
    try:
        temp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# The model call
# ---------------------------------------------------------------------------


def _client():
    """Construct the Gemini client. Imported lazily so cached runs need no SDK."""
    from google import genai

    _load_env()
    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        raise ExtractionError(
            "GEMINI_API_KEY is not set and no cache entry exists for this "
            "transcript + prompt. Copy .env.example to .env and add a key from "
            "https://aistudio.google.com/apikey"
        )
    return genai.Client(api_key=api_key)


class _SchemaFailure(Exception):
    """Internal: a response that came back but did not validate.

    Carries the raw text alongside the validation error, because "stop and
    surface the raw response" is only useful if the raw response survives the
    exception that reports it.
    """

    def __init__(self, error: Exception, raw: str, finish_reason: str | None) -> None:
        super().__init__(str(error))
        self.error = error
        self.raw = raw
        self.finish_reason = finish_reason


def _finish_reason(response: Any) -> str | None:
    """Why generation stopped. MAX_TOKENS and SAFETY look identical to a
    validation error downstream unless they are read off the response."""
    candidates = getattr(response, "candidates", None) or []
    if not candidates:
        return None
    reason = getattr(candidates[0], "finish_reason", None)
    return getattr(reason, "name", None) or (str(reason) if reason else None)


def _generate(
    *,
    client: Any,
    model: str,
    system_instruction: str,
    contents: Any,
    schema: type[T],
) -> T:
    """One structured call. Raises :class:`_SchemaFailure` if it does not validate."""
    from google.genai import errors as genai_errors
    from google.genai import types

    config = types.GenerateContentConfig(
        system_instruction=system_instruction,
        response_mime_type="application/json",
        response_schema=schema,
        temperature=0.2,
    )

    # A free-tier model returns 503 "high demand" often enough that it will
    # happen during a demo. Latency budget is 180s and a run costs ~55s, so
    # there is room to wait one out — and failing the whole extraction on a
    # transient blip would fail a scored metric outright.
    last_error: Exception | None = None
    for attempt in range(TRANSIENT_RETRIES + 1):
        try:
            response = client.models.generate_content(
                model=model, contents=contents, config=config
            )
            break
        except genai_errors.APIError as error:
            status = getattr(error, "code", None) or getattr(error, "status_code", None)
            if status not in TRANSIENT_STATUS or attempt == TRANSIENT_RETRIES:
                # Re-raised as our own type so callers never need to import the
                # SDK to handle a transport failure. The seam is the point.
                raise ExtractionError(f"{model}: {error}") from error
            last_error = error
            delay = TRANSIENT_BACKOFF_S * (2**attempt)
            print(
                f"  {model} returned {status}; retrying in {delay:.0f}s "
                f"(attempt {attempt + 2}/{TRANSIENT_RETRIES + 1})",
                file=sys.stderr,
            )
            time.sleep(delay)
    else:  # pragma: no cover — the loop always breaks or raises
        raise ExtractionError(f"{model}: exhausted retries", raw=None) from last_error
    raw = response.text or ""
    reason = _finish_reason(response)

    # The SDK validates and parses for us when it can; fall back to parsing the
    # text ourselves so a partial SDK failure still surfaces a real error.
    parsed = getattr(response, "parsed", None)
    if isinstance(parsed, schema):
        return parsed
    try:
        if isinstance(parsed, dict):
            return schema.model_validate(parsed)
        if not raw.strip():
            raise ValueError(
                f"empty response (finish_reason={reason or 'unknown'})"
            )
        return schema.model_validate_json(raw)
    except (ValidationError, ValueError) as error:
        raise _SchemaFailure(error, raw, reason) from error


def _generate_with_retry(
    *,
    client: Any,
    model: str,
    system_instruction: str,
    contents: str,
    schema: type[T],
    label: str,
) -> T:
    """Retry once on a validation error, feeding the error back. Then stop.

    spec.md §3: free models adhere to schemas less reliably than frontier
    models, so one corrective round trip is worth it — but a second failure is
    a real problem, and salvaging partial output would hide it. Nothing here
    ever returns a partially-parsed record: silently dropping items is
    invisible recall loss.
    """
    try:
        return _generate(
            client=client,
            model=model,
            system_instruction=system_instruction,
            contents=contents,
            schema=schema,
        )
    except _SchemaFailure as first:
        # The model's own failing output has to go back with the error. Each
        # call is stateless — there is no conversation history — so without it
        # the "retry" is a second blind attempt at the transcript, not a
        # correction of anything. Truncated because a huge invalid response
        # would crowd out the transcript itself.
        previous = (first.raw or "").strip()
        if len(previous) > 20000:
            previous = previous[:20000] + "\n…[truncated]"
        retry_contents = (
            f"{contents}\n\n"
            f"---\n"
            f"Your previous response did not validate against the required schema.\n\n"
            f"This is what you returned:\n\n{previous or '(empty response)'}\n\n"
            f"This is the validation error it produced:\n\n{first.error}\n\n"
            f"Return that same content again, corrected, as valid JSON matching the "
            f"schema exactly. Do not drop any items while fixing it."
        )
        try:
            return _generate(
                client=client,
                model=model,
                system_instruction=system_instruction,
                contents=retry_contents,
                schema=schema,
            )
        except _SchemaFailure as second:
            raise ExtractionError(
                f"{label}: {model} failed schema validation twice — stopping rather "
                f"than salvaging partial output.\n"
                f"  first  (finish_reason={first.finish_reason}): {first.error}\n"
                f"  second (finish_reason={second.finish_reason}): {second.error}",
                raw=second.raw or first.raw,
                finish_reason=second.finish_reason or first.finish_reason,
            ) from second.error


# ---------------------------------------------------------------------------
# Merge
# ---------------------------------------------------------------------------


def _dedupe_key(item: ActionItem) -> tuple[str, str]:
    """Cheap in-run duplicate guard for the sweep.

    Deliberately not the §9 fingerprint: that one is persistence-facing and
    needs the meeting key. This only has to stop pass 2 re-reporting pass 1.
    """
    normalize = lambda s: " ".join(  # noqa: E731
        "".join(c for c in (s or "").lower() if c.isalnum() or c.isspace()).split()
    )
    return (normalize(item.owner_raw), normalize(item.title))


def _merge_sweep(
    primary: list[ActionItem], swept: list[ActionItem]
) -> list[ExtractedItem]:
    """Tag pass 1's items ``primary``, append genuinely new sweep items."""
    merged = [
        ExtractedItem(**item.model_dump(), source=ItemSource.primary) for item in primary
    ]
    seen = {_dedupe_key(item) for item in primary}
    for item in swept:
        key = _dedupe_key(item)
        if key in seen:
            continue
        seen.add(key)
        merged.append(ExtractedItem(**item.model_dump(), source=ItemSource.sweep))
    return merged


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def run_sweep(
    transcript: str,
    meeting_date: date,
    existing: list[ActionItem],
    *,
    model: str | None = None,
    client: Any = None,
) -> list[ActionItem]:
    """Pass 2 in isolation — spec.md §5.

    Separately callable so the sweep can be exercised against a deliberately
    incomplete item list. On a transcript pass 1 already covers, the sweep
    correctly returns nothing, which proves it is harmless but not that it
    works; handing it a list with known omissions is what proves the latter.
    """
    model = _resolve_model(model)
    client = client or _client()
    result = _generate_with_retry(
        client=client,
        model=model,
        system_instruction=SWEEP_PROMPT.format(
            meeting_date=meeting_date.isoformat(),
            existing_items=format_existing_items(existing),
        ),
        contents=f"# Meeting transcript\n\n{transcript}",
        schema=SweepResult,
        label="pass 2 (recall sweep)",
    )
    return result.missed_items


def extract_with_trace(
    transcript: str,
    meeting_date: date,
    *,
    model: str | None = None,
    sweep: bool = True,
    refresh_cache: bool = False,
    on_stage: Any = None,
) -> ExtractionTrace:
    """Run extraction, returning the record plus what the eval harness needs.

    ``elapsed_s`` on a cache hit is the latency the *live* call took when the
    entry was written, not the time to read the file — a cache hit measures
    disk, and latency is a scored metric.

    ``on_stage`` is an optional callback the web layer uses to show which pass
    is running (spec.md §16). Pass 2 is most of the wait on a long transcript,
    so a page that still says "extracting" through it looks stalled.
    """
    report = on_stage or (lambda _stage: None)
    model = _resolve_model(model)
    cache_file = cache_path_for(transcript, model, meeting_date, sweep)

    if cache_file.exists() and not refresh_cache:
        try:
            payload = json.loads(cache_file.read_text(encoding="utf-8"))
            record = ExtractedRecord.model_validate(payload["record"])
        except (json.JSONDecodeError, KeyError, ValidationError, OSError) as error:
            # A half-written or hand-edited entry. Say so plainly and name the
            # file to delete, rather than dying in a traceback three frames deep
            # or — far worse — silently reading a truncated record as if it were
            # the whole extraction.
            raise CorruptCacheError(
                f"Cache entry {cache_file} could not be read ({type(error).__name__}: "
                f"{error}). Delete the file and re-run, or pass --refresh-cache."
            ) from error
        return ExtractionTrace(
            record=record,
            model=payload.get("model", model),
            elapsed_s=payload.get("elapsed_s", 0.0),
            cached=True,
            pass_count=payload.get("pass_count", 1),
            cache_path=cache_file,
            prompt_sha=payload.get("prompt_sha", ""),
        )

    client = _client()
    started = time.perf_counter()

    system_instruction = EXTRACTION_PROMPT.format(meeting_date=meeting_date.isoformat())
    primary = _generate_with_retry(
        client=client,
        model=model,
        system_instruction=system_instruction,
        contents=f"# Meeting transcript\n\n{transcript}",
        schema=MeetingRecord,
        label="pass 1 (extraction)",
    )

    swept: list[ActionItem] = []
    pass_count = 1
    if sweep:
        report("recall sweep")
        swept = run_sweep(
            transcript, meeting_date, primary.action_items, model=model, client=client
        )
        pass_count = 2

    elapsed = time.perf_counter() - started

    record = ExtractedRecord(
        executive_summary=primary.executive_summary,
        decisions=primary.decisions,
        open_questions=primary.open_questions,
        risks=primary.risks,
        action_items=_merge_sweep(primary.action_items, swept),
    )

    _write_cache_atomically(
        cache_file,
        {
            "record": record.model_dump(mode="json"),
            "model": model,
            "elapsed_s": round(elapsed, 3),
            "pass_count": pass_count,
            "meeting_date": meeting_date.isoformat(),
            "prompt_sha": prompt_signature(model, meeting_date, sweep),
            "transcript_sha256": _sha(transcript),
        },
    )

    return ExtractionTrace(
        record=record,
        model=model,
        elapsed_s=elapsed,
        cached=False,
        pass_count=pass_count,
        cache_path=cache_file,
        prompt_sha=prompt_signature(model, meeting_date, sweep),
    )


def extract(transcript: str, meeting_date: date) -> ExtractedRecord:
    """The seam declared in spec.md §3. Nothing outside this file imports an SDK."""
    return extract_with_trace(transcript, meeting_date).record
