"""Transcript ingest — txt, vtt and srt into speaker-attributed turns.

brief.md must-have #1 (ingest) and #2 (attribute statements to speakers). Audio
is deferred to the Friday buffer; this file only ever sees text.

Everything downstream consumes :class:`Transcript`, so adding a format means
adding a parser here and nothing else. ``as_prompt_text`` renders one canonical
shape for the model regardless of what came in, which keeps the extraction cache
key stable when the same meeting arrives as .vtt one day and .txt the next.

Judges run an **unseen** transcript (brief.md §B.3), so the parsers are written
against messy real-world exports rather than tidy ones. Every shape called out
in the comments below is a case that silently produced wrong speaker attribution
at some point, and each has a test in ``tests/test_ingest_adversarial.py``.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

SUPPORTED_SUFFIXES = {".txt", ".vtt", ".srt", ".text", ".md"}


class UnsupportedTranscript(ValueError):
    """The file could not be parsed. Raised loudly rather than half-parsed."""


@dataclass(frozen=True)
class Turn:
    """One contiguous utterance by one speaker."""

    speaker: str | None
    ts: str | None
    text: str


@dataclass(frozen=True)
class Transcript:
    raw: str
    turns: tuple[Turn, ...]
    source_format: str
    path: Path | None = None

    @property
    def sha256(self) -> str:
        """File-level idempotency key — spec.md §9, layer 1.

        Hashes the decoded text, not the literal bytes: ``read_text`` applies
        universal-newline translation, so a CRLF export and its LF twin hash
        identically. That is the behaviour we want — the same meeting emailed
        through a Windows box is the same meeting — and it stays consistent
        with the ``raw_transcript`` the database stores.
        """
        return hashlib.sha256(self.raw.encode("utf-8")).hexdigest()

    @property
    def word_count(self) -> int:
        return sum(len(t.text.split()) for t in self.turns)

    @property
    def speakers(self) -> list[str]:
        """Distinct speaker labels, in order of first appearance."""
        seen: dict[str, None] = {}
        for turn in self.turns:
            if turn.speaker:
                seen.setdefault(turn.speaker, None)
        return list(seen)

    def as_prompt_text(self) -> str:
        """One canonical rendering, fed to the model.

        ``[00:12:03] Priya: ...`` — timestamp when the source had one, so
        evidence excerpts stay traceable back to the moment they were said.
        """
        lines = []
        for turn in self.turns:
            prefix = f"[{turn.ts}] " if turn.ts else ""
            speaker = f"{turn.speaker}: " if turn.speaker else ""
            lines.append(f"{prefix}{speaker}{turn.text}")
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Speaker / timestamp patterns
# ---------------------------------------------------------------------------

_TS = r"\d{1,2}:\d{2}(?::\d{2})?(?:[.,]\d{1,3})?"

# "[00:12:03] Priya Sharma: text", "Priya: text", "Speaker 2: text".
# The text group is optional: several exporters (Zoom, Teams) put the speaker
# on its own line and the utterance on the next one.
_SPEAKER_LINE = re.compile(
    rf"""^[ \t]*
        (?:[\[(][ \t]*(?P<ts>{_TS})[ \t]*[\])][ \t]*)?
        (?P<speaker>[^\s:][^:\n]{{0,40}}?)
        [ \t]*:[ \t]*
        (?P<text>.*)$
    """,
    re.VERBOSE,
)

# A line that is nothing but a timestamp, e.g. "[00:14:02]".
_BARE_TS_LINE = re.compile(rf"^[ \t]*[\[(]?[ \t]*({_TS})[ \t]*[\])]?[ \t]*$")

# WebVTT voice span: <v Priya Sharma>text</v>
_VTT_VOICE = re.compile(r"<v\s+([^>]+?)\s*>(.*?)(?:</v>)?$", re.IGNORECASE | re.DOTALL)
_VTT_TAGS = re.compile(r"</?[cbiuv](?:\.[^>\s]+)?(?:\s[^>]*)?>", re.IGNORECASE)

# A cue timing line — anchored at line start. An arrow *inside prose* must never
# match this, or an ordinary .txt gets parsed as a caption file.
_CUE_TIMING = re.compile(rf"^[ \t]*(?P<start>{_TS})[ \t]*-->[ \t]*(?P<end>\S+)")

# Words that end a lead-in clause rather than name a person. "Note:", "FYI:",
# "Action item:", "One note:", "As a reminder:" are prose, not speakers, and
# treating them as speakers fabricates people who were never in the room.
_LEAD_IN_WORDS = frozenset(
    """
    note notes fyi warning warnings reminder reminders todo update updates
    summary agenda decision decisions caveat context background example examples
    tip tips important recap aside question questions answer answers ps nb
    item items step steps point points thing things takeaway takeaways
    disclaimer eg ie etc apology correction clarification
    http https ftp ftps ws wss mailto tel file
    """.split()
)

# A speaker label is a name or a generic label. Letters, spaces, and the
# punctuation that appears inside real names — plus "Speaker 2" style digits.
_NAME_LIKE = re.compile(r"^[^\W\d_][\w .'’\-]*$", re.UNICODE)


def _plausible_speaker(candidate: str) -> bool:
    """Reject prose that merely happens to contain a colon.

    Three filters, cheapest first: shape, length, and a lead-in-word check on
    the final token. The last one is what separates "Action item:" from a real
    name — both are two short alphabetic words, so nothing structural tells
    them apart.
    """
    candidate = candidate.strip()
    if not candidate or len(candidate) > 40:
        return False
    if candidate.endswith((".", "?", "!", ",", ";")):
        return False
    if not _NAME_LIKE.match(candidate):
        # Braces, quotes, brackets, slashes — JSON, code, URLs, timestamps.
        return False
    words = candidate.split()
    if not words or len(words) > 4:
        return False
    if words[-1].strip(".").lower() in _LEAD_IN_WORDS:
        return False
    return True


def _normalise_ts(ts: str | None) -> str | None:
    """``00:00:04.000`` and ``00:04,120`` both become ``00:00:04``."""
    if not ts:
        return None
    ts = ts.split(".")[0].split(",")[0]
    parts = ts.split(":")
    if len(parts) == 2:
        parts = ["00", *parts]
    try:
        h, m, s = (int(p) for p in parts)
    except ValueError:
        return ts
    return f"{h:02d}:{m:02d}:{s:02d}"


def _merge_consecutive(turns: list[Turn]) -> tuple[Turn, ...]:
    """Collapse runs of the same speaker into one turn.

    Caption formats split a sentence across cues every few seconds. Left alone
    that fragments evidence excerpts into unquotable slivers.
    """
    merged: list[Turn] = []
    for turn in turns:
        if not turn.text.strip():
            continue
        if merged and merged[-1].speaker == turn.speaker:
            previous = merged[-1]
            merged[-1] = Turn(
                speaker=previous.speaker,
                ts=previous.ts or turn.ts,
                text=f"{previous.text} {turn.text}".strip(),
            )
        else:
            merged.append(Turn(turn.speaker, turn.ts, turn.text.strip()))
    return tuple(merged)


# ---------------------------------------------------------------------------
# Parsers
# ---------------------------------------------------------------------------


def parse_txt(raw: str) -> list[Turn]:
    """Plain text, one turn per ``Speaker: text`` line.

    Handles three shapes that all appear in real exports:

    * ``Priya: text`` — the common case
    * ``Priya:`` then the utterance on the following line — Zoom and Teams do
      this, and attaching those words to the *previous* speaker silently
      misattributes a commitment, which costs both recall and owner accuracy
    * a bare ``[00:14:02]`` line between turns — becomes the next turn's
      timestamp rather than being glued into the previous turn's evidence text
    """
    turns: list[Turn] = []
    pending_ts: str | None = None

    for line in raw.splitlines():
        if not line.strip():
            continue

        bare_ts = _BARE_TS_LINE.match(line)
        if bare_ts:
            pending_ts = _normalise_ts(bare_ts.group(1))
            continue

        match = _SPEAKER_LINE.match(line)
        if match and _plausible_speaker(match.group("speaker")):
            turns.append(
                Turn(
                    speaker=match.group("speaker").strip(),
                    ts=_normalise_ts(match.group("ts")) or pending_ts,
                    text=match.group("text").strip(),
                )
            )
            pending_ts = None
            continue

        stripped = line.strip()
        if turns:
            previous = turns[-1]
            joined = f"{previous.text} {stripped}".strip() if previous.text else stripped
            turns[-1] = Turn(previous.speaker, previous.ts or pending_ts, joined)
            pending_ts = None
        else:
            turns.append(Turn(None, pending_ts, stripped))
            pending_ts = None

    return turns


def _parse_cues(raw: str, comma_timings: bool) -> list[Turn]:
    """Shared VTT/SRT cue walker.

    Both formats are: an optional index line, a timing line, then text until a
    blank line. The only real difference is the decimal separator and SRT's
    numeric index.

    Speaker carries forward across cues. Many exporters tag only the first cue
    of a speaker's run with ``<v>``; without carry-forward every continuation
    cue comes back unattributed, and the same meeting exported as .txt and .vtt
    then produces different prompt text — which silently splits the cache key.
    """
    turns: list[Turn] = []
    last_speaker: str | None = None
    blocks = re.split(r"\n\s*\n", raw.strip())

    for block in blocks:
        lines = [line for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        if lines[0].strip().upper().startswith("WEBVTT"):
            lines = lines[1:]
        # Drop NOTE / STYLE / REGION blocks (VTT) entirely.
        if lines and lines[0].strip().upper().startswith(("NOTE", "STYLE", "REGION")):
            continue

        ts = None
        text_lines: list[str] = []
        for line in lines:
            timing = _CUE_TIMING.match(line)
            if timing:
                ts = _normalise_ts(timing.group("start"))
                text_lines = []
                continue
            if ts is None and re.fullmatch(r"\d+", line.strip()):
                continue  # SRT index, or a VTT cue identifier that is just a number
            if ts is None and comma_timings:
                continue  # cue identifier before the timing line
            text_lines.append(line)

        if not text_lines:
            continue

        body = " ".join(text_lines).strip()
        speaker: str | None = None

        voice = _VTT_VOICE.match(body)
        if voice:
            speaker = voice.group(1).strip()
            body = voice.group(2)
        body = _VTT_TAGS.sub("", body).strip()

        if speaker is None:
            match = _SPEAKER_LINE.match(body)
            if match and _plausible_speaker(match.group("speaker")) and match.group("text").strip():
                speaker = match.group("speaker").strip()
                body = match.group("text").strip()

        if speaker is None:
            speaker = last_speaker
        else:
            last_speaker = speaker

        if body:
            turns.append(Turn(speaker, ts, body))
    return turns


def parse_vtt(raw: str) -> list[Turn]:
    return _parse_cues(raw, comma_timings=False)


def parse_srt(raw: str) -> list[Turn]:
    return _parse_cues(raw, comma_timings=True)


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------


def _sniff_format(raw: str) -> str:
    """Guess the format of a file whose extension does not settle it.

    Requires a genuine cue-timing line, anchored at the start of a line. An
    earlier version looked for ``-->`` anywhere in the first few kilobytes,
    which meant an ordinary .txt describing a rollout as ``A --> B`` was parsed
    as a caption file and silently lost a speaker turn.
    """
    if raw.lstrip()[:200].upper().startswith("WEBVTT"):
        return "vtt"
    for line in raw.splitlines()[:500]:
        if _CUE_TIMING.match(line):
            return "srt" if re.search(r"\d,\d{3}", line) else "vtt"
    return "txt"


def parse_transcript(raw: str, source_format: str, path: Path | None = None) -> Transcript:
    parsers = {"txt": parse_txt, "vtt": parse_vtt, "srt": parse_srt}
    if source_format not in parsers:
        raise UnsupportedTranscript(
            f"Unknown transcript format {source_format!r}. Supported: txt, vtt, srt."
        )
    turns = _merge_consecutive(parsers[source_format](raw))
    if not turns:
        raise UnsupportedTranscript(
            f"Parsed zero turns from a {source_format} transcript "
            f"({len(raw)} characters). The file is empty or not in the format it claims."
        )
    return Transcript(raw=raw, turns=turns, source_format=source_format, path=path)


def load_transcript(path: str | Path) -> Transcript:
    """Read and parse a transcript file, dispatching on extension then content."""
    path = Path(path)
    if not path.exists():
        raise UnsupportedTranscript(f"Transcript not found: {path}")
    raw = path.read_text(encoding="utf-8")

    suffix = path.suffix.lower()
    if suffix == ".vtt":
        source_format = "vtt"
    elif suffix == ".srt":
        source_format = "srt"
    elif suffix in SUPPORTED_SUFFIXES:
        source_format = _sniff_format(raw)
    else:
        raise UnsupportedTranscript(
            f"{path.name}: expected one of {sorted(SUPPORTED_SUFFIXES)}. "
            "Audio ingest is deferred to the Friday buffer (spec.md §18)."
        )
    return parse_transcript(raw, source_format, path=path)
