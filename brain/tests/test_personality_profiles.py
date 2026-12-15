"""Personality profiles (docs/ADR_PERSONALITY_PROFILES.md): the files, the live/saved split, the
tiered memory, the voice override, loading, and the brain's endpoints for the Admin page.
"""

from __future__ import annotations

import base64
import io
import json
import wave
import zipfile
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from fastapi.testclient import TestClient

import brain.personality.manager as manager_module
from brain import auth
from brain.appearance.spec import (
    CatalogError,
    LookSpec,
    PaletteSpec,
    WardrobeSpec,
)
from brain.config import MOOD_NAMES, TRAIT_NAMES, Settings, TTSRemoteEntry
from brain.language import TurnLanguage
from brain.llm_pool import LLMClient, LLMPool, Message
from brain.main import app, build_app_state
from brain.personality import animations
from brain.personality.manager import PersonalityManager
from brain.personality.profiles import (
    BodyDoc,
    Profile,
    ProfileError,
    ProfileStore,
    check_wav,
)
from brain.personality.reflect import run_reflection
from brain.personality.state import PersonalityStore
from brain.tests.test_main import _settings as brain_settings
from brain.tests.test_main import _wire_fakes
from brain.voice.tts import TTSBackend, TTSCapabilities, TTSPool, VoiceOverride
from brain.voice.tts_remote import TTSServeBackend


def _profile(**fields: Any) -> Profile:
    """A profile from plain dicts, the way the files hold it (pydantic validates them)."""
    return Profile(**fields)


def _wav(seconds: float = 0.5) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"\x00\x00" * int(8000 * seconds))
    return buf.getvalue()


def _look(**over) -> LookSpec:
    fields = {
        "base_template": "primitive_blob",
        "has_face": True,
        "palette": PaletteSpec(
            primary="#4A90D9",
            secondary="#FFFFFF",
            accent="#F5A623",
            emissive="#7FD1FF",
        ),
        "wardrobe": WardrobeSpec(),
    }
    fields.update(over)
    return LookSpec.model_validate(fields)


# --- the files ---------------------------------------------------------------------------------


def test_a_profile_round_trips_and_is_found_by_name(tmp_path):
    profiles = ProfileStore(tmp_path)
    p = _profile(id="mascot", display_name="Mascot", traits={"humor": 70})
    profiles.save(p)
    got, found = profiles.get("mascot"), profiles.find("MASCOT")
    assert got is not None and got.traits == {"humor": 70}
    assert found is not None and found.id == "mascot"
    assert found.display_name == "Mascot"
    assert profiles.find("nobody") is None
    raw = json.loads(
        (tmp_path / "personalities/mascot/personality.json").read_text(
            encoding="utf-8"
        )
    )
    assert raw["schema"] == 1 and raw["id"] == "mascot"


@pytest.mark.parametrize("bad", ["../x", "Mascot", "", "a/b", "-x", "x" * 60])
def test_an_unsafe_id_is_refused(tmp_path, bad):
    with pytest.raises(ProfileError):
        ProfileStore(tmp_path).folder(bad)


def test_traits_must_be_known_and_in_range():
    with pytest.raises(ValueError, match="unknown trait"):
        _profile(id="a", display_name="A", traits={"charisma": 3})
    with pytest.raises(ValueError, match="between 0 and 100"):
        _profile(id="a", display_name="A", traits={"humor": 101})


def test_notes_are_capped_to_the_newest_200():
    p = _profile(
        id="a",
        display_name="A",
        memory={"notes": [{"ts": i, "note": f"n{i}"} for i in range(250)]},
    )
    assert len(p.memory.notes) == 200 and p.memory.notes[0].note == "n50"


def test_voice_params_must_be_plain_values():
    with pytest.raises(ValueError):
        _profile(id="a", display_name="A", voice={"params": {"x": {"y": 1}}})


def test_a_voice_sample_must_be_a_modest_wav(tmp_path):
    check_wav(_wav())
    with pytest.raises(ProfileError, match="WAV"):
        check_wav(b"not audio")
    with pytest.raises(ProfileError, match="longer"):
        check_wav(_wav(61))
    profiles = ProfileStore(tmp_path)
    profiles.save(_profile(id="a", display_name="A"))
    profiles.set_voice_sample("a", _wav())
    assert (tmp_path / "personalities/a/voice/reference.wav").is_file()


def test_a_damaged_profile_is_skipped_in_the_list(tmp_path):
    profiles = ProfileStore(tmp_path)
    profiles.save(_profile(id="good", display_name="Good"))
    bad = tmp_path / "personalities/bad"
    bad.mkdir()
    (bad / "personalities.json").write_text("{")
    (bad / "personality.json").write_text("{not json")
    assert [p.id for p in profiles.list()] == ["good"]
    with pytest.raises(ProfileError, match="cannot be read"):
        profiles.get("bad")


def test_new_ids_do_not_collide_and_delete_removes_only_the_folder(tmp_path):
    profiles = ProfileStore(tmp_path)
    profiles.save(_profile(id="mascot", display_name="Mascot"))
    assert profiles.new_id("Mascot") == "mascot-2"
    assert profiles.new_id("Çrazy  Name!") == "razy-name"
    other = tmp_path / "keep.txt"
    other.write_text("x")
    profiles.delete("mascot")
    assert not (tmp_path / "personalities/mascot").exists() and other.exists()
    with pytest.raises(ProfileError):
        profiles.delete("mascot")


# --- the live state -------------------------------------------------------------------------------


def test_replace_live_character_is_one_swap(tmp_path):
    store = PersonalityStore(tmp_path / "s.db", TRAIT_NAMES, MOOD_NAMES)
    store.adjust_traits({"humor": 30})
    store.nudge_mood({"energy": 30})
    store.add_memory_note("the user is Ana")
    store.set_agent_state("current_voice_id", "remote:x:seed:3")
    store.replace_live_character(
        traits={"humor": 10},
        name="Butler",
        self_notes=[(1.0, "disapproves of sneakers")],
        agent_state={"active_personality": "butler", "current_voice_id": None},
    )
    traits = store.get_traits()
    assert (
        traits["humor"] == 10 and traits["patience"] == 50
    )  # not given = neutral
    assert store.get_identity_name() == "Butler"
    assert store.get_mood()["energy"] == 50
    assert [n.note for n in store.all_self_notes()] == [
        "disapproves of sneakers"
    ]
    assert store.get_agent_state("active_personality") == "butler"
    assert store.get_agent_state("current_voice_id") is None
    # the user tier is untouched
    assert [n.note for n in store.recent_memory_notes()] == ["the user is Ana"]


def test_self_notes_are_pruned_to_the_newest(tmp_path):
    store = PersonalityStore(tmp_path / "s.db", TRAIT_NAMES, MOOD_NAMES)
    for i in range(5):
        store.add_self_note(f"n{i}", ts=float(i))
    store.prune_self_notes(keep=2)
    assert [n.note for n in store.all_self_notes()] == ["n3", "n4"]


# --- reflection tiers -------------------------------------------------------------------------------


class _Scripted(LLMClient):
    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.prompts: list[str] = []

    async def chat(
        self, messages: list[Message], *, max_tokens: int = 1024, **kw
    ) -> str:
        self.prompts.append(messages[-1]["content"])
        return self.reply


async def _reflect(tmp_path, notes, tiered):
    store = PersonalityStore(tmp_path / "s.db", TRAIT_NAMES, MOOD_NAMES)
    store.log_interaction("user", "hello")
    client = _Scripted(json.dumps({"memory_notes": notes}))
    await run_reflection(store, LLMPool([("l", client, [])]), tiered=tiered)
    return store, client


async def test_tiered_reflection_sends_user_facts_to_the_shared_tier(tmp_path):
    store, client = await _reflect(
        tmp_path,
        [
            {"tier": "user", "note": "the user is Ana"},
            {"tier": "self", "note": "we joke about toast"},
            {"tier": "maybe", "note": "unclear"},
            {"note": "no tier at all"},
            "a bare string",
        ],
        tiered=True,
    )
    assert [n.note for n in store.recent_memory_notes()] == ["the user is Ana"]
    assert {n.note for n in store.all_self_notes()} == {
        "we joke about toast",
        "unclear",
        "no tier at all",
        "a bare string",
    }  # anything unsure is private
    assert '"tier"' in client.prompts[0]


async def test_untiered_reflection_is_unchanged(tmp_path):
    store, client = await _reflect(tmp_path, ["plain note"], tiered=False)
    assert [n.note for n in store.recent_memory_notes()] == ["plain note"]
    assert store.all_self_notes() == []
    assert '"tier"' not in client.prompts[0]


# --- the voice override ---------------------------------------------------------------------------------


def _serve(tmp_path, **entry) -> tuple[TTSServeBackend, list[dict]]:
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(
            200, json={"audio_base64": base64.b64encode(_wav()).decode()}
        )

    backend = TTSServeBackend(
        TTSRemoteEntry(base_url="http://tts.invalid", **entry)
    )
    backend._http = httpx.AsyncClient(
        base_url="http://tts.invalid", transport=httpx.MockTransport(handler)
    )
    return backend, sent


async def test_a_cloning_engine_uses_the_personalities_sample_and_params(
    tmp_path,
):
    own = tmp_path / "own.wav"
    own.write_bytes(_wav())
    mine = tmp_path / "mine.wav"
    mine.write_bytes(_wav(1))
    backend, sent = _serve(
        tmp_path,
        voice_sample=str(own),
        voice_sample_text="own text",
        params={"seed": 9},
    )
    out = tmp_path / "o.wav"
    await backend.synthesize("hi", out)
    assert "seed" not in sent[0] and sent[0]["reference_text"] == "own text"
    own_audio = sent[0]["audio_base64"]

    backend.set_voice_override(
        VoiceOverride(mine, "my words", {"seed": 1, "temperature": 0.5})
    )
    await backend.synthesize("hi", out)
    assert sent[1]["audio_base64"] != own_audio
    assert (
        sent[1]["reference_text"] == "my words"
        and sent[1]["temperature"] == 0.5
    )
    assert "seed" not in sent[1]  # a sample beats a seed

    backend.set_voice_override(None)
    await backend.synthesize("hi", out)
    assert sent[2]["audio_base64"] == own_audio


