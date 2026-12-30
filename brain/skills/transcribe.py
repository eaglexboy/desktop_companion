"""Transcribing the user's audio files (the `transcribe_audio` skill).

The one built-in skill that touches files, so it is narrow: it reads only a
file with an audio extension, wherever the user says it is, and writes only the
transcript beside it.

Transcription takes far longer than a skill may (SKILL_TIMEOUT_S), so the
skill only queues the job; the pipeline starts it once the reply to the request
has been delivered, and the job reports its own outcome.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import tempfile
from pathlib import Path

from brain.constants import KILOBYTE
from brain.locales import alternation

logger = logging.getLogger("deskmate.skills.transcribe")

AUDIO_SUFFIXES = frozenset(
    {".wav", ".mp3", ".m4a", ".flac", ".ogg", ".opus", ".aac", ".webm", ".mp4"}
)
MAX_AUDIO_BYTES = 200 * KILOBYTE * KILOBYTE
TRANSCRIPT_SUFFIX = ".transcript.txt"

_EXT = "|".join(s.lstrip(".") for s in sorted(AUDIO_SUFFIXES))
_ASKS = re.compile(alternation("transcribe", "asks"), re.IGNORECASE)
# An absolute path, POSIX (/a/b) or Windows (C:\a\b or C:/a/b), `~` allowed.
_ROOT = r"(?:~[\\/]|[\\/]|[A-Za-z]:[\\/])"
# A quoted path may hold anything; an unquoted one ends at the first audio
# extension that is followed by a space, punctuation or the end.
_PATH = re.compile(
    rf"""(?P<q>["'`])(?P<quoted>{_ROOT}[^\n]+?\.(?:{_EXT}))(?P=q)"""
    rf"""|(?<![^\s:(])(?P<bare>{_ROOT}[^\n"'`]*?\.(?:{_EXT}))"""
    r"""(?=$|\s|[.,!?;:)](?:\s|$))""",
    re.IGNORECASE,
)


def requested_path(text: str) -> str | None:
    """The audio file path in a message that asks for a transcript, as the user
    wrote it. Read from the user's words only, so a model that drops the skill
    call or mistypes the path does not lose the request."""
    if not _ASKS.search(text):
        return None
    match = _PATH.search(text)
    return (match["quoted"] or match["bare"]) if match else None


def resolve_audio(value: str) -> Path | None:
    """`value` as an existing audio file, or None. It must be a full path (`~`
    allowed): the brain has no folder of the user's to take a bare name from."""
    try:
        path = Path(value.strip().strip("\"'`")).expanduser()
        if (
            path.is_absolute()
            and path.suffix.lower() in AUDIO_SUFFIXES
            and path.is_file()
        ):
            return path
    except (OSError, RuntimeError):  # unreadable folder, unknown `~user`
        return None
    return None


def transcript_path(audio: Path) -> Path:
    # The whole name, so `talk.wav` and `talk.mp3` keep separate transcripts.
    return audio.with_name(audio.name + TRANSCRIPT_SUFFIX)


def write_transcript(audio: Path, text: str) -> Path:
    """Writes the transcript beside the audio, replacing an earlier one. Written
    to a new file and renamed, so a link left under that name is replaced rather
    than followed."""
    target = transcript_path(audio)
    fd, tmp = tempfile.mkstemp(dir=audio.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text + "\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return target


async def transcribe_file(coordinator, audio: Path) -> tuple[str, Path | None]:
    """The words in `audio` and where they were saved. Nothing is written when
    there are none, and the path is None too when the folder cannot be written
    to: the words are still returned."""
    if audio.stat().st_size > MAX_AUDIO_BYTES:
        raise ValueError("the file is too large")
    _, transcript = await coordinator.transcribe(audio)
    text = transcript.text.strip()
    if not text:
        return "", None
    try:
        return text, await asyncio.to_thread(write_transcript, audio, text)
    except OSError as exc:
        logger.warning("could not save the transcript of %s: %s", audio, exc)
        return text, None
