"""Personality profiles on disk (docs/ADR_PERSONALITY_PROFILES.md 2.1 and 2.3).

A profile is a folder under `<deploy_dir>/personalities/<id>/`:

    personality.json     the document below
    voice/reference.wav  the voice sample, copied in so the profile is self-contained
    thumbnail.png        a copy of the last look picture

Profiles are files, not rows, so one can be copied, backed up or removed as a
folder. Every write is atomic (a temp file in the same directory, then
`os.replace`), so a crash leaves the previous saved state intact. This module
knows nothing about the live companion; loading and saving between the two is
`brain/personality/manager.py`.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import time
import wave
from pathlib import Path
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from brain.config import TRAIT_NAMES
from brain.constants import MEGABYTE
from brain.language import normalize_language

logger = logging.getLogger("deskmate.personality.profiles")

SCHEMA = 1
DIR_NAME = "personalities"
FILE_NAME = "personality.json"
VOICE_SAMPLE = "voice/reference.wav"
VOICE_TEXT_FILE = "voice/reference.txt"
MAX_SAMPLE_TEXT = 4000  # a minute of speech is about a thousand characters
THUMBNAIL = "thumbnail.png"

MAX_ENGINES = 16
MAX_NOTES = 200  # the cap the live memory notes already have
MAX_NOTE_CHARS = 500
MAX_NAME_CHARS = 60
MAX_PERSONA_CHARS = 2000
MAX_SAMPLE_BYTES = 8 * MEGABYTE
MAX_SAMPLE_SECONDS = 60.0
MAX_SAMPLE_NAME = 120

_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_ENGINE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


class ProfileError(ValueError):
    """A profile that cannot be read, saved or changed, with the reason in plain words."""


class _Doc(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)


class NoteDoc(_Doc):
    ts: float = 0.0
    note: str

    @field_validator("note")
    @classmethod
    def _note(cls, v: str) -> str:
        v = " ".join(v.split())
        if not v:
            raise ValueError("a note cannot be empty")
        if len(v) > MAX_NOTE_CHARS:
            raise ValueError(f"a note is at most {MAX_NOTE_CHARS} characters")
        return v


class MemoryDoc(_Doc):
    mode: Literal["separate", "shared"] = "separate"
    notes: list[NoteDoc] = Field(default_factory=list)

    @field_validator("notes")
    @classmethod
    def _cap(cls, v: list[NoteDoc]) -> list[NoteDoc]:
        # Keep the newest, the same rule the live notes follow.
        return sorted(v, key=lambda n: n.ts)[-MAX_NOTES:]


class BodyDoc(_Doc):
    """What the character wears. `look_spec` None means "keep whatever look is on now"."""

    look_spec: dict[str, Any] | None = None
    imported_template: str | None = None


def _plain_params(v: dict[str, Any]) -> dict[str, Any]:
    for key, value in v.items():
        if not isinstance(value, (str, int, float, bool)):
            raise ValueError(  # noqa: TRY004 -- pydantic reports ValueError
                f"{key}: only text, numbers and true/false are allowed"
            )
    return v


def _engine_name(v: str) -> str:
    v = (v or "").strip()
    if not _ENGINE.match(v):
        raise ValueError(
            "an engine name is letters, digits, - _ . (at most 64)"
        )
    return v


def clean_file_name(name: str) -> str:
    """A file's own name, for showing: no folders, no control characters, not too long."""
    last = name.replace("\\", "/").rsplit("/", 1)[-1]
    return "".join(c for c in last if c.isprintable()).strip()[:MAX_SAMPLE_NAME]