async def test_a_seed_engine_takes_only_the_seed(tmp_path):
    mine = tmp_path / "mine.wav"
    mine.write_bytes(_wav())
    backend, sent = _serve(tmp_path, seed_voices={"female": [4]})
    backend.set_voice_override(
        VoiceOverride(mine, "", {"seed": 7, "temperature": 0.5})
    )
    await backend.synthesize("hi", tmp_path / "o.wav")
    assert sent[0]["seed"] == 7
    assert "audio_base64" not in sent[0] and "temperature" not in sent[0]


async def test_an_engine_with_neither_ignores_the_override(tmp_path):
    mine = tmp_path / "mine.wav"
    mine.write_bytes(_wav())
    backend, sent = _serve(tmp_path)
    backend.set_voice_override(VoiceOverride(mine, "", {"seed": 7}))
    await backend.synthesize("hi", tmp_path / "o.wav")
    assert "seed" not in sent[0] and "audio_base64" not in sent[0]


class _Spy(TTSBackend):
    def __init__(self) -> None:
        self.override: VoiceOverride | None = None

    async def synthesize(self, text, out_wav_path, **kw) -> None:
        return None

    def set_voice_override(self, override):
        self.override = override


def test_the_pool_hands_the_override_to_every_remote():
    a, b = _Spy(), _Spy()
    pool = TTSPool(
        [("a", a), ("b", b)],
        None,
        capabilities={"a": TTSCapabilities(cloning=True)},
    )
    voice = VoiceOverride(None, "", {"seed": 1})
    pool.set_voice_override(voice)
    # each engine is handed the voice (no settings of its own: only the shared ones)
    assert a.override == voice and b.override == voice
    assert pool.voice_override is voice
    assert pool.can_clone
    pool.set_voice_override(None)
    assert a.override is None


# --- the manager ----------------------------------------------------------------------------------------


class _Evolution:
    """Stands in for AvatarEvolution: the current look, and applying one."""

    def __init__(self, spec: LookSpec) -> None:
        self.spec = spec
        self.applied: list[LookSpec] = []
        self.scheduled: list[LookSpec] = []
        self.ok = True

    def current_look_spec(self) -> LookSpec:
        return self.spec

    def schedule_generate_from_full_spec(self, spec) -> None:
        self.scheduled.append(spec)

    async def apply_look(self, spec, *, source="personality") -> bool:
        self.applied.append(spec)
        if self.ok:
            self.spec = spec
        return self.ok


class _Rig:
    def __init__(self, tmp_path: Path, monkeypatch) -> None:
        self.settings = Settings.model_validate(
            {
                "storage": {
                    "workspace_dir": str(tmp_path / "ws"),
                    "deploy_dir": str(tmp_path / "deploy"),
                },
                "llm": {
                    "local": {"base_url": "http://127.0.0.1:1/v1", "model": "m"}
                },
            }
        )
        self.settings.ensure_dirs()
        self.store = PersonalityStore(
            tmp_path / "s.db", TRAIT_NAMES, MOOD_NAMES, identity_name="Deskmate"
        )
        self.spy = _Spy()
        self.pool = TTSPool(
            [("r", self.spy)],
            None,
            capabilities={"r": TTSCapabilities(cloning=True)},
        )
        self.evolution = _Evolution(_look())
        self.language = TurnLanguage(self.settings.language, self.store)
        self.greeted: list[str] = []

        async def greet(profile):
            self.greeted.append(profile.display_name)

        self.manager = PersonalityManager(
            self.settings,
            self.store,
            self.pool,
            cast(Any, self.evolution),
            greet=greet,
            language=self.language,
        )
        monkeypatch.setattr(manager_module, "is_build_running", lambda: False)
        monkeypatch.setattr(
            manager_module, "validate_against_catalogs", lambda spec, d: None
        )

    async def settle(self) -> None:
        import asyncio

        while self.manager.busy:
            await asyncio.sleep(0.01)
        await asyncio.gather(*list(self.manager._tasks), return_exceptions=True)


@pytest.fixture
def rig(tmp_path, monkeypatch):
    return _Rig(tmp_path, monkeypatch)


def _saved(rig, name, **doc):
    return rig.manager.create_blank({"display_name": name, **doc})


def test_creating_from_the_companion_captures_it_and_activates_the_first(rig):
    rig.store.adjust_traits({"humor": 20})
    rig.store.set_identity_name("Jarvis")
    rig.store.add_memory_note("the user is Ana")
    p = rig.manager.create_from_current("Jarvis Prime")
    assert p.id == "jarvis-prime" and p.identity_name == "Jarvis"
    assert p.traits["humor"] == 70 and p.memory.notes == []  # clean self tier
    assert p.body.look_spec["base_template"] == "primitive_blob"
    assert rig.manager.active_id == "jarvis-prime"
    with pytest.raises(ProfileError, match="already"):
        rig.manager.create_from_current("jarvis prime")


def test_a_new_name_renames_the_folder_and_keeps_it_active(rig):
    rig.manager.create_from_current("Deskmate")
    rig.manager.set_voice_sample("deskmate", _wav(), "ref.wav")
    updated = rig.manager.update("deskmate", {"display_name": "Vanguard"})
    assert updated.id == "vanguard" and rig.manager.active_id == "vanguard"
    assert not rig.manager.profiles.folder("deskmate").exists()
    path = rig.manager.profiles.voice_sample_path(updated)
    assert path is not None and path.is_file()
    assert rig.pool.voice_override.sample == path


def test_an_older_folder_name_is_fixed_by_any_save(rig):
    rig.manager.profiles.save(_profile(id="deskmate", display_name="Vanguard"))
    updated = rig.manager.update("deskmate", {"identity_name": "Van"})
    assert updated.id == "vanguard"
    assert [p.id for p in rig.manager.profiles.list()] == ["vanguard"]


def test_a_rename_takes_a_free_folder_and_a_numbered_one_stays(rig):
    _saved(rig, "Mascot")
    (rig.manager.profiles.root / "butler").mkdir()  # something else is there
    updated = rig.manager.update("mascot", {"display_name": "Butler"})
    assert updated.id == "butler-2"
    assert rig.manager.update("butler-2", {"persona": "x"}).id == "butler-2"


def test_an_instance_without_personalities_gets_an_active_default(rig):
    rig.store.adjust_traits({"humor": 20})
    made = rig.manager.ensure_default()
    assert made is not None and made.display_name == "Deskmate"
    assert rig.manager.active_id == "deskmate" and made.traits["humor"] == 70
    assert rig.manager.ensure_default() is None


def test_no_default_is_added_beside_existing_personalities(rig):
    _saved(rig, "Butler")
    assert rig.manager.ensure_default() is None
    assert rig.manager.active_id is None


def test_creating_a_second_one_does_not_change_who_is_active(rig):
    rig.manager.create_from_current("First")
    rig.manager.create_from_current("Second")
    assert rig.manager.active_id == "first"


def test_the_companions_configured_voice_is_copied_in(rig, tmp_path):
    sample = tmp_path / "ref.wav"
    sample.write_bytes(_wav())
    rig.settings.voice.tts.remote["pocket"] = TTSRemoteEntry(
        base_url="http://x",
        voice_sample=str(sample),
        voice_sample_text="hello",
        params={"seed": 1},
    )
    p = rig.manager.create_from_current("Miss")
    assert (
        p.voice
        and p.voice.sample_text == "hello"
        and p.voice.params == {"seed": 1}
    )
    assert (
        rig.manager.profiles.folder("miss") / "voice/reference.wav"
    ).read_bytes() == _wav()
    assert rig.manager.owns_voice and rig.pool.voice_override.params == {
        "seed": 1
    }


async def test_loading_swaps_everything_and_greets(rig):
    rig.manager.create_from_current("Home")
    rig.store.adjust_traits({"humor": 15})  # earned since the snapshot
    rig.store.add_self_note("home note")
    target = _look(base_template="primitive_blob", has_face=False)
    rig.manager.profiles.save(
        _profile(
            id="butler",
            display_name="Butler",
            identity_name="Jeeves",
            traits={"formality": 95},
            memory={"notes": [{"ts": 1, "note": "dislikes slang"}]},
            body={"look_spec": target.model_dump(mode="json")},
            voice={"params": {"seed": 3}},
        )
    )
    started, text = rig.manager.start_load("butler")
    assert started and "Butler" in text
    _saved(rig, "Third")
    assert (
        rig.manager.start_load("third")[1]
        == "I'm still changing, ask me again in a moment."
    )
    await rig.settle()
    assert rig.manager.active_id == "butler"
    assert rig.store.get_identity_name() == "Jeeves"
    assert rig.store.get_traits()["formality"] == 95
    assert [n.note for n in rig.store.all_self_notes()] == ["dislikes slang"]
    assert rig.evolution.applied == [target]
    assert (
        rig.pool.voice_override.params == {"seed": 3} and rig.manager.owns_voice
    )
    assert rig.greeted == ["Butler"]
    # what the outgoing character earned was saved first
    home = rig.manager.profiles.get("home")
    assert home.traits["humor"] == 65 and [
        n.note for n in home.memory.notes
    ] == ["home note"]
    # and loading it back restores that
    assert rig.manager.start_load("Home")[0]
    await rig.settle()
    assert (
        rig.store.get_traits()["humor"] == 65
        and rig.store.get_traits()["formality"] != 95
    )


async def test_loading_does_not_save_the_incoming_look_into_the_outgoing_one(
    rig,
):
    """The look is built while the outgoing personality is still the active one, and a
    finished look change saves the active one."""
    rig.manager.create_from_current("Home")
    worn = rig.manager.profiles.get("home").body.look_spec
    target = _look(has_face=False)
    rig.manager.profiles.save(
        _profile(
            id="other",
            display_name="Other",
            body={"look_spec": target.model_dump(mode="json")},
        )
    )
    apply_look = rig.evolution.apply_look

    async def apply_and_save(spec, *, source="personality"):
        ok = await apply_look(spec, source=source)
        rig.manager.snapshot("look")  # as brain.pipeline does when it is done
        return ok

    rig.evolution.apply_look = apply_and_save
    assert rig.manager.start_load("other")[0]
    await rig.settle()
    assert rig.manager.active_id == "other"
    assert rig.manager.profiles.get("home").body.look_spec == worn
    # once the load is over, a look change is saved again
    rig.evolution.spec = _look(seed=7)
    assert rig.manager.snapshot("look")
    assert rig.manager.profiles.get("other").body.look_spec["seed"] == 7


