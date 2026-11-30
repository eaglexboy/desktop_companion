"""A personality as a file to share (docs/ADR_PERSONALITY_PROFILES.md, "Sharing").

An export carries who the character is, not what happened to it: its name and what it calls itself,
the written description of its character, the temperament values, how well it speaks other languages
and whether it mixes them (its language levels), when it has one the reference voice (the WAV and
what it says), and the body it wears: the base model with its colours, its picture and the model's
files (personality/model_files.py says which travel). It leaves out the private notes, outfits,
accessories and animations, and which speech engines to use: whoever imports it chooses the engines
and has what the model is to wear and play, because those differ by machine. An import is always a clone: a new personality, with a new id.

The file is a zip: `personality.json`, `voice/reference.wav`, `thumbnail.png` and the model files
under `model/`, at the paths `personality.json` lists. Nothing else in a zip is ever read, only the
model files that belong to the look are accepted, and each entry is read up to its own limit, so a
hostile file cannot fill the memory or write where it likes.
"""

from __future__ import annotations

import io
import json
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from brain.appearance.spec import LookSpec
from brain.constants import KILOBYTE, MEGABYTE
from brain.personality.model_files import belongs
from brain.personality.profiles import MAX_SAMPLE_BYTES, ProfileError, check_wav

FORMAT = "deskmate-personality"
VERSION = 2  # 2 added the look, its picture and the model files
JSON_ENTRY = "personality.json"
SAMPLE_ENTRY = "voice/reference.wav"
MAX_JSON_BYTES = 64 * KILOBYTE
THUMBNAIL_ENTRY = "thumbnail.png"
MODEL_PREFIX = "model/"
MAX_THUMBNAIL_BYTES = 2 * MEGABYTE
MAX_MODEL_BYTES = 96 * MEGABYTE  # all the model files together, unpacked
MAX_MODEL_ENTRIES = 64
MAX_PACKAGE_BYTES = (
    MAX_SAMPLE_BYTES + MAX_JSON_BYTES + MAX_THUMBNAIL_BYTES + MAX_MODEL_BYTES
)


@dataclass
class Package:
    """What an export carries, once read back and checked."""

    display_name: str
    identity_name: str
    persona: str
    traits: dict[str, float]
    sample_text: str = ""
    sample_name: str = ""
    sample: bytes | None = field(default=None, repr=False)
    language: dict[str, Any] = field(default_factory=dict)
    look: LookSpec | None = None
    thumbnail: bytes | None = field(default=None, repr=False)
    model_files: dict[str, bytes] = field(default_factory=dict, repr=False)
    model_notes: list[str] = field(default_factory=list)


def build_package(
    document: dict[str, Any],
    sample: bytes | None,
    *,
    look: LookSpec | None = None,
    thumbnail: bytes | None = None,
    model_files: dict[str, Path] | None = None,
    model_notes: list[str] | None = None,
) -> bytes:
    """The zip for one personality: its saved document (the page's `document`), its voice sample,
    and the look it wears with that model's files."""
    files = dict(model_files or {})
    notes = list(model_notes or [])
    if (
        len(files) > MAX_MODEL_ENTRIES
        or sum(p.stat().st_size for p in files.values()) > MAX_MODEL_BYTES
    ):
        files = {}
        notes.append(
            f"the model files are over {MAX_MODEL_BYTES // MEGABYTE} MB, so they are not included"
        )
    if thumbnail is not None and len(thumbnail) > MAX_THUMBNAIL_BYTES:
        thumbnail = None
    voice = document.get("voice") or {}
    body = {
        "format": FORMAT,
        "version": VERSION,
        "display_name": document.get("display_name", ""),
        "identity_name": document.get("identity_name", ""),
        "persona": document.get("persona", ""),
        "traits": document.get("traits", {}),
        "language": document.get("language") or {},
        "voice": (
            {
                "sample": SAMPLE_ENTRY,
                "sample_name": voice.get("sample_name", ""),
                "sample_text": voice.get("sample_text", ""),
            }
            if sample is not None
            else None
        ),
        "model": (
            {
                "look": look.model_dump(mode="json"),
                "files": sorted(files),
                "notes": notes,
            }
            if look is not None
            else None
        ),
    }
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(JSON_ENTRY, json.dumps(body, indent=2, ensure_ascii=False))
        if sample is not None:
            zf.writestr(SAMPLE_ENTRY, sample)
        if look is not None:
            if thumbnail is not None:
                zf.writestr(THUMBNAIL_ENTRY, thumbnail)
            for rel, path in sorted(files.items()):
                zf.write(path, MODEL_PREFIX + rel)
    return out.getvalue()