class VoiceDoc(_Doc):
    sample: str | None = None  # relative to the profile folder
    sample_name: str = (
        ""  # the file the sample came from, to show; "" if not known
    )
    sample_text: str = Field(
        default="", max_length=MAX_SAMPLE_TEXT
    )  # what the sample says, for engines that use it
    params: dict[str, Any] = Field(
        default_factory=dict
    )  # for every engine; only a seed is used
    # The preference order of the speech engines (`[voice.tts.remote.<name>]` instances): the first
    # is tried first. Empty follows the configured order; an engine not listed follows the listed
    # ones. Piper is always the last resort.
    engines: list[str] = Field(default_factory=list)
    # Each engine's own settings (a preset voice, a seed...). They belong to the engine they were
    # chosen for, so another engine, or another language's engine, never receives them.
    engine_params: dict[str, dict[str, Any]] = Field(default_factory=dict)

    @field_validator("sample_name")
    @classmethod
    def _sample_name(cls, v: str) -> str:
        return clean_file_name(v)

    @model_validator(mode="before")
    @classmethod
    def _older_shape(cls, data: Any) -> Any:
        """A profile saved when one engine could be pinned: it becomes the first of the order, and
        the settings that were shared with it become that engine's own."""
        if isinstance(data, dict) and "engine" in data:
            data = dict(data)
            engine = (data.pop("engine") or "").strip()
            if engine and not data.get("engines"):
                data["engines"] = [engine]
                if data.get("params") and not data.get("engine_params"):
                    data["engine_params"] = {engine: data["params"]}
                    data["params"] = {}
        return data

    @field_validator("engines")
    @classmethod
    def _engines(cls, v: list[str]) -> list[str]:
        names = [_engine_name(n) for n in v]
        if len(names) > MAX_ENGINES:
            raise ValueError(f"at most {MAX_ENGINES} engines")
        return list(dict.fromkeys(names))  # no repeats, order kept

    @field_validator("params")
    @classmethod
    def _params(cls, v: dict[str, Any]) -> dict[str, Any]:
        return _plain_params(v)

    @field_validator("engine_params")
    @classmethod
    def _engine_params(
        cls, v: dict[str, dict[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for name, settings in v.items():
            if settings:  # an engine with nothing set has no entry
                out[_engine_name(name)] = _plain_params(settings)
        return out

    @field_validator("sample")
    @classmethod
    def _sample(cls, v: str | None) -> str | None:
        if v is not None and v != VOICE_SAMPLE:
            raise ValueError("the sample is the profile's own voice file")
        return v

    @property
    def is_empty(self) -> bool:
        return not (
            self.sample
            or self.params
            or self.sample_text
            or self.engines
            or self.engine_params
        )


class LanguageDoc(_Doc):
    """How well this character speaks languages, and whether it mixes them. Each field left at
    its empty value follows the Language page's setting, so a character only says what is
    different about it. `fluency` is the level in any language that is not its home; the
    per-language levels are added to (and win over) the page's own."""

    home: str = ""  # "" = the Language page's home language
    fluency: int | None = Field(default=None, ge=0, le=100)  # None = the page's
    fluency_by_language: dict[str, int] = Field(default_factory=dict)
    code_switching: int | None = Field(
        default=None, ge=0, le=100
    )  # None = the page's
    gender: Literal["", "neutral", "feminine", "masculine"] = (
        ""  # "" = the page's
    )

    @field_validator("home")
    @classmethod
    def _home(cls, v: str) -> str:
        if not v.strip():
            return ""
        tag = normalize_language(v)
        if tag is None:
            raise ValueError(f"not a language tag: {v!r}")
        return tag

    @field_validator("fluency_by_language")
    @classmethod
    def _by_language(cls, v: dict[str, int]) -> dict[str, int]:
        out: dict[str, int] = {}
        for key, level in v.items():
            tag = normalize_language(key)
            if tag is None:
                raise ValueError(f"not a language tag: {key!r}")
            if isinstance(level, bool) or not 0 <= level <= 100:
                raise ValueError("fluency must be 0-100")
            out[tag] = int(level)
        return out

    @property
    def is_empty(self) -> bool:
        return not (
            self.home
            or self.fluency is not None
            or self.fluency_by_language
            or self.code_switching is not None
            or self.gender
        )


class Profile(_Doc):
    schema_version: int = Field(default=SCHEMA, alias="schema")
    id: str
    display_name: str
    created_at: float = Field(default_factory=time.time)
    saved_at: float = Field(default_factory=time.time)
    identity_name: str = ""
    persona: str = ""
    # Whether the companion may change its look: "auto" keeps an imported model and changes a
    # generated look, "locked" never changes it, "accessories" only adds or removes accessories,
    # "unlocked" may always change it.
    look_lock: Literal["auto", "locked", "accessories", "unlocked"] = "auto"
    traits: dict[str, float] = Field(default_factory=dict)
    memory: MemoryDoc = Field(default_factory=MemoryDoc)
    body: BodyDoc = Field(default_factory=BodyDoc)
    voice: VoiceDoc | None = None
    language: LanguageDoc = Field(default_factory=LanguageDoc)

    @field_validator("id")
    @classmethod
    def _id(cls, v: str) -> str:
        if not _ID.match(v):
            raise ValueError(
                "an id is lower-case letters, digits, - and _ (at most 48)"
            )
        return v

    @field_validator("display_name", "identity_name")
    @classmethod
    def _name(cls, v: str) -> str:
        v = " ".join(v.split())
        if len(v) > MAX_NAME_CHARS:
            raise ValueError(f"at most {MAX_NAME_CHARS} characters")
        return v

    @field_validator("persona")
    @classmethod
    def _persona(cls, v: str) -> str:
        v = v.strip()
        if len(v) > MAX_PERSONA_CHARS:
            raise ValueError(f"at most {MAX_PERSONA_CHARS} characters")
        return v

    @field_validator("traits")
    @classmethod
    def _traits(cls, v: dict[str, float]) -> dict[str, float]:
        unknown = sorted(set(v) - set(TRAIT_NAMES))
        if unknown:
            raise ValueError(f"unknown trait(s): {', '.join(unknown)}")
        for name, value in v.items():
            if not 0 <= value <= 100:
                raise ValueError(f"{name}: must be between 0 and 100")
        return v

    def dump(self) -> dict[str, Any]:
        return self.model_dump(mode="json", by_alias=True)


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:48].strip("-")
    return slug or "personality"


def validation_message(exc: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(p) for p in e['loc']) or 'profile'}: {e['msg'].removeprefix('Value error, ')}"
        for e in exc.errors()
    )