async def test_a_new_body_takes_off_what_it_cannot_wear(rig):
    avocado = _install_model(rig, "avocado")
    rig.evolution.spec = _look(
        accessories={"socket_neck": "scarf", "socket_orbit": "floating_cube"}
    )
    (
        rig.settings.deploy_dir / "assets/custom_templates/avocado.caps.json"
    ).write_text(json.dumps({"supported_sockets": [], "capabilities": {}}))
    rig.manager.create_from_current("Home")
    p = _saved(rig, "Fruit")
    notes: list[str] = []

    assert await rig.manager.change_model(p.id, avocado, notes) is True

    spec = rig.manager.profiles.get(p.id).body.look_spec
    assert not any(spec["accessories"].values())
    assert notes == ["avocado cannot wear scarf, floating cube: removed"]
    # the face is the new body's, not the one carried over from the faceless one
    assert spec["has_face"] is False
    assert (
        await rig.manager.change_model(p.id, "standard_humanoid_female") is True
    )
    assert rig.manager.profiles.get(p.id).body.look_spec["has_face"] is True


async def test_a_failed_look_leaves_the_previous_personality_in_place(rig):
    rig.manager.create_from_current("Home")
    rig.store.adjust_traits({"humor": 10})
    rig.evolution.ok = False
    other = _look(has_face=False)
    rig.manager.profiles.save(
        _profile(
            id="other",
            display_name="Other",
            traits={"humor": 1},
            body={"look_spec": other.model_dump(mode="json")},
        )
    )
    assert rig.manager.start_load("other")[0]
    await rig.settle()
    assert rig.manager.active_id == "home"
    assert rig.store.get_traits()["humor"] == 60 and rig.greeted == []
    assert not rig.manager.busy


def test_a_load_that_cannot_work_is_refused_up_front(rig):
    rig.manager.create_from_current("Home")
    rig.manager.profiles.save(
        _profile(
            id="x", display_name="X", voice={"sample": "voice/reference.wav"}
        )
    )
    started, text = rig.manager.start_load("x")
    assert not started and "voice sample is missing" in text
    rig.manager.profiles.save(
        _profile(id="y", display_name="Y", body={"imported_template": "ghost"})
    )
    assert "not installed" in rig.manager.start_load("y")[1]
    assert "I have: Home, X, Y" in rig.manager.start_load("nope")[1]
    assert rig.manager.start_load("home")[1] == "I'm already Home."
    assert rig.manager.active_id == "home" and not rig.manager.busy


def test_a_load_waits_for_a_running_build(rig, monkeypatch):
    rig.manager.create_from_current("Home")
    _saved(rig, "Other")
    monkeypatch.setattr(manager_module, "is_build_running", lambda: True)
    assert rig.manager.start_load("other") == (
        False,
        "I'm still changing, ask me again in a moment.",
    )


def test_memory_is_the_user_tier_plus_the_visible_self_tier(rig):
    rig.store.add_memory_note("user fact")
    assert [n.note for n in rig.manager.memory_candidates()] == [
        "user fact"
    ]  # V1
    rig.manager.create_from_current("A")
    rig.store.add_self_note("a private")
    rig.manager.profiles.save(
        _profile(
            id="b",
            display_name="B",
            memory={
                "mode": "separate",
                "notes": [{"ts": 5, "note": "b private"}],
            },
        )
    )
    notes = {n.note for n in rig.manager.memory_candidates()}
    assert notes == {"user fact", "a private"}  # never another character's


def test_shared_personalities_see_each_others_saved_notes_mutually(rig):
    rig.manager.create_from_current("A")
    rig.manager.update("a", {"memory": {"mode": "shared"}})
    rig.manager.profiles.save(
        _profile(
            id="b",
            display_name="B",
            memory={
                "mode": "shared",
                "notes": [{"ts": 5, "note": "b persona"}],
            },
        )
    )
    rig.manager.profiles.save(
        _profile(
            id="c",
            display_name="C",
            memory={
                "mode": "separate",
                "notes": [{"ts": 6, "note": "c private"}],
            },
        )
    )
    assert "b persona" in {n.note for n in rig.manager.memory_candidates()}
    assert "c private" not in {n.note for n in rig.manager.memory_candidates()}


def test_editing_the_active_personality_changes_the_live_character(rig):
    rig.manager.create_from_current("A")
    rig.manager.update(
        "a",
        {
            "display_name": "Alpha",
            "identity_name": "Al",
            "traits": {"humor": 12},
            "memory": {"notes": [{"ts": 1, "note": "kept"}]},
            "voice": {"params": {"seed": 5}},
        },
    )
    assert (
        rig.store.get_traits()["humor"] == 12
        and rig.store.get_identity_name() == "Al"
    )
    assert [n.note for n in rig.store.all_self_notes()] == ["kept"]
    assert rig.pool.voice_override.params == {"seed": 5}
    assert rig.manager.profiles.get("alpha").display_name == "Alpha"
    # clearing the voice leaves a personality with no sample: the engine's own voice, no clone
    rig.manager.update("alpha", {"voice": {"params": {}}})
    assert rig.manager.profiles.get("alpha").voice is None
    assert rig.pool.voice_override.no_reference
    assert rig.pool.voice_override.sample is None


def test_editing_an_inactive_one_leaves_the_live_character_alone(rig):
    rig.manager.create_from_current("A")
    _saved(rig, "B")
    before = rig.store.get_traits()
    rig.manager.update("b", {"traits": {"humor": 3}})
    assert rig.store.get_traits() == before


def test_an_edit_is_validated_and_names_stay_unique(rig):
    rig.manager.create_from_current("A")
    _saved(rig, "B")
    with pytest.raises(ProfileError, match="humour|charisma|unknown trait"):
        rig.manager.update("b", {"traits": {"charisma": 1}})
    with pytest.raises(ProfileError, match="already"):
        rig.manager.update("b", {"display_name": "a"})
    with pytest.raises(ProfileError, match="empty"):
        rig.manager.update(
            "b", {"memory": {"notes": [{"ts": 1, "note": "  "}]}}
        )


def test_a_blank_personality_starts_neutral_without_a_body_or_voice(rig):
    p = _saved(rig, "Fresh", traits={"humor": 80})
    assert p.traits["humor"] == 80 and p.traits["patience"] == 50
    assert (
        p.body.look_spec is None
        and p.voice is None
        and p.identity_name == "Fresh"
    )
    with pytest.raises(ProfileError):
        rig.manager.create_blank({"display_name": "  "})


def test_voice_sample_set_and_removed(rig):
    rig.manager.create_from_current("A")
    rig.manager.set_voice_sample("a", _wav())
    assert rig.manager.profiles.get("a").voice.sample == "voice/reference.wav"
    assert rig.manager.owns_voice and rig.pool.voice_override.sample.is_file()
    with pytest.raises(ProfileError):
        rig.manager.set_voice_sample("a", b"junk")
    rig.manager.set_voice_sample("a", None)
    assert (
        rig.manager.profiles.get("a").voice is None
        and not rig.manager.owns_voice
    )


def test_deleting_the_active_one_hands_back_the_default_voice(rig):
    rig.manager.create_from_current("A")
    rig.manager.update("a", {"voice": {"params": {"seed": 2}}})
    rig.store.add_self_note("private")
    rig.manager.delete("a")
    assert rig.manager.active_id is None and rig.pool.voice_override is None
    assert rig.store.all_self_notes() == [] and not rig.manager.profiles.exists(
        "a"
    )
    assert rig.manager.memory_candidates() == []
    with pytest.raises(ProfileError):
        rig.manager.delete("a")


def test_snapshot_saves_live_state_and_nothing_without_an_active_one(rig):
    assert rig.manager.snapshot() is False
    rig.manager.create_from_current("A")
    rig.store.adjust_traits({"humor": 7})
    rig.store.add_self_note("later")
    rig.evolution.spec = _look(has_face=False)
    assert rig.manager.snapshot("test")
    saved = rig.manager.profiles.get("a")
    assert saved.traits["humor"] == 57 and saved.memory.notes[0].note == "later"
    assert saved.body.look_spec["has_face"] is False


def test_a_restart_restores_the_voice_and_forgets_a_missing_profile(rig):
    rig.manager.create_from_current("A")
    rig.manager.update("a", {"voice": {"params": {"seed": 2}}})
    rig.pool.set_voice_override(None)
    rig.manager.restore_on_boot()
    assert rig.pool.voice_override.params == {"seed": 2}
    rig.manager.profiles.delete("a")
    rig.manager.restore_on_boot()
    assert rig.manager.active_id is None


def test_the_listing_shows_what_the_page_needs(rig):
    rig.manager.create_from_current("A")
    _saved(rig, "B")
    listing = rig.manager.listing()
    assert listing["active"] == "a" and listing["trait_names"] == list(
        TRAIT_NAMES
    )
    by_id = {p["id"]: p for p in listing["personalities"]}
    assert by_id["a"]["active"] and not by_id["b"]["active"]
    assert by_id["a"]["body"] and by_id["b"]["body"] is None
    detail = rig.manager.detail("a")
    assert (
        detail["document"]["traits"] == rig.store.get_traits()
    )  # live, not stale


# --- the skills ----------------------------------------------------------------------------------------------


async def test_the_skills_drive_the_manager(rig):
    from brain.skills.builtin import register_builtin
    from brain.skills.registry import SkillRegistry

    class State:
        personalities = rig.manager

    reg = SkillRegistry()
    register_builtin(reg)
    skills = {s["name"] for s in reg.describe()}
    assert {
        "load_personality",
        "list_personalities",
        "save_personality",
        "create_personality",
    } <= skills

    async def run(skill: str, **a) -> str:
        reply = await reg._skills[skill].handler(a, State())
        assert reply is not None
        return reply

    assert await run("list_personalities") == "No personalities are saved yet."
    assert "saved myself" in await run("create_personality", name="Home")
    assert await run("save_personality") == "saved"
    assert "already" in await run("create_personality", name="home")
    assert "(me now)" in await run("list_personalities")
    assert "I don't have" in await run("load_personality", name="ghost")


