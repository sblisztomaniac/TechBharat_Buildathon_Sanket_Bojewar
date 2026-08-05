"""Ingest against messy real-world transcript shapes.

Every case here silently produced wrong output at some point, and every one was
found by adversarial probing rather than by the happy-path suite. Judges run an
*unseen* transcript (brief.md §B.3), so the shapes that matter are the ones the
gold file happens not to contain.

Misattributing a commitment is the expensive failure: it costs recall and owner
accuracy at once, and it does so silently.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app import ingest


def turns(raw: str, fmt: str = "txt"):
    return ingest.parse_transcript(raw, fmt).turns


# ---------------------------------------------------------------------------
# Format detection
# ---------------------------------------------------------------------------


def test_arrow_in_prose_does_not_make_a_txt_file_parse_as_vtt(tmp_path: Path):
    """"A --> B" is ordinary prose, not a cue timing line.

    Sniffing on a bare "-->" anywhere in the file routed this to the VTT parser,
    which swallowed Raj's entire turn into Priya's text.
    """
    path = tmp_path / "rollout.txt"
    path.write_text(
        "Priya: The rollout is A --> B --> C.\nRaj: Got it, I'll own step B.\n"
    )
    transcript = ingest.load_transcript(path)
    assert transcript.source_format == "txt"
    assert [t.speaker for t in transcript.turns] == ["Priya", "Raj"]
    assert transcript.turns[1].text == "Got it, I'll own step B."


def test_a_real_vtt_is_still_detected_without_the_webvtt_header(tmp_path: Path):
    path = tmp_path / "captions.txt"
    path.write_text("1\n00:00:01.000 --> 00:00:04.000\n<v Priya>I'll send it.\n")
    assert ingest.load_transcript(path).source_format == "vtt"


def test_srt_is_distinguished_from_vtt_by_comma_timings(tmp_path: Path):
    path = tmp_path / "captions.txt"
    path.write_text("1\n00:00:01,000 --> 00:00:04,000\nPriya: I'll send it.\n")
    assert ingest.load_transcript(path).source_format == "srt"


# ---------------------------------------------------------------------------
# Fake speakers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "Note: bring your laptop tomorrow.",
        "FYI: the meeting moved to 3pm.",
        "Warning: do not deploy on Friday.",
        "Action item: ship the fix.",
        "One note: we ship Friday.",
        "As a reminder: standup starts at 9.",
        "Next steps: draft the doc.",
        "Important: the deadline moved.",
    ],
)
def test_lead_in_clauses_do_not_become_speakers(line: str):
    """A colon after a short clause is prose, not attribution.

    These fabricate people who were never in the room, and whatever follows
    gets attributed to them.
    """
    assert turns(line)[0].speaker is None


@pytest.mark.parametrize(
    "line",
    ['{"not": "a transcript", "just": "json"}', "https://example.com: see the docs"],
)
def test_structured_junk_does_not_become_a_speaker(line: str):
    assert turns(line)[0].speaker is None


@pytest.mark.parametrize(
    "line, expected",
    [
        ("Priya: I'll send it.", "Priya"),
        ("Priya Sharma: I'll send it.", "Priya Sharma"),
        ("Speaker 5: Noted.", "Speaker 5"),
        ("Mary-Jane O'Brien: On it.", "Mary-Jane O'Brien"),
        ("Dr. Rao: Agreed.", "Dr. Rao"),
    ],
)
def test_real_speakers_still_parse(line: str, expected: str):
    """The fake-speaker filter must not cost genuine attribution."""
    assert turns(line)[0].speaker == expected


def test_prose_colon_after_a_real_speaker_stays_in_the_text():
    result = turns("Priya: One note: we ship Friday.\n")
    assert result[0].speaker == "Priya"
    assert result[0].text == "One note: we ship Friday."


# ---------------------------------------------------------------------------
# Speaker on its own line (Zoom / Teams export shape)
# ---------------------------------------------------------------------------


def test_speaker_alone_on_a_line_starts_a_new_turn():
    """Priya's commitment must not be attributed to Raj.

    This shape is standard output from several export tools. Treating the bare
    "Priya Sharma:" line as continuation text handed her action item to the
    previous speaker — a silent owner-accuracy and recall loss at once.
    """
    result = turns("Raj: Sounds good.\nPriya Sharma:\nI'll send the deck by Friday.\n")
    assert [t.speaker for t in result] == ["Raj", "Priya Sharma"]
    assert result[0].text == "Sounds good."
    assert result[1].text == "I'll send the deck by Friday."


def test_speaker_alone_on_a_line_with_a_timestamp():
    result = turns("[00:03:10] Priya Sharma:\nI'll send the deck.\n")
    assert result[0].speaker == "Priya Sharma"
    assert result[0].ts == "00:03:10"
    assert result[0].text == "I'll send the deck."


# ---------------------------------------------------------------------------
# Timestamps
# ---------------------------------------------------------------------------


def test_bare_timestamp_line_becomes_the_next_turns_timestamp():
    """It must not be glued into the previous turn's evidence excerpt.

    ``evidence`` is quoted verbatim to a human at approval time; a stray
    "[00:14:02]" in the middle of it is noise in the one field that has to be
    trustworthy.
    """
    result = turns("Priya: I'll send the deck.\n[00:14:02]\nRaj: On it.\n")
    assert result[0].text == "I'll send the deck."
    assert result[1].ts == "00:14:02"
    assert result[1].text == "On it."


# ---------------------------------------------------------------------------
# VTT specifics
# ---------------------------------------------------------------------------


def test_vtt_continuation_cue_inherits_the_previous_speaker():
    """Many exporters tag only the first cue of a speaker's run."""
    result = turns(
        "WEBVTT\n\n"
        "1\n00:00:01.000 --> 00:00:04.000\n<v Priya>First sentence.\n\n"
        "2\n00:00:04.000 --> 00:00:06.000\nSecond sentence continues.\n",
        "vtt",
    )
    assert len(result) == 1
    assert result[0].speaker == "Priya"
    assert result[0].text == "First sentence. Second sentence continues."