def _entry(zf: zipfile.ZipFile, name: str, limit: int) -> bytes:
    try:
        info = zf.getinfo(name)
    except KeyError:
        raise ProfileError(f"the file has no {name}") from None
    if (
        info.file_size > limit
    ):  # the size it claims; the read below holds to the limit anyway
        raise ProfileError(f"{name} is too large")
    with zf.open(info) as f:
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ProfileError(f"{name} is too large")
    return data


def _model(
    zf: zipfile.ZipFile, doc: object
) -> tuple[LookSpec | None, dict[str, bytes], list[str], bytes | None]:
    """The look an export carries, its files, its notes and its picture."""
    if not isinstance(doc, dict):
        return None, {}, [], None
    try:
        look = LookSpec.model_validate(doc.get("look"))
    except ValidationError:
        raise ProfileError("the look in this file is not valid") from None
    listed = doc.get("files") or []
    if not isinstance(listed, list) or len(listed) > MAX_MODEL_ENTRIES:
        raise ProfileError("the list of model files in this file is not valid")
    files: dict[str, bytes] = {}
    left = MAX_MODEL_BYTES
    for rel in listed:
        if not isinstance(rel, str) or not belongs(rel, look):
            raise ProfileError(
                f"{rel!r} is not a file of the model this personality wears"
            )
        files[rel] = _entry(zf, MODEL_PREFIX + rel, left)
        left -= len(files[rel])
    notes = [str(n)[:300] for n in (doc.get("notes") or [])][:20]
    thumbnail = None
    if THUMBNAIL_ENTRY in zf.namelist():
        thumbnail = _entry(zf, THUMBNAIL_ENTRY, MAX_THUMBNAIL_BYTES)
    return look, files, notes, thumbnail


def read_package(data: bytes) -> Package:
    """Open an export. Raises ProfileError, in plain words, for anything that is not one."""
    if len(data) > MAX_PACKAGE_BYTES:
        raise ProfileError("that file is too large to be a personality")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise ProfileError(
            "that is not a personality file (not a zip)"
        ) from None
    with zf:
        raw = _entry(zf, JSON_ENTRY, MAX_JSON_BYTES)
        try:
            doc = json.loads(raw)
        except ValueError:
            raise ProfileError("personality.json is not valid JSON") from None
        if not isinstance(doc, dict) or doc.get("format") != FORMAT:
            raise ProfileError("that is not a Deskmate personality file")
        if not isinstance(doc.get("version"), int) or doc["version"] > VERSION:
            raise ProfileError(
                "that personality file is from a newer version of Deskmate"
            )
        voice = doc.get("voice")
        sample = None
        sample_text = ""
        sample_name = ""
        if isinstance(voice, dict) and voice.get("sample"):
            sample = _entry(zf, SAMPLE_ENTRY, MAX_SAMPLE_BYTES)
            check_wav(sample)
            sample_text = str(voice.get("sample_text") or "")
            sample_name = str(voice.get("sample_name") or "")
        look, files, notes, thumbnail = _model(zf, doc.get("model"))
    traits = doc.get("traits")
    return Package(
        display_name=str(doc.get("display_name") or "").strip(),
        identity_name=str(doc.get("identity_name") or "").strip(),
        persona=str(doc.get("persona") or ""),
        look=look,
        model_files=files,
        model_notes=notes,
        thumbnail=thumbnail,
        traits=traits if isinstance(traits, dict) else {},
        sample_text=sample_text,
        sample_name=sample_name,
        sample=sample,
        language=(
            doc["language"] if isinstance(doc.get("language"), dict) else {}
        ),
    )