# --- the brain's endpoints (what the Admin page calls) -----------------------------------------------------------------


@pytest.fixture
def api(tmp_path, monkeypatch):
    settings = brain_settings(tmp_path)
    built = build_app_state(settings)
    _wire_fakes(built)
    monkeypatch.setattr("brain.main.build_app_state", lambda *a, **kw: built)
    monkeypatch.setattr(
        manager_module, "validate_against_catalogs", lambda spec, d: None
    )
    with TestClient(app, headers=auth.bearer_headers(built.auth_token)) as c:
        # most of these tests start from an instance with no personalities
        assert c.delete("/personalities/deskmate").status_code == 200
        yield c, built


def test_a_first_start_has_a_default_and_a_rename_answers_with_the_new_id(
    tmp_path, monkeypatch
):
    built = build_app_state(brain_settings(tmp_path))
    _wire_fakes(built)
    monkeypatch.setattr("brain.main.build_app_state", lambda *a, **kw: built)
    with TestClient(app, headers=auth.bearer_headers(built.auth_token)) as c:
        assert c.get("/health").json()["active_personality"] == "deskmate"
        renamed = c.put(
            "/personalities/deskmate", json={"display_name": "Vanguard"}
        )
        assert renamed.status_code == 200
        assert renamed.json()["id"] == "vanguard"
        assert c.get("/health").json()["active_personality"] == "vanguard"


def test_the_endpoints_add_edit_load_and_delete(api):
    client, _state = api
    assert client.get("/personalities").json()["personalities"] == []
    made = client.post(
        "/personalities",
        json={"display_name": "Mascot", "traits": {"humor": 90}},
    )
    assert (
        made.status_code == 201
        and made.json()["document"]["traits"]["humor"] == 90
    )
    assert (
        client.post(
            "/personalities", json={"display_name": "mascot"}
        ).status_code
        == 422
    )
    saved = client.post(
        "/personalities", json={"display_name": "Me", "from_current": True}
    )
    assert (
        saved.status_code == 201
        and client.get("/health").json()["active_personality"] == "me"
    )

    edited = client.put(
        "/personalities/mascot",
        json={"identity_name": "Mas", "traits": {"humor": 20}},
    )
    assert edited.status_code == 200 and edited.json()["identity_name"] == "Mas"
    assert (
        client.put(
            "/personalities/mascot", json={"traits": {"x": 1}}
        ).status_code
        == 422
    )
    assert client.get("/personalities/nobody").status_code == 404

    sample = base64.b64encode(_wav()).decode()
    voice = client.put(
        "/personalities/mascot/voice", json={"audio_base64": sample}
    )
    assert voice.status_code == 200 and voice.json()["voice"]["sample"] is True
    assert (
        client.put(
            "/personalities/mascot/voice", json={"audio_base64": "!!"}
        ).status_code
        == 422
    )
    assert (
        client.put(
            "/personalities/mascot/voice",
            json={"audio_base64": base64.b64encode(b"x").decode()},
        ).status_code
        == 422
    )
    assert (
        client.put(
            "/personalities/mascot/voice", json={"audio_base64": None}
        ).json()["voice"]
        is None
    )

    assert (
        client.post("/personalities/me/load").status_code == 409
    )  # already active
    assert client.post("/personalities/save").json() == {"status": "saved"}
    assert client.get("/personalities/mascot/picture.png").status_code == 404
    assert client.delete("/personalities/mascot").json() == {
        "status": "deleted"
    }
    assert client.delete("/personalities/mascot").status_code == 404
    assert [
        p["id"] for p in client.get("/personalities").json()["personalities"]
    ] == ["me"]


def test_saving_without_an_active_personality_is_a_conflict(api):
    client, _ = api
    assert client.post("/personalities/save").status_code == 409


# --- a pinned speech engine and the voice preview ------------------------------------------


class _Voice(TTSBackend):
    """Writes a short WAV and records which override each request was made under."""

    def __init__(self, name: str, fail: bool = False) -> None:
        self.name, self.fail = name, fail
        self.calls: list[tuple[str, Any]] = []
        self._override: VoiceOverride | None = None

    def set_voice_override(self, override):
        self._override = override

    async def synthesize(self, text, out_wav_path, **kw) -> None:
        from brain.voice.tts import effective_override

        self.calls.append((text, effective_override(self._override)))
        if self.fail:
            raise RuntimeError(f"{self.name} is down")
        out_wav_path.write_bytes(_wav(0.1))


def _engines(**fail):
    a, b, piper = (
        _Voice("a", fail.get("a", False)),
        _Voice("b"),
        _Voice("piper"),
    )
    pool = TTSPool([("a", a), ("b", b)], piper)
    return pool, a, b, piper


async def test_the_order_decides_who_speaks_first_and_the_rest_are_fallbacks(
    tmp_path,
):
    pool, a, b, _piper = _engines()
    pool.set_voice_override(VoiceOverride(order=("b",)))
    assert await pool.synthesize("hi", tmp_path / "o.wav") == "b"
    assert not a.calls

    b.fail = True  # the first fails: the next still speaks
    assert await pool.synthesize("hi", tmp_path / "o.wav") == "a"

    pool.set_voice_override(VoiceOverride(order=("nope",)))  # unknown: ignored
    b.fail = False
    assert await pool.synthesize("hi", tmp_path / "o.wav") == "a"
    fresh, _a, _b, _p = _engines()  # (the failed engine above is cooling down)
    fresh.set_voice_override(VoiceOverride(order=("b", "a")))
    assert await fresh.synthesize("hi", tmp_path / "o.wav") == "b"
    fresh.set_voice_override(None)
    assert await fresh.synthesize("hi", tmp_path / "o.wav") == "a"


async def test_a_preview_asks_only_the_named_engine_and_leaves_the_live_voice(
    tmp_path,
):
    pool, a, b, piper = _engines(a=True)
    live = VoiceOverride(None, "", {"seed": 1})
    pool.set_voice_override(live)
    draft = VoiceOverride(None, "", {}, engine_params={"a": {"seed": 9}})
    with pytest.raises(RuntimeError, match="a is down"):  # no fallback hides it
        await pool.preview("hi", tmp_path / "o.wav", override=draft, engine="a")
    assert not b.calls and not piper.calls
    assert a.calls[0][1].engine == "a" and a.calls[0][1].params == {"seed": 9}
    assert pool.voice_override is live
    # and it started no cooldown: the pool still routes to "a" first afterwards
    assert pool.engines()[0]["cooling_down"] is False

    used = await pool.preview(
        "hi", tmp_path / "o.wav", override=VoiceOverride(), engine="b"
    )
    assert used == "b" and (tmp_path / "o.wav").is_file()
    assert (
        await pool.preview(
            "hi", tmp_path / "o.wav", override=VoiceOverride(), engine="local"
        )
        == "local"
    )
    with pytest.raises(RuntimeError, match="no speech engine"):
        await pool.preview(
            "hi", tmp_path / "o.wav", override=VoiceOverride(), engine="zzz"
        )


async def test_an_unpinned_preview_uses_the_normal_routing(tmp_path):
    pool, _a, _b, _piper = _engines()
    used = await pool.preview(
        "hi", tmp_path / "o.wav", override=VoiceOverride(None, "", {})
    )
    assert used == "a"


def test_the_pool_lists_its_engines_with_piper_last():
    pool, *_ = _engines()
    assert [e["name"] for e in pool.engines()] == ["a", "b", "local"]
    assert pool.engines()[-1]["kind"] == "local"


def test_an_engine_name_is_a_plain_name():
    from pydantic import ValidationError

    from brain.personality.profiles import VoiceDoc

    assert VoiceDoc(engines=[" pocket_cpu ", "b", "pocket_cpu"]).engines == [
        "pocket_cpu",
        "b",
    ]
    with pytest.raises(ValidationError):
        VoiceDoc(engines=["../x"])
    with pytest.raises(ValidationError):
        VoiceDoc(engine_params={"../x": {"seed": 1}})
    with pytest.raises(ValidationError):
        VoiceDoc(engine_params={"a": {"seed": [1]}})
    assert VoiceDoc(
        engine_params={"a": {}}
    ).is_empty  # nothing set, nothing kept


def test_a_profile_saved_with_one_pinned_engine_still_reads():
    from brain.personality.profiles import VoiceDoc

    old = VoiceDoc.model_validate(
        {"engine": "pocket_cpu", "params": {"seed": 3}, "sample_text": "x"}
    )
    assert old.engines == ["pocket_cpu"]
    assert old.engine_params == {"pocket_cpu": {"seed": 3}} and old.params == {}
    plain = VoiceDoc.model_validate({"engine": None, "params": {"seed": 3}})
    assert plain.engines == [] and plain.params == {"seed": 3}


def test_an_order_and_engine_settings_are_saved_applied_and_make_a_voice(rig):
    p = _saved(rig, "Mascot")
    rig.manager.update(
        p.id,
        {
            "voice": {
                "engines": ["r"],
                "engine_params": {"r": {"voice": "alba"}},
            }
        },
    )
    saved = rig.manager.profiles.get(p.id).voice
    assert saved.engines == ["r"] and saved.engine_params == {
        "r": {"voice": "alba"}
    }
    detail = rig.manager.detail(p.id)["voice"]
    assert detail["engines"] == ["r"]
    assert detail["engine_params"] == {"r": {"voice": "alba"}}

    rig.manager._apply_voice(rig.manager.profiles.get(p.id))
    assert rig.pool.voice_override.order == ("r",)
    assert (
        rig.spy.override.engine == "r"
    )  # the engine is told these are its own
    assert rig.spy.override.params == {"voice": "alba"}
    assert rig.manager.owns_voice

    rig.manager.update(p.id, {"voice": {"engines": [], "engine_params": {}}})
    assert rig.manager.profiles.get(p.id).voice is None  # nothing left of it


