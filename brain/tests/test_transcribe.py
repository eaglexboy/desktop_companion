"""The transcribe_audio skill: which files it takes and what it writes."""

from __future__ import annotations

import os

import pytest

from brain.skills.transcribe import (
    requested_path,
    resolve_audio,
    transcribe_file,
    write_transcript,
)
from brain.voice.stt import Transcript


class _Recognizer:
    def __init__(self, text: str) -> None:
        self.text = text

    async def transcribe(self, wav_path, *, language=None):
        return "local", Transcript(self.text)


def _audio(tmp_path):
    audio = tmp_path / "Meeting.mp3"
    audio.write_bytes(b"x")
    return audio


@pytest.mark.parametrize(
    ("text", "path"),
    [
        ("Transcribe audio file /a/b/talk.wav", "/a/b/talk.wav"),
        ("transcribe /a/My Files/talk 2.MP3, please", "/a/My Files/talk 2.MP3"),
        ('Can you transcribe "~/it\'s me.m4a"?', "~/it's me.m4a"),
        ("I need a transcript of `/a/x.ogg`.", "/a/x.ogg"),
        ("transcribe /a/old.mp3.files/new.wav.", "/a/old.mp3.files/new.wav"),
        ("Transcribe el audio /a/hola.wav", "/a/hola.wav"),
        ("play /a/b/talk.wav", None),
        ("transcribe talk.wav", None),
        ("transcribe and/or summarize it", None),
        ("transcribe /a/notes.txt", None),
    ],
)
def test_requested_path_reads_the_users_path(text, path):
    assert requested_path(text) == path


def test_resolve_audio_takes_only_existing_audio_by_full_path(
    tmp_path, monkeypatch
):
    audio = _audio(tmp_path)
    notes = tmp_path / "notes.txt"
    notes.write_text("not audio")
    monkeypatch.setenv("HOME", str(tmp_path))
    if os.name == "nt":  # expanduser() reads USERPROFILE here, not HOME
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert resolve_audio(str(audio)) == audio
    assert resolve_audio(f" '{audio}' ") == audio
    assert resolve_audio("~/Meeting.mp3") == audio
    for bad in ("Meeting.mp3", str(notes), str(tmp_path / "gone.wav")):
        assert resolve_audio(bad) is None


def test_write_transcript_replaces_a_link_instead_of_following_it(tmp_path):
    audio = _audio(tmp_path)
    victim = tmp_path / "victim"
    victim.write_text("keep")
    try:
        (tmp_path / "Meeting.mp3.transcript.txt").symlink_to(victim)
    except OSError as exc:
        pytest.skip(f"cannot create a symlink here without extra rights: {exc}")
    saved = write_transcript(audio, "hello")
    assert (
        saved.read_text(encoding="utf-8") == "hello\n"
        and not saved.is_symlink()
    )
    assert victim.read_text(encoding="utf-8") == "keep"


async def test_transcribe_file_saves_words_and_nothing_for_silence(tmp_path):
    audio = _audio(tmp_path)
    assert await transcribe_file(_Recognizer("  "), audio) == ("", None)
    assert not (tmp_path / "Meeting.mp3.transcript.txt").exists()
    text, saved = await transcribe_file(_Recognizer(" hi "), audio)
    assert text == "hi" and saved.read_text(encoding="utf-8") == "hi\n"


async def test_transcribe_file_returns_the_words_when_it_cannot_save(
    tmp_path, monkeypatch
):
    def refuse(*_):
        raise PermissionError("read-only")

    monkeypatch.setattr("brain.skills.transcribe.write_transcript", refuse)
    assert await transcribe_file(_Recognizer("hi"), _audio(tmp_path)) == (
        "hi",
        None,
    )