def _atomic_write(path: Path, data: bytes | str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    if isinstance(data, bytes):
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    else:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    os.replace(tmp, path)


def wav_info(path: Path) -> dict[str, Any] | None:
    """What the page says about a saved sample, or None if it is not there or unreadable."""
    try:
        with wave.open(str(path)) as w:
            rate = w.getframerate()
            return {
                "bytes": path.stat().st_size,
                "seconds": w.getnframes() / float(rate or 1),
                "rate": rate,
                "channels": w.getnchannels(),
            }
    except (OSError, wave.Error, EOFError):
        return None


def check_wav(data: bytes) -> None:
    """Refuse anything that is not a modest WAV: the sample is sent to a voice engine as is."""
    if len(data) > MAX_SAMPLE_BYTES:
        raise ProfileError(
            f"the voice sample is over {MAX_SAMPLE_BYTES // MEGABYTE} MB"
        )
    import io

    try:
        with wave.open(io.BytesIO(data)) as w:
            seconds = w.getnframes() / float(w.getframerate() or 1)
    except (wave.Error, EOFError):
        raise ProfileError("the voice sample must be a WAV file") from None
    if seconds <= 0:
        raise ProfileError("the voice sample is empty")
    if seconds > MAX_SAMPLE_SECONDS:
        raise ProfileError(
            f"the voice sample is longer than {MAX_SAMPLE_SECONDS:.0f} seconds"
        )


class ProfileStore:
    def __init__(self, deploy_dir: Path) -> None:
        self.root = deploy_dir / DIR_NAME

    # --- paths ---
    def folder(self, profile_id: str) -> Path:
        if not _ID.match(profile_id):
            raise ProfileError("no such personality")
        return self.root / profile_id

    def file(self, profile_id: str) -> Path:
        return self.folder(profile_id) / FILE_NAME

    def voice_sample_path(self, profile: Profile) -> Path | None:
        if profile.voice is None or not profile.voice.sample:
            return None
        return self.folder(profile.id) / profile.voice.sample

    def thumbnail_path(self, profile_id: str) -> Path:
        return self.folder(profile_id) / THUMBNAIL

    # --- reading ---
    def exists(self, profile_id: str) -> bool:
        try:
            return self.file(profile_id).is_file()
        except ProfileError:
            return False

    def get(self, profile_id: str) -> Profile:
        try:
            path = self.file(profile_id)
            profile = Profile.model_validate_json(
                path.read_text(encoding="utf-8")
            )
            # The folder is the address: a copied or half-renamed one is still itself.
            profile.id = profile_id
            return profile
        except FileNotFoundError:
            raise ProfileError(f"no personality {profile_id!r}") from None
        except (OSError, ValueError) as exc:
            detail = (
                validation_message(exc)
                if isinstance(exc, ValidationError)
                else str(exc)
            )
            raise ProfileError(
                f"personality {profile_id!r} cannot be read: {detail}"
            ) from None

    def list(self) -> list[Profile]:
        """Every readable profile, by name. A damaged one is logged and skipped."""
        if not self.root.is_dir():
            return []
        out: list[Profile] = []
        for child in sorted(self.root.iterdir()):
            if not (child / FILE_NAME).is_file():
                continue
            try:
                out.append(self.get(child.name))
            except ProfileError as exc:
                logger.warning("skipping a personality: %s", exc)
        return sorted(out, key=lambda p: p.display_name.lower())

    def find(self, name: str) -> Profile | None:
        """By id or display name, case-insensitive."""
        wanted = " ".join(name.split()).lower()
        if not wanted:
            return None
        profiles = self.list()
        for p in profiles:
            if wanted in (p.id, p.display_name.lower()):
                return p
        return None

    def new_id(self, display_name: str, current: str | None = None) -> str:
        """A free id for this name. `current` is the asker's own folder, which counts as free."""
        base = slugify(display_name)
        candidate, n = base, 2
        while candidate != current and self.folder(candidate).exists():
            candidate = f"{base[:44]}-{n}"
            n += 1
        return candidate

    # --- writing ---
    def rename(self, profile_id: str, new_id: str) -> None:
        """Move the folder with everything in it."""
        target = self.folder(new_id)
        if target.exists():
            raise ProfileError(f"the folder {new_id!r} is already there")
        try:
            os.rename(self.folder(profile_id), target)
        except OSError as exc:
            raise ProfileError(f"its folder cannot be renamed: {exc}") from None

    def save(self, profile: Profile) -> None:
        """Replace the saved document. The caller built `profile` in memory first, so a failed
        write leaves the previous file as it was."""
        profile.saved_at = time.time()
        import json

        _atomic_write(
            self.file(profile.id),
            json.dumps(profile.dump(), indent=2, ensure_ascii=False),
        )

    def set_voice_sample(self, profile_id: str, data: bytes) -> None:
        check_wav(data)
        _atomic_write(self.folder(profile_id) / VOICE_SAMPLE, data)

    def copy_voice_sample(self, profile_id: str, source: Path) -> None:
        self.set_voice_sample(profile_id, source.read_bytes())

    def remove_voice_sample(self, profile_id: str) -> None:
        folder = self.folder(profile_id)
        (folder / VOICE_SAMPLE).unlink(missing_ok=True)
        (folder / VOICE_TEXT_FILE).unlink(missing_ok=True)

    def copy_thumbnail(self, profile_id: str, source: Path) -> None:
        if not source.is_file():
            return
        target = self.thumbnail_path(profile_id)
        tmp = target.with_name(target.name + ".tmp")
        shutil.copyfile(source, tmp)
        os.replace(tmp, target)

    def delete(self, profile_id: str) -> None:
        """Remove the folder and nothing else: `state.db` and the manifest are untouched."""
        folder = self.folder(profile_id)
        if not (folder / FILE_NAME).is_file():
            raise ProfileError(f"no personality {profile_id!r}")
        shutil.rmtree(folder)