async def test_the_manager_previews_the_drafted_voice_without_saving(
    rig, tmp_path
):
    spy = _Voice("r")
    rig.pool = TTSPool(
        [("r", spy)], None, capabilities={"r": TTSCapabilities(cloning=True)}
    )
    rig.manager._tts = rig.pool
    p = _saved(rig, "Mascot")
    rig.manager.set_voice_sample(p.id, _wav())

    wav, used = await rig.manager.preview_voice(
        p.id,
        "  Hello   there ",
        engine="r",
        sample_text="said",
        params={"seed": 4},
        engine_params={"r": {"voice": "alba"}},
    )
    assert used == "r" and wav[:4] == b"RIFF"
    text, override = spy.calls[0]
    assert text == "Hello there"
    assert override.sample is not None and override.sample_text == "said"
    assert override.params == {"voice": "alba"} and override.engine == "r"
    assert rig.pool.voice_override is None  # live voice untouched
    saved = rig.manager.profiles.get(p.id)
    assert saved.voice is None or (
        saved.voice.params == {} and saved.voice.engine_params == {}
    )  # nothing saved
    assert not list(
        rig.settings.voice_cache_dir.glob("_preview_*")
    )  # cleaned up

    await rig.manager.preview_voice(
        p.id, "", engine=None, sample_text="", params={}
    )
    assert (
        spy.calls[1][0] == "Hello! This is how I sound."
    )  # blank text: the default line
    with pytest.raises(ProfileError):
        await rig.manager.preview_voice(
            "ghost", "x", engine=None, sample_text="", params={}
        )


def test_the_engine_list_and_preview_endpoints(api, tmp_path):
    client, state = api
    engines = client.get("/personalities/engines")
    assert engines.status_code == 200 and "engines" in engines.json()

    client.post("/personalities", json={"display_name": "Mascot"})
    state.personalities._tts = TTSPool([("v", _Voice("v"))], None)
    ok = client.post(
        "/personalities/voice/preview",
        json={"id": "mascot", "text": "hi", "engine": "v"},
    )
    assert ok.status_code == 200 and ok.content[:4] == b"RIFF"
    assert ok.headers["x-voice-engine"] == "v"
    assert (
        client.post(
            "/personalities/voice/preview",
            json={"id": "ghost", "text": "hi"},
        ).status_code
        == 404
    )
    broken = client.post(
        "/personalities/voice/preview",
        json={"id": "mascot", "text": "hi", "engine": "missing"},
    )
    assert broken.status_code == 502 and "missing" in broken.json()["detail"]


async def test_a_seed_reaches_an_engine_whose_own_settings_take_one(tmp_path):
    backend, sent = _serve(
        tmp_path, params={"seed": 1}
    )  # no seed pools, like Pocket
    backend.set_voice_override(VoiceOverride(None, "", {"seed": 7}))
    await backend.synthesize("hi", tmp_path / "o.wav")
    assert sent[0]["seed"] == 7

    plain, sent2 = _serve(tmp_path)  # takes no seed at all
    plain.set_voice_override(VoiceOverride(None, "", {"seed": 7}))
    await plain.synthesize("hi", tmp_path / "o.wav")
    assert "seed" not in sent2[0]


async def test_a_preview_can_leave_the_sample_out(rig):
    spy = _Voice("r")
    rig.pool = TTSPool([("r", spy)], None)
    rig.manager._tts = rig.pool
    p = _saved(rig, "Mascot")
    rig.manager.set_voice_sample(p.id, _wav())
    for use in (True, False):
        await rig.manager.preview_voice(
            p.id, "hi", engine=None, sample_text="", params={}, use_sample=use
        )
    assert spy.calls[0][1].sample is not None
    assert spy.calls[1][1].sample is None


async def test_no_reference_speaks_without_any_clip_even_the_configured_one(
    tmp_path,
):
    configured = tmp_path / "configured.wav"
    configured.write_bytes(_wav())
    backend, sent = _serve(
        tmp_path, params={"seed": 1}, voice_sample=str(configured)
    )
    own = sent
    await backend.synthesize("hi", tmp_path / "o.wav")
    assert "audio_base64" in own[0]  # no override: the configured clip

    backend.set_voice_override(
        VoiceOverride(None, "", {})
    )  # a personality with no sample
    await backend.synthesize("hi", tmp_path / "o.wav")
    assert "audio_base64" in own[1]  # still the configured clip

    backend.set_voice_override(VoiceOverride(None, "", {"seed": 5}, None, True))
    await backend.synthesize("hi", tmp_path / "o.wav")
    assert "audio_base64" not in own[2] and "reference_text" not in own[2]
    assert own[2]["seed"] == 5  # and a seed is heard

    mine = tmp_path / "mine.wav"
    mine.write_bytes(_wav())
    backend.set_voice_override(VoiceOverride(mine, "", {}, None, True))
    await backend.synthesize("hi", tmp_path / "o.wav")
    assert "audio_base64" in own[3]  # an own sample wins over "no reference"


def test_a_personality_without_a_sample_speaks_without_the_configured_clip(rig):
    p = _saved(rig, "Mascot")  # no voice at all
    rig.manager._apply_voice(rig.manager.profiles.get(p.id))
    assert rig.pool.voice_override.no_reference  # not the clip from config.toml
    assert (
        not rig.manager.owns_voice
    )  # and automatic voice selection carries on

    rig.manager.set_voice_sample(p.id, _wav())
    rig.manager._apply_voice(rig.manager.profiles.get(p.id))
    assert not rig.pool.voice_override.no_reference  # its own sample is used
    assert rig.pool.voice_override.sample is not None and rig.manager.owns_voice

    rig.manager.set_voice_sample(p.id, None)  # removed again
    rig.manager._apply_voice(rig.manager.profiles.get(p.id))
    assert rig.pool.voice_override.no_reference


async def test_a_preview_without_a_sample_drops_the_configured_one(rig):
    spy = _Voice("r")
    rig.pool = TTSPool([("r", spy)], None)
    rig.manager._tts = rig.pool
    p = _saved(rig, "Mascot")
    await rig.manager.preview_voice(  # no sample saved: none to use
        p.id, "hi", engine=None, sample_text="", params={}
    )
    rig.manager.set_voice_sample(p.id, _wav())
    for use in (True, False):
        await rig.manager.preview_voice(
            p.id, "hi", engine=None, sample_text="", params={}, use_sample=use
        )
    assert [c[1].no_reference for c in spy.calls] == [True, False, True]
    assert spy.calls[1][1].sample is not None and spy.calls[2][1].sample is None


async def test_each_engine_gets_only_its_own_settings(tmp_path):
    from brain.voice.tts import _for_engine

    mine = tmp_path / "mine.wav"
    mine.write_bytes(_wav())
    voice = VoiceOverride(
        mine,
        "",
        {"seed": 2},
        None,
        False,
        ("a", "b"),
        {"a": {"voice": "alba", "seed": 4}, "b": {"voice": "marius"}},
    )
    # What each engine is told: the sample, and the settings chosen for that engine alone.
    for_a, for_b = _for_engine("a", voice), _for_engine("b", voice)
    assert for_a is not None and for_b is not None
    assert for_a.engine == "a" and for_a.params == {"voice": "alba", "seed": 4}
    assert (
        for_a.sample == mine and for_a.order == () and for_a.engine_params == {}
    )
    assert for_b.params == {"voice": "marius"}
    other = _for_engine(
        "c", voice
    )  # none of its own: the shared settings, as before
    assert other is not None
    assert other.engine is None and other.params == {"seed": 2}
    assert _for_engine("a", None) is None

    # An engine with its own settings and no sample takes them as typed (a preset voice, a seed).
    backend, sent = _serve(tmp_path, params={"seed": 1})
    backend.set_voice_override(
        VoiceOverride(None, "", {"voice": "alba", "seed": 9}, "pocket", True)
    )
    await backend.synthesize("hi", tmp_path / "o.wav")
    assert sent[0]["voice"] == "alba" and sent[0]["seed"] == 9
    assert "audio_base64" not in sent[0]

    # An engine with none of its own still gets only a seed it can take.
    backend.set_voice_override(
        VoiceOverride(None, "", {"voice": "alba", "seed": 9}, None, True)
    )
    await backend.synthesize("hi", tmp_path / "o.wav")
    assert "voice" not in sent[1] and sent[1]["seed"] == 9


async def test_a_previewed_order_and_settings_reach_the_right_engines(tmp_path):
    a, b, piper = _Voice("a"), _Voice("b"), _Voice("piper")
    pool = TTSPool([("a", a), ("b", b)], piper)
    draft = VoiceOverride(
        order=("b", "a"),
        engine_params={"a": {"seed": 1}, "b": {"voice": "eve"}},
    )
    used = await pool.preview("hi", tmp_path / "o.wav", override=draft)
    assert used == "b" and not a.calls  # the order is followed
    assert (
        b.calls[0][1].params == {"voice": "eve"} and b.calls[0][1].engine == "b"
    )

    b.fail = True  # the first fails; the next is asked with its own settings
    used = await pool.preview("hi", tmp_path / "o.wav", override=draft)
    assert used == "a" and a.calls[0][1].params == {"seed": 1}


