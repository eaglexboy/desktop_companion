"""Loading, saving and managing personality profiles
(docs/ADR_PERSONALITY_PROFILES.md).

The profile folder holds a character's *last saved* state (`profiles.py`); the
traits, name and self-tier notes in `state.db` are the *live* state of the active
one. Saving copies live to file, loading copies file to live. The body goes through
`AvatarEvolution`, the voice through a runtime override on the TTS pool. Nothing
here writes `config.toml`.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import re
import threading
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Literal

from pydantic import ValidationError

from brain.appearance.blender_gen import is_build_running
from brain.appearance.manifest import atomic_write, load_manifest
from brain.appearance.spec import (
    CatalogError,
    LookSpec,
    available_custom_templates,
    fit_to_body,
    load_templates_catalog,
    look_summary,
    validate_against_catalogs,
)
from brain.appearance.thumbnails import thumbnail_path
from brain.config import TRAIT_NAMES, Settings
from brain.events import emit
from brain.evolution import AvatarEvolution, _model_title
from brain.personality.animations import (
    animation_status,
    make_animations,
)
from brain.personality.model_files import (
    ModelFiles,
    gather,
    install,
    model_path,
)
from brain.personality.package import Package, build_package, read_package
from brain.personality.profiles import (
    VOICE_SAMPLE,
    BodyDoc,
    MemoryDoc,
    NoteDoc,
    Profile,
    ProfileError,
    ProfileStore,
    VoiceDoc,
    clean_file_name,
    slugify,
    validation_message,
    wav_info,
)
from brain.personality.prompts import DEFAULT_PERSONA
from brain.personality.state import NEUTRAL_TRAIT, MemoryNote, PersonalityStore
from brain.voice.tts import TTSPool, VoiceOverride

PREVIEW_TEXT = "Hello! This is how I sound."
PREVIEW_MAX_CHARS = 300

logger = logging.getLogger("deskmate.personality.manager")

_CUSTOM_PREFIX = "custom:"
_RESET_STATE_KEYS = (
    "current_voice_id",
    "previous_voice_id",
    "staged_voice_id",
    "staged_version",
)
Greet = Callable[[Profile], Awaitable[None]]


def _look_state(profile: Profile) -> tuple[str, str | None]:
    """The agent_state entry that carries the profile's look policy ("auto" is no entry)."""
    return (
        "look_policy",
        None if profile.look_lock == "auto" else profile.look_lock,
    )


def _plain(look: LookSpec) -> LookSpec:
    """The look's body alone: no outfit and no accessories."""
    return look.model_copy(
        update={
            "wardrobe": look.wardrobe.model_copy(update={"outfit": "none"}),
            "accessories": type(look.accessories)(),
        }
    )


def _locked(method):
    """Run a method that rewrites profile files while no other one does."""

    @functools.wraps(method)
    def run(self, *args, **kwargs):
        with self._files:
            return method(self, *args, **kwargs)

    return run