def test_the_same_meeting_as_txt_and_vtt_yields_the_same_prompt_text():
    """Divergence here silently splits the extraction cache key."""
    txt = ingest.parse_transcript("[00:00:01] Priya: First. Second continues.", "txt")
    vtt = ingest.parse_transcript(
        "WEBVTT\n\n1\n00:00:01.000 --> 00:00:04.000\n<v Priya>First.\n\n"
        "2\n00:00:04.000 --> 00:00:06.000\nSecond continues.\n",
        "vtt",
    )
    assert txt.as_prompt_text() == vtt.as_prompt_text()


def test_vtt_note_style_and_region_blocks_are_dropped():
    result = turns(
        "WEBVTT\n\nNOTE this is a comment\n\nSTYLE\n::cue { color: red }\n\n"
        "1\n00:00:01.000 --> 00:00:04.000\n<v Priya>Only this survives.\n",
        "vtt",
    )
    assert len(result) == 1
    assert result[0].text == "Only this survives."


# ---------------------------------------------------------------------------
# Degenerate input
# ---------------------------------------------------------------------------


def test_crlf_line_endings_parse_identically(tmp_path: Path):
    lf = tmp_path / "lf.txt"
    crlf = tmp_path / "crlf.txt"
    lf.write_bytes(b"Priya: I'll send it.\nRaj: On it.\n")
    crlf.write_bytes(b"Priya: I'll send it.\r\nRaj: On it.\r\n")
    a, b = ingest.load_transcript(lf), ingest.load_transcript(crlf)
    assert a.as_prompt_text() == b.as_prompt_text()
    # Newline translation happens before hashing, so the same meeting through a
    # Windows box is the same meeting for idempotency purposes.
    assert a.sha256 == b.sha256


def test_transcript_with_no_speaker_labels_at_all_still_parses():
    result = turns("We agreed to ship on Friday.\nSomeone will write the runbook.\n")
    assert len(result) == 1
    assert result[0].speaker is None


@pytest.mark.parametrize("raw", ["", "   \n\n  ", "\n\n\n"])
def test_empty_input_fails_loudly(raw: str):
    with pytest.raises(ingest.UnsupportedTranscript):
        ingest.parse_transcript(raw, "txt")


def test_vtt_with_only_metadata_blocks_fails_loudly():
    with pytest.raises(ingest.UnsupportedTranscript):
        ingest.parse_transcript("WEBVTT\n\nNOTE nothing here\n", "vtt")


def test_unsupported_extension_names_the_supported_ones(tmp_path: Path):
    path = tmp_path / "meeting.mp3"
    path.write_bytes(b"not text")
    with pytest.raises(ingest.UnsupportedTranscript, match="txt"):
        ingest.load_transcript(path)