async def test_an_engine_describes_its_settings_without_the_brains_own_fields(
    tmp_path,
):
    caps = {
        "engine": "pocket-tts",
        "model": "m",
        "reference_audio": {"required": False, "note": "optional"},
        "parameters": [
            {"name": "text", "type": "string"},
            {"name": "audio_base64", "type": "string"},
            {"name": "language", "type": "string"},
            {"name": "seed", "type": "integer", "description": "d", "min": 1},
            {"name": "voice", "type": "string", "enum": ["alba", "eve"]},
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=caps)

    backend = TTSServeBackend(TTSRemoteEntry(base_url="http://tts.invalid"))
    backend._http = httpx.AsyncClient(
        base_url="http://tts.invalid", transport=httpx.MockTransport(handler)
    )
    got = await backend.describe()
    assert [p["name"] for p in got["parameters"]] == ["seed", "voice"]
    assert got["parameters"][1]["enum"] == ["alba", "eve"] and got["clones"]
    assert backend.can_describe
    off = TTSServeBackend(
        TTSRemoteEntry(base_url="http://tts.invalid", capabilities_endpoint="")
    )
    assert not off.can_describe

    pool = TTSPool([("pocket", backend), ("quiet", off)], None)
    described = await pool.describe("pocket")
    assert described is not None and described["engine"] == "pocket-tts"
    assert (
        await pool.describe("quiet") is None
        and await pool.describe("zzz") is None
    )
    assert [e["settings"] for e in pool.engines()] == [True, False]


BUTLER = "You are a French butler. Say “Oui, Monsieur” now and then."


async def test_persona_is_saved_loaded_and_edited_with_the_character(rig):
    # The live description is saved with the character...
    rig.store.set_persona(BUTLER)
    home = rig.manager.create_from_current("Home")
    assert home.persona == BUTLER and rig.manager.summary(home)["has_persona"]
    # ...a load replaces it (an empty one clears the previous character's)...
    rig.manager.profiles.save(
        _profile(
            id="plain",
            display_name="Plain",
            body={"look_spec": _look().model_dump(mode="json")},
        )
    )
    assert rig.manager.start_load("plain")[0]
    await rig.settle()
    assert rig.store.get_persona() == ""
    # ...an edit to the active one is live at once and saved...
    rig.manager.update("plain", {"persona": f"  {BUTLER} \n"})
    assert rig.store.get_persona() == BUTLER
    assert rig.manager.profiles.get("plain").persona == BUTLER
    assert rig.manager.detail("plain")["document"]["persona"] == BUTLER
    # ...and loading the first one back restores its own text.
    assert rig.manager.start_load("home")[0]
    await rig.settle()
    assert rig.store.get_persona() == BUTLER


def test_persona_is_limited_and_a_blank_created_character_can_have_one(rig):
    with pytest.raises(ProfileError, match="at most 2000"):
        rig.manager.create_blank(
            {"display_name": "Long", "persona": "x" * 2001}
        )
    made = rig.manager.create_blank(
        {"display_name": "Butler", "persona": BUTLER}
    )
    assert made.persona == BUTLER
    # an older file with no such field still loads
    assert _profile(id="old", display_name="Old").persona == ""


async def test_the_look_policy_is_saved_loaded_and_edited_with_the_personality(
    rig,
):
    rig.store.set_agent_state("look_policy", "locked")
    home = rig.manager.create_from_current("Home")
    assert home.look_lock == "locked"
    assert rig.manager.summary(home)["look_lock"] == "locked"
    # a personality saved without one is automatic, and loading it clears the live rule
    rig.manager.profiles.save(
        _profile(
            id="plain",
            display_name="Plain",
            body={"look_spec": _look().model_dump(mode="json")},
        )
    )
    assert rig.manager.start_load("plain")[0]
    await rig.settle()
    assert rig.store.get_agent_state("look_policy") is None
    # editing the active one is live at once
    rig.manager.update("plain", {"look_lock": "accessories"})
    assert rig.store.get_agent_state("look_policy") == "accessories"
    assert rig.manager.detail("plain")["document"]["look_lock"] == "accessories"
    rig.manager.update("plain", {"look_lock": "unlocked"})
    assert rig.store.get_agent_state("look_policy") == "unlocked"
    assert rig.manager.detail("plain")["document"]["look_lock"] == "unlocked"
    # and the first one brings its rule back
    assert rig.manager.start_load("home")[0]
    await rig.settle()
    assert rig.store.get_agent_state("look_policy") == "locked"
    with pytest.raises(ProfileError):
        rig.manager.update("home", {"look_lock": "sometimes"})


# --- the model a personality wears ----------------------------------------------------------------------


def _install_model(rig, name: str) -> str:
    folder = rig.settings.deploy_dir / "assets" / "custom_templates"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.glb").write_bytes(b"glTF")
    return f"custom:{name}"


def test_the_listing_offers_the_built_in_and_the_installed_models(rig):
    avocado = _install_model(rig, "avocado")
    models = rig.manager.listing()["models"]
    by_id = {m["id"]: m for m in models}
    assert (
        "primitive_blob" in by_id and not by_id["primitive_blob"]["installed"]
    )
    assert by_id[avocado]["installed"] and by_id[avocado]["title"] == "avocado"
    assert [m["installed"] for m in models] == sorted(
        m["installed"] for m in models
    )  # the built-in ones first


async def test_another_personality_gets_the_model_when_it_is_loaded(rig):
    avocado = _install_model(rig, "avocado")
    rig.manager.create_from_current("Home")
    p = _saved(rig, "Fruit")
    rig.manager.profiles.thumbnail_path(p.id).write_bytes(b"png")

    assert await rig.manager.change_model(p.id, avocado) is True

    saved = rig.manager.profiles.get(p.id)
    assert saved is not None and saved.body.look_spec is not None
    assert saved.body.look_spec["base_template"] == avocado
    assert (
        saved.body.look_spec["palette"]["primary"] == "#4A90D9"
    )  # the rest stays
    assert saved.body.imported_template == "avocado"
    assert not rig.manager.profiles.thumbnail_path(p.id).exists()
    assert rig.manager.detail(p.id)["document"]["model"] == avocado
    assert (
        rig.evolution.scheduled == []
    )  # nothing is built for a personality that is not worn
    assert (
        await rig.manager.change_model(p.id, avocado) is False
    )  # already wearing it


async def test_the_active_personality_changes_body_now(rig):
    avocado = _install_model(rig, "avocado")
    p = rig.manager.create_from_current("Home")
    assert rig.manager.active_id == p.id

    assert await rig.manager.change_model(p.id, avocado) is True

    assert [s.base_template for s in rig.evolution.scheduled] == [avocado]
    assert rig.manager.profiles.get(p.id).body.imported_template == "avocado"


async def test_a_model_change_is_refused_when_it_cannot_work(rig, monkeypatch):
    avocado = _install_model(rig, "avocado")
    p = rig.manager.create_from_current("Home")
    with pytest.raises(ProfileError, match="not an available model"):
        await rig.manager.change_model(p.id, "custom:ghost")
    assert await rig.manager.change_model(p.id, "  ") is False  # none named

    monkeypatch.setattr(manager_module, "is_build_running", lambda: True)
    with pytest.raises(ProfileError, match="still changing"):
        await rig.manager.change_model(p.id, avocado)
    monkeypatch.setattr(manager_module, "is_build_running", lambda: False)

    def refuse(spec, deploy_dir):
        raise manager_module.CatalogError("no such outfit")

    monkeypatch.setattr(manager_module, "validate_against_catalogs", refuse)
    with pytest.raises(ProfileError, match="cannot wear avocado"):
        await rig.manager.change_model(p.id, avocado)
    assert rig.evolution.scheduled == []


# --- export and import ----------------------------------------------------------------------------------


def _zip(entries: dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return out.getvalue()


def _package_json(**over) -> bytes:
    body = {
        "format": "deskmate-personality",
        "version": 1,
        "display_name": "Butler",
        "identity_name": "Jeeves",
        "persona": "You are a butler.",
        "traits": {"formality": 95},
        "voice": None,
    }
    body.update(over)
    return json.dumps(body).encode()


def test_an_export_carries_the_identity_temperament_and_voice_only(rig):
    p = _saved(
        rig,
        "Butler",
        identity_name="Jeeves",
        persona="You are a butler.",
        traits={"formality": 95},
        memory={"notes": [{"ts": 1, "note": "private joke"}]},
    )
    rig.manager.set_voice_sample(p.id, _wav(), "C:\\clips\\butler.wav")
    rig.manager.update(
        p.id,
        {
            "voice": {
                "sample_text": "hello",
                "engines": ["r"],
                "params": {"seed": 3},
            }
        },
    )

    name, data = rig.manager.export_package(p.id)

    assert name == "butler"
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        assert sorted(zf.namelist()) == [
            "personality.json",
            "voice/reference.wav",
        ]
        text = zf.read("personality.json").decode()
    doc = json.loads(text)
    assert (
        doc["persona"] == "You are a butler."
        and doc["identity_name"] == "Jeeves"
    )
    assert doc["traits"]["formality"] == 95
    assert doc["voice"] == {
        "sample": "voice/reference.wav",
        "sample_name": "butler.wav",
        "sample_text": "hello",
    }
    # not shared: the notes, the engines and their settings
    for left_out in ("private joke", '"engines"', '"seed"'):
        assert left_out not in text


def test_the_reference_transcript_is_kept_and_bounded(rig):
    p = _saved(rig, "Butler")
    rig.manager.update(p.id, {"voice": {"sample_text": "  hello there  "}})
    assert rig.manager.profiles.get(p.id).voice.sample_text == "  hello there  "
    with pytest.raises(ProfileError):
        rig.manager.update(p.id, {"voice": {"sample_text": "x" * 4001}})


def test_the_page_is_told_which_file_the_sample_came_from(rig):
    p = _saved(rig, "Butler")
    assert rig.manager.detail(p.id)["sample_info"] is None
    rig.manager.set_voice_sample(p.id, _wav(), "/home/x/butler.wav")
    detail = rig.manager.detail(p.id)
    assert detail["document"]["voice"]["sample_name"] == "butler.wav"
    assert detail["sample_info"]["seconds"] > 0
    clone = rig.manager.import_package(rig.manager.export_package(p.id)[1])
    assert clone.voice.sample_name == "butler.wav"
    rig.manager.set_voice_sample(p.id, None)
    assert rig.manager.detail(p.id)["sample_info"] is None


def _model(rig, name="robo", **credits):
    """An installed custom model with a face file (and an animation and an accessory beside it);
    returns the model's own files."""
    deploy = rig.settings.deploy_dir
    files = {
        f"assets/custom_templates/{name}.glb": b"glb-bytes",
        f"assets/custom_templates/{name}.face.json": b"{}",
    }
    if credits:
        files[f"assets/custom_templates/{name}.credits.json"] = json.dumps(
            credits
        ).encode()
    others = {
        f"assets/animation_library_body/{name}/UAL.glb": b"anim",
        "assets/animation_library/UAL.glb": b"shared",
        "assets/wardrobe/socket_neck/scarf.glb": b"scarf",
    }
    for rel, data in {**files, **others}.items():
        (deploy / rel).parent.mkdir(parents=True, exist_ok=True)
        (deploy / rel).write_bytes(data)
    (deploy / "assets/custom_templates" / f"{name}.hold").write_text("x")
    (deploy / "assets/custom_templates/other.glb").write_bytes(b"other")
    return files


def _wearing(rig, name="robo"):
    look = _look(
        base_template=f"custom:{name}", accessories={"socket_neck": "scarf"}
    )
    p = _saved(rig, "Butler")
    p.body = BodyDoc(look_spec=look.model_dump(mode="json"))
    rig.manager.profiles.save(p)
    rig.manager.profiles.thumbnail_path(p.id).write_bytes(b"png")
    return p


def test_an_export_brings_the_model_and_an_import_installs_it(rig):
    files = _model(rig, license="CC0")
    p = _wearing(rig)
    _, data = rig.manager.export_package(p.id)
    deploy = rig.settings.deploy_dir
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        carried = {n for n in zf.namelist() if n.startswith("model/")}
    # the base model only: no .hold, other model, animations or accessories
    assert carried == {f"model/{rel}" for rel in files}
    for rel in files:
        (deploy / rel).unlink()
    (deploy / "assets/custom_templates/robo.hold").unlink()

    clone = rig.manager.import_package(data)

    assert all((deploy / rel).read_bytes() == d for rel, d in files.items())
    assert clone.body.imported_template == "robo"
    assert clone.body.look_spec is not None
    assert clone.body.look_spec["accessories"]["socket_neck"] is None
    assert rig.manager.profiles.thumbnail_path(clone.id).read_bytes() == b"png"


def test_an_installed_model_is_never_replaced_by_an_import(rig):
    _model(rig, license="CC0")
    p = _wearing(rig)
    _, data = rig.manager.export_package(p.id)
    mine = rig.settings.deploy_dir / "assets/custom_templates/robo.glb"
    mine.write_bytes(b"my own robo")
    face = mine.with_name("robo.face.json")
    face.unlink()

    notes: list[str] = []
    rig.manager.import_package(data, notes=notes)

    assert mine.read_bytes() == b"my own robo" and not face.exists()
    assert any("yours is used" in n for n in notes)


def test_a_model_that_may_not_be_shared_stays_out_of_the_export(rig):
    _model(rig, license="Personal use only", notes=["do not share"])
    p = _wearing(rig)

    assert any(
        "not included" in n for n in rig.manager.detail(p.id)["export_notes"]
    )
    _, data = rig.manager.export_package(p.id)
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        assert not [n for n in zf.namelist() if "custom_templates" in n]
        assert json.loads(zf.read("personality.json"))["model"]["look"]


def test_an_import_keeps_the_current_look_when_the_model_is_not_to_be_had(
    rig, monkeypatch
):
    _model(rig, license="Personal use only")
    p = _wearing(rig)
    _, data = rig.manager.export_package(p.id)

    def refuse(spec, deploy):
        raise CatalogError("not installed")

    monkeypatch.setattr(manager_module, "validate_against_catalogs", refuse)
    assert rig.manager.inspect_package(data)["model"]["status"] == "missing"
    notes: list[str] = []
    clone = rig.manager.import_package(data, notes=notes)
    assert clone.body.look_spec is None
    assert any("cannot be worn here" in n for n in notes)


@pytest.mark.parametrize(
    "rel",
    [
        "../outside.json",
        "assets/custom_templates/../../state.db",
        "assets/custom_templates/other.glb",
        "assets/custom_templates/robo.blend",
        "assets/custom_templates/robo.hold",
        "assets/wardrobe/socket_neck/scarf.glb",
        "assets/animation_library/UAL.glb",
        "assets/animation_library_body/other/UAL.glb",
        "assets/animation_library_body/robo/UAL.json",
    ],
)
def test_an_import_takes_no_file_that_is_not_the_models(rig, rel):
    look = _look(base_template="custom:robo").model_dump(mode="json")
    data = _zip(
        {
            "personality.json": _package_json(
                model={"look": look, "files": [rel]}
            ),
            f"model/{rel}": b"evil",
        }
    )
    with pytest.raises(ProfileError, match="not a file of the model"):
        rig.manager.import_package(data)
    assert rig.manager.profiles.list() == []


def _converted(rig, name="robo"):
    """The model of `_model`, converted from another rig: it plays refitted copies."""
    files = _model(rig, name, license="CC0")
    deploy = rig.settings.deploy_dir
    sidecar = f"assets/custom_templates/{name}.rig.json"
    (deploy / sidecar).write_bytes(b'{"retargeted": true}')
    copy = f"assets/animation_library_body/{name}/UAL.glb"
    return {**files, sidecar: b'{"retargeted": true}', copy: b"anim"}


def test_a_converted_model_brings_its_refitted_animations(rig):
    files = _converted(rig)
    deploy = rig.settings.deploy_dir
    p = _wearing(rig)
    _, data = rig.manager.export_package(p.id)
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        carried = {n for n in zf.namelist() if n.startswith("model/")}
    assert carried == {f"model/{rel}" for rel in files}  # not the shared pack
    for rel in files:
        (deploy / rel).unlink()

    rig.manager.import_package(data)

    assert all((deploy / rel).read_bytes() == d for rel, d in files.items())


def test_the_same_model_gets_the_animations_it_lacks_and_a_different_one_nothing(
    rig,
):
    _converted(rig)
    deploy = rig.settings.deploy_dir
    p = _wearing(rig)
    _, data = rig.manager.export_package(p.id)
    copy = deploy / "assets/animation_library_body/robo/UAL.glb"
    copy.unlink()
    rig.manager.import_package(data)
    assert copy.read_bytes() == b"anim"

    copy.unlink()
    (deploy / "assets/custom_templates/robo.glb").write_bytes(b"my own")
    rig.manager.import_package(data)
    assert not copy.exists()


def test_animations_whose_licence_forbids_it_stay_out_of_the_export(rig):
    _converted(rig)
    shared = rig.settings.deploy_dir / "assets/animation_library"
    (shared / "UAL.credits.json").write_text('{"license": "Personal use"}')
    p = _wearing(rig)

    _, data = rig.manager.export_package(p.id)

    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        assert not [n for n in zf.namelist() if "animation_library" in n]
    assert any("UAL" in n for n in rig.manager.detail(p.id)["export_notes"])


@pytest.fixture
def refitting(rig, monkeypatch):
    """A converted model without animations, two shared packs and a pretend Blender."""
    _converted(rig)
    deploy = rig.settings.deploy_dir
    (deploy / "assets/animation_library_body/robo/UAL.glb").unlink()
    (deploy / "assets/animation_library/Mixamo.glb").write_bytes(b"shared")
    monkeypatch.setattr(
        animations,
        "library_contents",
        lambda path: (set(animations.REQUIRED_BONES), {"Idle_Loop"}),
    )
    monkeypatch.setattr(animations, "wanted_clips", lambda clips: ["Idle_Loop"])
    monkeypatch.setattr(animations, "find_blender", lambda name: "/blender")
    broken: set[str] = set()

    def retarget(deploy_dir, name, pack):
        copy = deploy_dir / "assets/animation_library_body" / name / pack.name
        copy.write_bytes(b"made")
        if pack.stem in broken:
            raise SystemExit(f"retargeting {pack.stem} failed")
        return ["Idle_Loop"]

    monkeypatch.setattr(animations.models, "retarget_library_onto", retarget)
    return broken


async def test_missing_animations_are_made_in_the_background(rig, refitting):
    p = _wearing(rig)
    assert rig.manager.detail(p.id)["animations"]["missing"] == [
        "Mixamo",
        "UAL",
    ]

    started, _ = rig.manager.start_animations(p.id)

    assert started
    assert rig.manager.detail(p.id)["animations"]["working"]
    assert not rig.manager.start_animations(p.id)[0]  # once at a time
    loading, why = rig.manager.start_load(p.display_name)
    assert not loading and "animations" in why
    await rig.settle()
    status = rig.manager.detail(p.id)["animations"]
    assert status["ready"] == ["Mixamo", "UAL"] and status["missing"] == []
    assert not status["working"] and status["error"] == ""
    assert rig.evolution.scheduled == []  # the companion wears another body


async def test_a_pack_that_fails_leaves_no_half_file_and_says_why(
    rig, refitting
):
    refitting.add("Mixamo")
    p = _wearing(rig)
    rig.evolution.spec = _look(base_template="custom:robo")  # being worn

    rig.manager.start_animations(p.id)
    await rig.settle()

    status = rig.manager.detail(p.id)["animations"]
    assert status["ready"] == ["UAL"] and status["missing"] == ["Mixamo"]
    assert "Mixamo" in status["error"]
    assert len(rig.evolution.scheduled) == 1  # rebuilt, to play what was made


async def test_animations_need_blender(rig, refitting, monkeypatch):
    monkeypatch.setattr(animations, "find_blender", lambda name: None)
    p = _wearing(rig)
    started, why = rig.manager.start_animations(p.id)
    assert not started and "Blender" in why


def test_an_import_is_a_clone_with_the_engines_the_importer_chose(rig):
    p = _saved(
        rig,
        "Butler",
        identity_name="Jeeves",
        persona="You are a butler.",
        traits={"formality": 95},
        memory={"notes": [{"ts": 1, "note": "private joke"}]},
    )
    rig.manager.set_voice_sample(p.id, _wav())
    rig.manager.update(p.id, {"voice": {"sample_text": "hello"}})
    _, data = rig.manager.export_package(p.id)

    clone = rig.manager.import_package(data, engines=["r"])

    assert (
        clone.id != p.id and clone.display_name == "Butler 2"
    )  # the name was taken
    assert (
        clone.identity_name == "Jeeves" and clone.persona == "You are a butler."
    )
    assert clone.traits["formality"] == 95
    assert clone.memory.notes == [] and clone.body.look_spec is None
    assert clone.voice is not None
    assert clone.voice.engines == ["r"] and clone.voice.sample_text == "hello"
    assert clone.voice.engine_params == {} and clone.voice.params == {}
    path = rig.manager.profiles.voice_sample_path(clone)
    assert path is not None and path.read_bytes() == _wav()
    assert rig.manager.profiles.get(p.id).memory.notes[0].note == "private joke"


def test_an_import_warns_when_its_sample_reaches_no_cloning_engine(rig):
    p = _saved(rig, "Butler")
    rig.manager.set_voice_sample(p.id, _wav())
    _, data = rig.manager.export_package(p.id)
    rig.pool = TTSPool([("r", rig.spy)], None)  # "r" no longer clones
    rig.manager._tts = rig.pool

    notes: list[str] = []
    clone = rig.manager.import_package(data, engines=["r"], notes=notes)

    path = rig.manager.profiles.voice_sample_path(clone)
    assert (
        path is not None and path.read_bytes() == _wav()
    )  # still carried over
    assert any("cloning enabled" in n for n in notes)


def test_an_import_does_not_warn_when_no_sample_is_brought(rig):
    data = _zip({"personality.json": _package_json()})
    rig.pool = TTSPool(
        [("r", rig.spy)], None
    )  # no cloning, but no sample either
    rig.manager._tts = rig.pool

    notes: list[str] = []
    rig.manager.import_package(data, engines=["r"], notes=notes)

    assert not any("cloning enabled" in n for n in notes)


def test_an_import_can_be_named_and_has_no_voice_when_the_file_has_none(rig):
    data = _zip({"personality.json": _package_json()})

    clone = rig.manager.import_package(data, display_name="  Mr   Carson ")

    assert clone.display_name == "Mr Carson" and clone.voice is None
    assert clone.identity_name == "Jeeves" and clone.traits["formality"] == 95
    assert clone.traits["humor"] == 50  # what the file did not say is neutral


def test_an_import_with_an_unknown_engine_makes_nothing(rig):
    data = _zip({"personality.json": _package_json()})
    with pytest.raises(ProfileError, match="no speech engine called 'nope'"):
        rig.manager.import_package(data, engines=["r", "nope"])
    assert rig.manager.profiles.list() == []


def test_the_active_personality_is_exported_as_it_is_now(rig):
    rig.manager.create_from_current("Home")
    rig.store.set_persona("Live text.")
    rig.store.adjust_traits({"humor": 20})

    _, data = rig.manager.export_package("home")

    info = rig.manager.inspect_package(data)
    assert info["persona_chars"] == len("Live text.")
    assert info["traits"]["humor"] == 70 and info["has_voice"] is False


def test_inspecting_a_file_shows_what_it_would_make_and_writes_nothing(rig):
    rig.manager.create_blank({"display_name": "Butler"})
    data = _zip({"personality.json": _package_json()})

    info = rig.manager.inspect_package(data)

    assert info["display_name"] == "Butler" and info["name_taken"] is True
    assert (
        info["suggested_name"] == "Butler 2"
        and info["identity_name"] == "Jeeves"
    )
    assert len(rig.manager.profiles.list()) == 1


@pytest.mark.parametrize(
    ("entries", "message"),
    [
        (b"not a zip at all", "not a zip"),
        (_zip({"other.txt": b"x"}), "no personality.json"),
        (_zip({"personality.json": b"{nope"}), "not valid JSON"),
        (_zip({"personality.json": b"[]"}), "not a Deskmate personality"),
        (
            _zip({"personality.json": _package_json(format="something-else")}),
            "not a Deskmate personality",
        ),
        (
            _zip({"personality.json": _package_json(version=99)}),
            "newer version",
        ),
        (
            _zip(
                {
                    "personality.json": _package_json(
                        voice={"sample": "voice/reference.wav"}
                    )
                }
            ),
            "no voice/reference.wav",
        ),
        (
            _zip(
                {
                    "personality.json": _package_json(
                        voice={"sample": "voice/reference.wav"}
                    ),
                    "voice/reference.wav": b"RIFF-but-not-a-wav",
                }
            ),
            "must be a WAV",
        ),
        (
            _zip({"personality.json": _package_json() + b" " * 70_000}),
            "too large",
        ),
    ],
)
def test_a_file_that_is_not_a_personality_is_refused_in_plain_words(
    rig, entries, message
):
    with pytest.raises(ProfileError, match=message):
        rig.manager.import_package(entries)
    assert rig.manager.profiles.list() == []


def test_only_the_two_known_entries_are_ever_read(rig):
    data = _zip(
        {
            "personality.json": _package_json(),
            "../../escape.txt": b"x",
            "voice/other.wav": b"y",
        }
    )
    clone = rig.manager.import_package(data)
    assert clone.voice is None
    assert not (rig.settings.deploy_dir.parent / "escape.txt").exists()


def test_the_endpoints_export_inspect_and_import(api):
    client, _state = api
    client.post(
        "/personalities",
        json={"display_name": "Butler", "persona": "You are a butler."},
    )
    sample = base64.b64encode(_wav()).decode()
    client.put("/personalities/butler/voice", json={"audio_base64": sample})

    exported = client.get("/personalities/butler/export")
    assert exported.status_code == 200
    assert exported.headers["content-type"] == "application/zip"
    assert (
        "butler.deskmate-persona.zip" in exported.headers["content-disposition"]
    )
    assert client.get("/personalities/nobody/export").status_code == 404

    body = {"package_base64": base64.b64encode(exported.content).decode()}
    seen = client.post("/personalities/import/inspect", json=body)
    assert seen.status_code == 200 and seen.json()["has_voice"] is True
    assert seen.json()["suggested_name"] == "Butler 2"
    assert len(client.get("/personalities").json()["personalities"]) == 1

    made = client.post("/personalities/import", json=body)
    assert made.status_code == 201
    assert made.json()["display_name"] == "Butler 2"
    assert made.json()["document"]["persona"] == "You are a butler."
    assert made.json()["voice"]["sample"] is True

    bad = client.post("/personalities/import", json={"package_base64": "!!"})
    assert bad.status_code == 422
    junk = base64.b64encode(b"junk").decode()
    assert (
        client.post(
            "/personalities/import", json={"package_base64": junk}
        ).status_code
        == 422
    )


# --- a personality's own language levels ---------------------------------------------------------------


def test_language_levels_are_checked_and_empty_ones_follow_the_page():
    lang = _profile(
        id="a",
        display_name="A",
        language={
            "home": "ES_mx",
            "fluency": 40,
            "fluency_by_language": {"FR": 90},
            "code_switching": 60,
        },
    ).language
    assert lang.home == "es-mx" and lang.fluency == 40
    assert lang.fluency_by_language == {"fr": 90} and lang.code_switching == 60
    assert not lang.is_empty
    assert _profile(id="a", display_name="A").language.is_empty
    for bad in (
        {"fluency": 101},
        {"code_switching": -1},
        {"home": "not a tag!"},
        {"fluency_by_language": {"fr": 200}},
        {"fluency_by_language": {"???": 5}},
    ):
        with pytest.raises(ValueError):
            _profile(id="a", display_name="A", language=bad)


async def test_the_active_personalitys_language_levels_replace_the_pages(rig):
    rig.manager.create_from_current("Home")
    base = rig.language.profile
    assert base.fluency("es") == 100 and base.code_switching == 0

    butler = _saved(
        rig,
        "Butler",
        language={
            "fluency": 30,
            "fluency_by_language": {"fr": 90},
            "code_switching": 70,
        },
    )
    assert rig.manager.start_load(butler.id)[0]
    await rig.settle()

    now = rig.language.profile
    assert now.fluency("es") == 30  # its own general level
    assert now.fluency("fr") == 90  # and its own for French
    assert now.code_switching == 70
    assert now.is_home("en")  # home was left empty: the page's


async def test_what_a_personality_leaves_empty_follows_the_page(rig):
    rig.language.apply(
        rig.settings.language.model_copy(
            update={
                "code_switching": 40,
                "profile": rig.settings.language.profile.model_copy(
                    update={
                        "fluency": 55,
                        "fluency_by_language": {"de": 10},
                    }
                ),
            }
        )
    )
    rig.manager.create_from_current("Home")
    p = _saved(rig, "Plain", language={"fluency_by_language": {"fr": 95}})
    assert rig.manager.start_load(p.id)[0]
    await rig.settle()

    now = rig.language.profile
    assert now.fluency("es") == 55 and now.code_switching == 40  # the page's
    assert (
        now.fluency("fr") == 95 and now.fluency("de") == 10
    )  # added to, not replaced


async def test_editing_or_deleting_the_active_one_changes_the_levels_at_once(
    rig,
):
    p = rig.manager.create_from_current("Home")
    rig.manager.update(p.id, {"language": {"code_switching": 80}})
    assert rig.language.profile.code_switching == 80
    assert rig.manager.profiles.get(p.id).language.code_switching == 80

    rig.manager.update(p.id, {"language": {}})  # back to the page's
    assert rig.language.profile.code_switching == 0

    rig.manager.update(p.id, {"language": {"fluency": 10}})
    assert rig.language.profile.fluency("es") == 10
    rig.manager.delete(p.id)
    assert rig.language.profile.fluency("es") == 100


def test_a_bad_language_edit_is_refused_and_changes_nothing(rig):
    p = rig.manager.create_from_current("Home")
    with pytest.raises(ProfileError):
        rig.manager.update(p.id, {"language": {"fluency": 500}})
    assert rig.manager.profiles.get(p.id).language.is_empty
    assert rig.language.profile.fluency("es") == 100


def test_the_language_levels_travel_with_an_exported_personality(rig):
    p = _saved(
        rig,
        "Butler",
        language={"home": "en", "fluency": 35, "code_switching": 65},
    )
    _, data = rig.manager.export_package(p.id)
    assert rig.manager.inspect_package(data)["language"]["fluency"] == 35

    clone = rig.manager.import_package(data)

    assert clone.language.fluency == 35 and clone.language.code_switching == 65
    assert clone.language.home == "en"
    bad = _zip({"personality.json": _package_json(language={"fluency": 900})})
    with pytest.raises(ProfileError):
        rig.manager.import_package(bad)