class PersonalityManager:
    def __init__(
        self,
        settings: Settings,
        store: PersonalityStore,
        tts_pool: TTSPool,
        evolution: AvatarEvolution,
        *,
        greet: Greet | None = None,
        profiles: ProfileStore | None = None,
        language: Any = None,
    ) -> None:
        self._settings = settings
        self._store = store
        self._tts = tts_pool
        self._evolution = evolution
        self._greet = greet
        self._language = language  # the turn's language settings (its levels follow the active one)
        self.profiles = profiles or ProfileStore(settings.deploy_dir)
        self._busy = False
        # Held while a profile file is read and written back, so a save in another thread cannot
        # put a renamed folder back under its old name.
        self._files = threading.RLock()
        # True while a load has begun changing the look and the active one is still the
        # outgoing personality: what is worn then is not its own
        self._look_in_transit = False
        self._owns_voice = False
        self._preview_lock: asyncio.Lock | None = None
        self._tasks: set[asyncio.Task] = set()
        self._making: set[str] = set()  # bodies whose animations are being made
        self._animation_errors: dict[str, str] = {}  # body -> why it failed

    # --- what is active -------------------------------------------------------------

    @property
    def busy(self) -> bool:
        return self._busy

    @property
    def active_id(self) -> str | None:
        return self._store.get_agent_state("active_personality") or None

    def active_profile(self) -> Profile | None:
        active = self.active_id
        if active is None or not self.profiles.exists(active):
            return None
        try:
            return self.profiles.get(active)
        except ProfileError:
            return None

    @property
    def owns_voice(self) -> bool:
        """True while the active personality brings its own voice: autonomous voice selection
        and pinning are suspended then (the voice belongs to the character, ADR 2.6).
        """
        return self._owns_voice

    def restore_on_boot(self) -> None:
        """The voice override lives in memory, so put it back after a restart; an active id whose
        profile was removed behind our back is forgotten."""
        active = self.active_id
        if active is None:
            return
        profile = self.active_profile()
        if profile is None:
            logger.warning(
                "active personality %r has no profile; clearing it", active
            )
            self._store.set_agent_state("active_personality", None)
            return
        self._apply_voice(profile)
        self._apply_language(profile)

    # --- memory -----------------------------------------------------------------------

    def memory_candidates(self, limit: int = 20) -> list[MemoryNote]:
        """The notes the companion may use this turn, newest first: the user tier, plus the
        active personality's own, plus (in `shared` mode) the saved notes of every other
        `shared` personality. Without an active personality this is exactly the user tier.
        """
        notes = list(self._store.recent_memory_notes(limit))
        active = self.active_profile()
        if active is None:
            return notes
        notes += self._store.recent_self_notes(limit)
        if active.memory.mode == "shared":
            for other in self.profiles.list():
                if other.id != active.id and other.memory.mode == "shared":
                    notes += [
                        MemoryNote(-1, n.ts, n.note)
                        for n in other.memory.notes[-limit:]
                    ]
        notes.sort(key=lambda n: n.ts, reverse=True)
        return notes[:limit]

    # --- saving -------------------------------------------------------------------------

    def _look_policy(
        self,
    ) -> Literal["auto", "locked", "accessories", "unlocked"]:
        """The live look policy (the same rule the evolution code reads)."""
        value = self._store.get_agent_state("look_policy")
        if value == "locked":
            return "locked"
        if value == "accessories":
            return "accessories"
        if value == "unlocked":
            return "unlocked"
        return "auto"

    def snapshot(self, reason: str = "") -> bool:
        """Copy the live character (traits, name, self notes, the look it wears) into the
        active profile's file. A failed write leaves the previous file; never raises.
        While another personality's look is being put on, the saved look and picture stay.
        """
        with self._files:
            return self._snapshot(reason)

    def _snapshot(self, reason: str) -> bool:
        profile = self.active_profile()
        if profile is None:
            return False
        try:
            profile.traits = self._store.get_traits()
            profile.identity_name = self._store.get_identity_name()
            profile.persona = self._store.get_persona()
            profile.look_lock = self._look_policy()
            profile.memory.notes = [
                NoteDoc(ts=n.ts, note=n.note)
                for n in self._store.all_self_notes()
            ]
            keep_look = self._look_in_transit
            if not keep_look:
                spec = self._evolution.current_look_spec()
                profile.body = BodyDoc(
                    look_spec=spec.model_dump(mode="json"),
                    imported_template=(
                        spec.base_template[len(_CUSTOM_PREFIX) :]
                        if spec.base_template.startswith(_CUSTOM_PREFIX)
                        else None
                    ),
                )
            self.profiles.save(profile)
            if not keep_look:
                self._copy_thumbnail(profile.id)
        except Exception:
            logger.exception("could not save personality %r", profile.id)
            return False
        emit("personality.saved", {"id": profile.id, "reason": reason})
        return True

    def _copy_thumbnail(self, profile_id: str) -> None:
        manifest = load_manifest(self._settings.deploy_dir)
        if manifest is None:
            return
        try:
            self.profiles.copy_thumbnail(
                profile_id,
                thumbnail_path(self._settings, manifest.current_version),
            )
        except OSError:
            logger.debug("no look picture to copy", exc_info=True)

    # --- creating ---------------------------------------------------------------------

    def _current_voice(self, profile_id: str) -> VoiceDoc | None:
        """The voice the companion speaks with now, from `config.toml` and the saved selection,
        with its reference copied into the new profile."""
        for name, entry in self._settings.voice.tts.remote.items():
            if (
                not entry.enabled
                or entry.provider_type != "tts_serve"
                or not entry.voice_sample
            ):
                continue
            source = Path(entry.voice_sample).expanduser()
            try:
                self.profiles.copy_voice_sample(profile_id, source)
            except (OSError, ProfileError):
                logger.warning(
                    "voice sample of %r could not be copied: %s", name, source
                )
                continue
            return VoiceDoc(
                sample=VOICE_SAMPLE,
                sample_name=source.name,
                sample_text=entry.voice_sample_text,
                params={
                    k: v
                    for k, v in entry.params.items()
                    if isinstance(v, (str, int, float, bool))
                },
            )
        return None

    def create_from_current(self, name: str) -> Profile:
        """ "Save yourself as <name>": the live character becomes a new profile. If no
        personality was active, it becomes the active one (its live state is now that
        profile's), so the self tier starts being kept."""
        name = " ".join(name.split())
        if not name:
            raise ProfileError("a personality needs a name")
        if self.profiles.find(name) is not None:
            raise ProfileError(
                f"there is already a personality called {name!r}"
            )
        spec = self._evolution.current_look_spec()
        profile_id = self.profiles.new_id(name)
        profile = Profile(
            id=profile_id,
            display_name=name,
            identity_name=self._store.get_identity_name(),
            persona=self._store.get_persona(),
            look_lock=self._look_policy(),
            traits=self._store.get_traits(),
            memory=MemoryDoc(
                notes=[
                    NoteDoc(ts=n.ts, note=n.note)
                    for n in self._store.all_self_notes()
                ]
            ),
            body=BodyDoc(
                look_spec=spec.model_dump(mode="json"),
                imported_template=(
                    spec.base_template[len(_CUSTOM_PREFIX) :]
                    if spec.base_template.startswith(_CUSTOM_PREFIX)
                    else None
                ),
            ),
        )
        profile.voice = self._current_voice(profile_id)
        self.profiles.save(profile)
        self._copy_thumbnail(profile_id)
        if self.active_id is None:
            self._store.set_agent_state("active_personality", profile_id)
            self._apply_voice(profile)
        emit("personality.saved", {"id": profile_id, "reason": "created"})
        return profile

    def ensure_default(self) -> Profile | None:
        """An instance with no personalities gets one, made from the companion as it is and
        active, so there is always a character to edit or to come back to. Never raises.
        """
        root = self.profiles.root
        try:
            if self.active_id is not None or (
                root.is_dir() and any(p.is_dir() for p in root.iterdir())
            ):
                return None
            profile = self.create_from_current(
                self._store.get_identity_name() or "Default"
            )
        except Exception:
            logger.exception("could not create the default personality")
            return None
        logger.info(
            "created the personality %r; edit it on the Admin app's Personalities page",
            profile.display_name,
        )
        return profile

    def create_blank(self, document: dict[str, Any]) -> Profile:
        """A new profile written from the page: neutral traits unless given, no body (it
        keeps whatever look is on when loaded) and no voice unless one is added.
        """
        name = " ".join(str(document.get("display_name", "")).split())
        if not name:
            raise ProfileError("a personality needs a name")
        if self.profiles.find(name) is not None:
            raise ProfileError(
                f"there is already a personality called {name!r}"
            )
        try:
            profile = Profile.model_validate(
                {
                    "id": self.profiles.new_id(name),
                    "display_name": name,
                    "identity_name": document.get("identity_name") or name,
                    "persona": document.get("persona") or "",
                    "look_lock": document.get("look_lock") or "auto",
                    "traits": {
                        **{t: NEUTRAL_TRAIT for t in TRAIT_NAMES},
                        **(document.get("traits") or {}),
                    },
                    "memory": document.get("memory") or {},
                    "voice": document.get("voice"),
                    "language": document.get("language") or {},
                }
            )
        except ValidationError as exc:
            raise ProfileError(validation_message(exc)) from None
        self.profiles.save(profile)
        emit("personality.saved", {"id": profile.id, "reason": "created"})
        return profile

    # --- editing ------------------------------------------------------------------------

    def _renamed_id(self, current: Profile, updated: Profile) -> str | None:
        """The folder an edited profile should move to, or None to stay. It moves with a new
        name, and on any save while its folder still carries an older one.
        """
        slug = slugify(updated.display_name)
        fits = current.id == slug or re.fullmatch(
            re.escape(slug[:44]) + r"-\d+", current.id
        )
        new_name = updated.display_name != current.display_name
        if not new_name and fits:
            return None
        if self._busy:
            if new_name:
                raise ProfileError("still changing, try again in a moment")
            return None
        wanted = self.profiles.new_id(updated.display_name, current.id)
        return None if wanted == current.id else wanted

    def update(self, profile_id: str, changes: dict[str, Any]) -> Profile:
        """Apply the page's edits. The look is not editable here (it is whatever the character
        last wore) except for its model, which `change_model` handles; the voice sample has its own
        call. Editing the active personality also changes the live character, because the live
        state is what gets saved next. A new name also renames the folder, so the returned id
        can differ from the one asked for.
        """
        with self._files:
            return self._update(profile_id, changes)

    def _update(self, profile_id: str, changes: dict[str, Any]) -> Profile:
        current = self.profiles.get(profile_id)
        merged = current.dump()
        for key in (
            "display_name",
            "identity_name",
            "persona",
            "look_lock",
            "traits",
            "language",
        ):
            if key in changes:
                merged[key] = changes[key]
        if "memory" in changes:
            merged["memory"] = {**merged["memory"], **(changes["memory"] or {})}
        if "voice" in changes:
            wanted = changes["voice"] or {}
            voice = {**(merged.get("voice") or {}), **wanted}
            merged["voice"] = voice
        try:
            updated = Profile.model_validate(merged)
        except ValidationError as exc:
            raise ProfileError(validation_message(exc)) from None
        other = self.profiles.find(updated.display_name)
        if other is not None and other.id != updated.id:
            raise ProfileError(
                f"there is already a personality called {updated.display_name!r}"
            )
        if updated.voice is not None and updated.voice.is_empty:
            updated.voice = None
        active = current.id == self.active_id
        new_id = self._renamed_id(current, updated)
        if new_id is not None:
            self.profiles.rename(current.id, new_id)
            updated.id = new_id
        try:
            self.profiles.save(updated)
        except OSError:
            if new_id is not None:
                self.profiles.rename(new_id, current.id)
            raise
        if active:
            self._store.set_agent_state("active_personality", updated.id)
            self._store.set_traits(updated.traits)
            self._store.set_identity_name(
                updated.identity_name or updated.display_name
            )
            self._store.set_persona(updated.persona)
            self._store.set_agent_state(*_look_state(updated))
            self._store.replace_self_notes(
                [(n.ts, n.note) for n in updated.memory.notes]
            )
            self._apply_voice(updated)
            self._apply_language(updated)
        emit("personality.saved", {"id": updated.id, "reason": "edited"})
        return updated

    def model_choices(self) -> list[dict[str, Any]]:
        """The bodies a personality can wear: the built-in templates, then the installed models
        (a held model is left out). `id` is what a look's `base_template` holds.
        """
        built_in = sorted(
            load_templates_catalog(self._settings.catalogs_dir)["templates"]
        )
        installed = available_custom_templates(self._settings.deploy_dir)
        return [
            *(
                {"id": t, "title": t.replace("_", " "), "installed": False}
                for t in built_in
            ),
            *(
                {"id": t, "title": _model_title(t), "installed": True}
                for t in installed
            ),
        ]

    def _model_of(self, profile: Profile) -> str | None:
        """The body it wears: live for the active one, else the one it was saved wearing."""
        if profile.id == self.active_id:
            return self._evolution.current_look_spec().base_template
        spec = profile.body.look_spec
        template = spec.get("base_template") if spec else None
        return template if isinstance(template, str) else None

    async def change_model(
        self, profile_id: str, model: str, notes: list[str] | None = None
    ) -> bool:
        """Give a personality another body (the page's Model choice). Its colours stay, and so do
        its outfit and accessories where the new body can wear them; what it cannot is taken off
        and said in `notes`. The active personality changes now, which builds the look
        in the background (about half a minute); another one wears it when it is loaded. This is
        the owner's explicit choice, so it is made whatever the personality's look policy says.
        True when the model changed, False when it already wore it (or none was named).
        """
        model = (model or "").strip()
        if not model:
            return False
        profile = self.profiles.get(profile_id)
        title = next(
            (c["title"] for c in self.model_choices() if c["id"] == model), None
        )
        if title is None:
            raise ProfileError(
                f"{model!r} is not an available model (it is not installed, or it is held)"
            )
        active = profile.id == self.active_id
        try:
            base = (
                self._evolution.current_look_spec()
                if active or profile.body.look_spec is None
                else LookSpec.model_validate(profile.body.look_spec)
            )
        except ValidationError as exc:
            raise ProfileError(
                f"its look cannot be read: {validation_message(exc)}"
            ) from None
        if base.base_template == model:
            return False
        switched, removed = fit_to_body(base, model, self._settings.deploy_dir)
        try:
            validate_against_catalogs(switched, self._settings.deploy_dir)
        except CatalogError as exc:
            raise ProfileError(
                f"it cannot wear {title} with its current look: {exc}"
            ) from None
        if active:
            if self._busy or is_build_running():
                raise ProfileError("still changing, try again in a moment")
            self._evolution.schedule_generate_from_full_spec(switched)
        profile.body = BodyDoc(
            look_spec=switched.model_dump(mode="json"),
            imported_template=(
                model[len(_CUSTOM_PREFIX) :]
                if model.startswith(_CUSTOM_PREFIX)
                else None
            ),
        )
        self.profiles.save(profile)
        if removed and notes is not None:
            notes.append(f"{title} cannot wear {', '.join(removed)}: removed")
        if (
            not active
        ):  # the picture shows the old body; the next load makes a new one
            self.profiles.thumbnail_path(profile.id).unlink(missing_ok=True)
        emit("personality.saved", {"id": profile.id, "reason": "model"})
        return True

    # --- sharing: export and import (personality/package.py) ------------------------------

    def export_package(self, profile_id: str) -> tuple[str, bytes]:
        """The file for one personality: (a name for it, the bytes). What it carries is what the
        page shows, so the active one is exported as it is now, not as it was last saved.
        """
        profile = self.profiles.get(profile_id)
        document = self.detail(profile_id)["document"]
        path = self.profiles.voice_sample_path(profile)
        sample = (
            path.read_bytes() if path is not None and path.is_file() else None
        )
        look = self._look_of(profile)
        if look is not None:
            look = _plain(look)  # the base model only
        model = (
            ModelFiles()
            if look is None
            else gather(self._settings.deploy_dir, look)
        )
        picture = self.profiles.thumbnail_path(profile.id)
        return profile.id, build_package(
            document,
            sample,
            look=look,
            thumbnail=picture.read_bytes() if picture.is_file() else None,
            model_files=model.files,
            model_notes=model.notes,
        )

    def _look_of(self, profile: Profile) -> LookSpec | None:
        """The look it wears: live for the active one (the saved one while a build is making
        it), else the saved one. None if it has none of its own."""
        saved = profile.body.look_spec
        if profile.id == self.active_id and not (
            saved is not None and is_build_running()
        ):
            return self._evolution.current_look_spec()
        if saved is None:
            return None
        try:
            return LookSpec.model_validate(saved)
        except ValidationError:
            return None

    def inspect_package(self, data: bytes) -> dict[str, Any]:
        """What an import would make, for the page to show before it does."""
        pkg = read_package(data)
        name = pkg.display_name or pkg.identity_name
        return {
            "display_name": name,
            "identity_name": pkg.identity_name or name,
            "persona_chars": len(pkg.persona),
            "traits": pkg.traits,
            "has_voice": pkg.sample is not None,
            "language": pkg.language,
            "sample_text": pkg.sample_text,
            "name_taken": self.profiles.find(name) is not None,
            "suggested_name": self._free_name(name),
            "model": self._inspect_model(pkg),
        }

    def _wearable(self, look: LookSpec) -> bool:
        try:
            validate_against_catalogs(look, self._settings.deploy_dir)
        except CatalogError:
            return False
        return True

    def _inspect_model(self, pkg: Package) -> dict[str, Any] | None:
        """What importing would do about the body: it is here already, comes with the file,
        or is neither."""
        look = pkg.look
        if look is None:
            return None
        template = look.base_template
        if self._wearable(_plain(look)):
            status = "installed"
        elif model_path(look) in pkg.model_files:
            status = "included"
        else:
            status = "missing"
        return {
            "id": template,
            "title": _model_title(template) or template,
            "status": status,
            "files": len(pkg.model_files),
            "bytes": sum(len(d) for d in pkg.model_files.values()),
            "notes": pkg.model_notes,
        }

    def _free_name(self, name: str) -> str:
        if self.profiles.find(name) is None:
            return name
        n = 2
        while self.profiles.find(f"{name} {n}") is not None:
            n += 1
        return f"{name} {n}"

    def import_package(
        self,
        data: bytes,
        *,
        display_name: str | None = None,
        engines: list[str] | None = None,
        notes: list[str] | None = None,
    ) -> Profile:
        """Clone a personality from a file: a new profile with its identity, persona, temperament,
        reference voice and look, and the speech engines the importer chose, in that order. The
        model files it brings that are not installed here are installed. It has no private
        notes. What the owner should know about the result is added to `notes`.
        """
        notes = [] if notes is None else notes
        pkg: Package = read_package(data)
        engine_caps = self.engines()
        known = [e["name"] for e in engine_caps]
        chosen = list(dict.fromkeys(engines or []))
        unknown = [e for e in chosen if e not in known]
        if unknown:
            raise ProfileError(
                f"no speech engine called {', '.join(map(repr, unknown))} is set up here"
            )
        if pkg.sample is not None:
            relevant = chosen or known
            cloning_by_name = {e["name"]: e["cloning"] for e in engine_caps}
            if not any(cloning_by_name.get(e) for e in relevant):
                notes.append(
                    "this personality brings a reference voice sample, but "
                    f"{'the engine' if len(relevant) == 1 else 'none of the engines'} it would "
                    "speak with has cloning enabled -- set cloning = true under its "
                    "[voice.tts.remote.<name>] entry in config.toml and restart the brain, "
                    "or it will speak with that engine's own voice instead"
                )
        name = " ".join((display_name or "").split()) or self._free_name(
            pkg.display_name or pkg.identity_name or "Imported"
        )
        voice: dict[str, Any] | None = None
        if chosen or pkg.sample_text:
            voice = {"engines": chosen, "sample_text": pkg.sample_text}
        profile = self.create_blank(
            {
                "display_name": name,
                "identity_name": pkg.identity_name or name,
                "persona": pkg.persona,
                "traits": pkg.traits,
                "voice": voice,
                "language": pkg.language,
            }
        )
        installed: list[Path] = []
        try:
            if pkg.sample is not None:
                profile = self.set_voice_sample(
                    profile.id, pkg.sample, pkg.sample_name
                )
            if pkg.look is not None:
                profile = self._give_look(
                    profile, pkg.look, pkg, installed, notes
                )
        except (ProfileError, OSError) as exc:
            self.profiles.delete(profile.id)
            for path in installed:
                path.unlink(missing_ok=True)
            raise ProfileError(f"the import failed: {exc}") from None
        return profile

    def _give_look(
        self,
        profile: Profile,
        look: LookSpec,
        pkg: Package,
        installed: list[Path],
        notes: list[str],
    ) -> Profile:
        """Install the model the file brings and save its look on the imported profile, if it
        can be worn here."""
        look = _plain(look)
        report = install(self._settings.deploy_dir, look, pkg.model_files)
        installed.extend(report.added)
        notes.extend(pkg.model_notes)
        if report.kept:
            notes.append(
                f"“{report.kept}” is already installed and differs from the file's; yours is used"
            )
        if not self._wearable(look):
            notes.append(
                f"the model {_model_title(look.base_template)!r} cannot be worn here, so it keeps "
                "the current look until you choose a model"
            )
            return profile
        template = look.base_template
        profile.body = BodyDoc(
            look_spec=look.model_dump(mode="json"),
            imported_template=(
                template.removeprefix(_CUSTOM_PREFIX)
                if template.startswith(_CUSTOM_PREFIX)
                else None
            ),
        )
        self.profiles.save(profile)
        if pkg.thumbnail is not None:
            atomic_write(
                self.profiles.thumbnail_path(profile.id), pkg.thumbnail
            )
        return profile

    @_locked
    def set_voice_sample(
        self, profile_id: str, data: bytes | None, name: str = ""
    ) -> Profile:
        """Replace (or with None remove) the profile's reference voice. `name` is what the
        file was called, kept to show."""
        profile = self.profiles.get(profile_id)
        voice = profile.voice or VoiceDoc()
        if data is None:
            self.profiles.remove_voice_sample(profile_id)
            voice.sample = None
            voice.sample_name = ""
        else:
            self.profiles.set_voice_sample(profile_id, data)
            voice.sample = VOICE_SAMPLE
            voice.sample_name = clean_file_name(name)
        profile.voice = None if voice.is_empty else voice
        self.profiles.save(profile)
        if profile.id == self.active_id:
            self._apply_voice(profile)
        return profile

    @_locked
    def delete(self, profile_id: str) -> None:
        """Remove the folder. Deleting the active one also drops its live private notes and
        puts the configured voice back; the companion itself carries on as it is.
        """
        was_active = profile_id == self.active_id
        if was_active and self._busy:
            raise ProfileError("still changing, try again in a moment")
        self.profiles.delete(profile_id)
        if was_active:
            self._store.set_agent_state("active_personality", None)
            self._store.replace_self_notes([])
            self._tts.set_voice_override(None)
            self._owns_voice = False
            self._apply_language(None)
        emit("personality.deleted", {"id": profile_id})

    # --- loading ------------------------------------------------------------------------

    def _check(self, profile: Profile) -> tuple[LookSpec | None, str | None]:
        """Step 1 of a load: everything that can be known to fail, before anything changes.
        Returns the look to wear (None = keep the current one) or a plain reason.
        """
        if (
            profile.voice
            and profile.voice.sample
            and not (
                self.profiles.folder(profile.id) / profile.voice.sample
            ).is_file()
        ):
            return None, "its voice sample is missing"
        spec: LookSpec | None = None
        if profile.body.look_spec is not None:
            try:
                spec = LookSpec.model_validate(profile.body.look_spec)
                validate_against_catalogs(spec, self._settings.deploy_dir)
            except ValidationError as exc:
                return None, f"its look is not valid: {validation_message(exc)}"
            except CatalogError as exc:
                return None, f"its look cannot be built here: {exc}"
        template = profile.body.imported_template
        if template and (
            f"{_CUSTOM_PREFIX}{template}"
            not in available_custom_templates(self._settings.deploy_dir)
        ):
            return None, f"the model {template!r} is not installed (or is held)"
        return spec, None

    def start_load(self, name: str) -> tuple[bool, str]:
        """Check the request and, if it can go ahead, start the load in the background.
        Returns (started, a line to tell the user). A load is refused, never queued, while a
        build or another load is running."""
        profile = self.profiles.find(name)
        if profile is None:
            known = ", ".join(p.display_name for p in self.profiles.list())
            return False, (
                f"I don't have a personality called {name!r}. "
                + (f"I have: {known}." if known else "None are saved yet.")
            )
        if profile.id == self.active_id:
            return False, f"I'm already {profile.display_name}."
        if self._busy or is_build_running():
            return False, "I'm still changing, ask me again in a moment."
        spec, problem = self._check(profile)
        if (
            problem is None
            and spec is not None
            and spec.base_template in self._making
        ):
            return False, (
                "I'm still making that one's animations, ask me again in a minute or two."
            )
        if problem is not None:
            emit(
                "personality.load_failed",
                {"id": profile.id, "error": problem},
            )
            return False, f"I can't become {profile.display_name}: {problem}."
        self._busy = True
        task = asyncio.ensure_future(self._load(profile, spec))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        note = (
            ""
            if self.active_id is not None
            else " (What I have earned so far isn't saved as a personality, so it will be lost.)"
        )
        return True, f"Okay, becoming {profile.display_name}...{note}"

    async def _load(self, profile: Profile, spec: LookSpec | None) -> bool:
        emit("personality.loading", {"id": profile.id})
        try:
            # What the outgoing character earned is saved first, so a failure below loses nothing.
            await asyncio.to_thread(self.snapshot, "swap")
            self._look_in_transit = True
            if spec is not None and not await self._evolution.apply_look(spec):
                emit(
                    "personality.load_failed",
                    {"id": profile.id, "error": "the look could not be built"},
                )
                return False
            self._store.replace_live_character(
                traits=profile.traits,
                name=profile.identity_name or profile.display_name,
                persona=profile.persona,
                self_notes=[(n.ts, n.note) for n in profile.memory.notes],
                agent_state={
                    "active_personality": profile.id,
                    **dict([_look_state(profile)]),
                    **{key: None for key in _RESET_STATE_KEYS},
                },
            )
            self._look_in_transit = False
            if spec is not None:
                self._copy_thumbnail(profile.id)
            self._apply_voice(profile, warn=True)
            self._apply_language(profile)
            if self._tts.has_remote:
                await self._tts.warm_up(
                    self._settings.voice_cache_dir / "_warmup.wav"
                )
            emit("personality.loaded", {"id": profile.id})
            if self._greet is not None:
                try:
                    await self._greet(profile)
                except Exception:
                    logger.exception("greeting after a personality load failed")
            return True
        except Exception as exc:
            logger.exception("loading personality %r failed", profile.id)
            emit(
                "personality.load_failed",
                {"id": profile.id, "error": str(exc)[:200]},
            )
            return False
        finally:
            self._busy = False
            self._look_in_transit = False

    def _apply_language(self, profile: Profile | None) -> None:
        """Lay the personality's own language levels over the Language page's (none: the page's
        alone). They are the levels of whoever is active, so they come and go with it.
        """
        if self._language is not None:
            self._language.set_character(
                None
                if profile is None or profile.language.is_empty
                else profile.language
            )

    def _apply_voice(self, profile: Profile, *, warn: bool = False) -> None:
        """Point the speech engines at the active personality's voice. A personality speaks with
        its own sample or, with none, with the engine's own voice: the clip configured for the
        engine in `config.toml` belongs to the companion when no personality is active.
        """
        voice = profile.voice or VoiceDoc()
        sample = self.profiles.voice_sample_path(profile)
        if sample is not None and not sample.is_file():
            sample = None
        if warn and sample is not None and not self._tts.can_clone:
            logger.warning(
                "personality %r has a voice sample but no speech engine can use it; "
                "the configured voice is used",
                profile.id,
            )
        self._tts.set_voice_override(
            VoiceOverride(
                sample,
                voice.sample_text,
                dict(voice.params),
                None,
                sample is None,
                tuple(voice.engines),
                {k: dict(v) for k, v in voice.engine_params.items()},
            )
        )
        # Whether automatic voice selection (seed picking) stays out of the way: only when the
        # personality says something about its voice.
        self._owns_voice = (
            sample is not None
            or bool(voice.params)
            or bool(voice.engines)
            or bool(voice.engine_params)
        )

    # --- trying a voice -----------------------------------------------------------------

    def engines(self) -> list[dict[str, Any]]:
        """The speech engines a voice can name, in their configured order (the Voice section)."""
        return self._tts.engines()

    async def engine_settings(self, name: str) -> dict[str, Any] | None:
        """What an engine says it accepts, for the Voice section's controls; None if it cannot say."""
        return await self._tts.describe(name)

    async def preview_voice(
        self,
        profile_id: str,
        text: str,
        *,
        engine: str | None,
        sample_text: str,
        params: dict[str, Any],
        use_sample: bool = True,
        engines: list[str] | None = None,
        engine_params: dict[str, dict[str, Any]] | None = None,
    ) -> tuple[bytes, str]:
        """Speak `text` with the draft voice the page is showing: the personality's saved sample
        plus the order, the settings and the sample text as typed (`engine` names the one engine to
        hear; none uses the order). With no sample the engine speaks with
        its own voice, and `use_sample` False does the same for this preview only, to compare with
        and without the sample (a sample takes priority over a seed). Nothing is saved or changed, and it
        does not touch what the companion speaks with. Returns (wav, the engine that spoke).
        """
        profile = self.profiles.get(profile_id)
        text = " ".join(text.split())[:PREVIEW_MAX_CHARS] or PREVIEW_TEXT
        sample = (
            self.profiles.voice_sample_path(profile) if use_sample else None
        )
        if sample is not None and not sample.is_file():
            sample = None
        override = VoiceOverride(
            sample,
            sample_text,
            dict(params),
            None,
            sample is None,
            tuple(engines or ()),
            {k: dict(v) for k, v in (engine_params or {}).items()},
        )
        if self._preview_lock is None:
            self._preview_lock = asyncio.Lock()
        out = self._settings.voice_cache_dir / f"_preview_{profile_id}.wav"
        async with self._preview_lock:  # one at a time: a CPU engine is slow
            try:
                used = await self._tts.preview(
                    text,
                    out,
                    override=override,
                    engine=(engine or "").strip() or None,
                    language=self._settings.language.default,
                )
                return await asyncio.to_thread(out.read_bytes), used
            finally:
                out.unlink(missing_ok=True)

    # --- what the page and the tools show -----------------------------------------------

    def summary(self, profile: Profile) -> dict[str, Any]:
        spec_text = None
        spec = profile.body.look_spec
        if spec is not None:
            try:
                spec_text = look_summary(LookSpec.model_validate(spec))
            except ValidationError:
                spec_text = "(its look cannot be read)"
        return {
            "id": profile.id,
            "display_name": profile.display_name,
            "identity_name": profile.identity_name,
            "has_persona": bool(profile.persona),
            "look_lock": profile.look_lock,
            "active": profile.id == self.active_id,
            "traits": profile.traits,
            "memory_mode": profile.memory.mode,
            "notes": len(profile.memory.notes),
            "voice": (
                {
                    "sample": bool(profile.voice.sample),
                    "params": profile.voice.params,
                    "engines": profile.voice.engines,
                    "engine_params": profile.voice.engine_params,
                }
                if profile.voice
                else None
            ),
            "body": spec_text,
            "imported_template": profile.body.imported_template,
            "model": self._model_of(profile),
            "has_picture": self.profiles.thumbnail_path(profile.id).is_file(),
            "created_at": profile.created_at,
            "saved_at": profile.saved_at,
        }

    def listing(self) -> dict[str, Any]:
        return {
            "active": self.active_id,
            "busy": self._busy,
            "trait_names": list(TRAIT_NAMES),
            "default_persona": DEFAULT_PERSONA,
            "models": self.model_choices(),
            "personalities": [self.summary(p) for p in self.profiles.list()],
        }

    def detail(self, profile_id: str) -> dict[str, Any]:
        profile = self.profiles.get(profile_id)
        doc = profile.dump()
        doc["model"] = self._model_of(profile)
        # The saved copy is stale for the active one: show what it is now.
        if profile.id == self.active_id:
            doc["traits"] = self._store.get_traits()
            doc["identity_name"] = self._store.get_identity_name()
            doc["persona"] = self._store.get_persona()
            doc["look_lock"] = self._look_policy()
            doc["memory"]["notes"] = [
                {"ts": n.ts, "note": n.note}
                for n in self._store.all_self_notes()
            ]
        path = self.profiles.voice_sample_path(profile)
        return {
            **self.summary(profile),
            "document": doc,
            "sample_info": None if path is None else wav_info(path),
            "export_notes": self._export_notes(profile),
            "animations": self.animations(profile),
        }

    def _export_notes(self, profile: Profile) -> list[str]:
        """What an export would leave out or the owner should check about the model."""
        look = self._look_of(profile)
        if look is None:
            return []
        try:
            return gather(self._settings.deploy_dir, look).notes
        except OSError:
            return []

    # --- the animations of a converted body (personality/animations.py) --------------------

    def animations(self, profile: Profile) -> dict[str, Any] | None:
        """Which animation packs are refitted to the body it wears, and which could be. None
        when its body plays the shared packs as they are."""
        look = self._look_of(profile)
        if look is None:
            return None
        status = animation_status(self._settings.deploy_dir, look)
        if status is None:
            return None
        template = look.base_template
        return {
            **status,
            "working": template in self._making,
            "error": self._animation_errors.get(template, ""),
        }

    def start_animations(self, profile_id: str) -> tuple[bool, str]:
        """Refit the packs its body lacks, in the background (it needs Blender and takes a
        while). Returns (started, a line to tell the user)."""
        profile = self.profiles.get(profile_id)
        look = self._look_of(profile)
        status = self.animations(profile)
        if look is None or status is None:
            return False, "Its model needs no animations made for it."
        template = look.base_template
        if status["working"]:
            return False, "Its animations are already being made."
        if not status["missing"]:
            if status["ready"]:
                return False, "Its animations are all there."
            return False, (
                "Its model has no animations, and no animation pack that fits it is installed."
            )
        if not status["blender"]:
            return False, (
                "Blender is not installed here, so its animations cannot be made."
            )
        self._making.add(template)
        self._animation_errors.pop(template, None)
        task = asyncio.ensure_future(
            self._make_animations(profile.id, template, status["missing"])
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return True, (
            f"Making {len(status['missing'])} animation pack(s) for its model; this takes a minute or so."
        )

    async def _make_animations(
        self, profile_id: str, template: str, packs: list[str]
    ) -> None:
        made: list[str] = []
        error = "stopped before it finished"
        try:
            made, error = await asyncio.to_thread(
                make_animations,
                self._settings.deploy_dir,
                template.removeprefix(_CUSTOM_PREFIX),
                packs,
            )
        finally:
            self._making.discard(template)
            if error:
                self._animation_errors[template] = error
        # a companion already wearing the body has to be built again to play them
        if (
            made
            and not self._busy
            and not is_build_running()
            and self._evolution.current_look_spec().base_template == template
        ):
            self._evolution.schedule_generate_from_full_spec(
                self._evolution.current_look_spec()
            )
        emit(
            "personality.animations",
            {"id": profile_id, "made": made, "error": error},
        )

    def describe_for_chat(self) -> str:
        profiles = self.profiles.list()
        if not profiles:
            return "No personalities are saved yet."
        active = self.active_id
        return "; ".join(
            f"{p.display_name}{' (me now)' if p.id == active else ''}"
            for p in profiles
        )
