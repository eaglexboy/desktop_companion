"""Integration tests for brain.main -- the daemon-side golden-path smoke
test: GET /health, POST /chat's full router->personality->voice pipeline,
and a synthetic hello/user_text_input WebSocket flow standing in for a
real overlay client.

Dependencies are faked with hermetic-CI patterns (httpx.MockTransport for
the LLM, a fake TTS backend) -- except lipsync, which runs the real
`rhubarb` binary against a real (silent) WAV: it's fast and deterministic,
so faking it here would just be a weaker copy of that coverage.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import threading
import time
import wave
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from brain import auth
from brain.appearance.manifest import append_version, save_manifest
from brain.config import Settings
from brain.ipc.server import PROTOCOL_VERSION
from brain.main import app, build_app_state
from brain.pipeline import _handle_chat_text
from brain.skills.approval import Question
from brain.skills.sandbox import sandbox_available
from brain.voice.rhubarb_locate import find_rhubarb
from brain.voice.stt import Transcript
from brain.voice.tts import TTSBackend, TTSCapabilities

HAS_RHUBARB = find_rhubarb("rhubarb") is not None


def _settings(tmp_path: Path, **overrides) -> Settings:
    fields = {
        "storage": {
            "workspace_dir": str(tmp_path / "ws"),
            "deploy_dir": str(tmp_path / "deploy"),
        },
        "llm": {
            "local": {
                "base_url": "http://127.0.0.1:11434/v1",
                "model": "test-model",
            }
        },
        "presence": {
            "dbus_service_name": ""
        },  # skip constructing a presence source -- no D-Bus/Win32 dependency in these tests
        "voice": {"rhubarb_bin": find_rhubarb("rhubarb") or "rhubarb"},
    }
    fields.update(overrides)
    return Settings.model_validate(fields)


def _mock_chat_transport(reply_text: str) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"choices": [{"message": {"content": reply_text}}]}
        )

    return httpx.MockTransport(handler)


class _SilentWavTTSBackend(TTSBackend):
    def __init__(self) -> None:
        self.languages: list[str | None] = []

    """Writes a real, valid silent WAV -- so lipsync (real rhubarb, not
    faked) has genuine audio to run against, deterministically."""

    async def synthesize(
        self, text, out_wav_path, *, voice_id=None, params=None, language=None
    ) -> None:
        self.languages.append(language)
        out_wav_path.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(out_wav_path), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(b"\x00\x00" * 8000)  # 0.5s of silence


def _wire_fakes(state, *, chat_reply: str = "Hello there!") -> None:
    """Reaches into semi-private internals to swap in fakes post-construction
    -- same precedent as other test files in this suite (e.g. pool._remote,
    bridge._locked_hint) -- rather than duplicating build_app_state()'s
    wiring logic with a second, parallel construction path."""
    transport = _mock_chat_transport(chat_reply)
    state.router._local_pool._entries[0].client._http = httpx.AsyncClient(
        base_url="http://127.0.0.1:11434/v1", transport=transport
    )
    state.local_pool._entries[0].client._http = httpx.AsyncClient(
        base_url="http://127.0.0.1:11434/v1", transport=transport
    )
    state.tts_pool._local = _SilentWavTTSBackend()


@pytest.fixture
def client(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    built_state = build_app_state(settings)
    _wire_fakes(built_state)

    monkeypatch.setattr(
        "brain.main.build_app_state", lambda *a, **kw: built_state
    )
    with TestClient(app, headers=_signed(built_state)) as c:
        yield c, built_state


def _signed(state) -> dict:
    return auth.bearer_headers(state.auth_token)


def _hello(client_id: str = "desktop_primary") -> dict:
    return {
        "type": "hello",
        "timestamp": time.time(),
        "payload": {
            "protocol_version": PROTOCOL_VERSION,
            "client_type": "overlay",
            "client_id": client_id,
            "capabilities": ["audio_in", "audio_out", "3d_glb"],
        },
    }


# --- GET /health -----------------------------------------------------------------


def test_health_returns_200_with_documented_fields(client):
    c, _state = client
    response = c.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["name"] == "Deskmate"
    assert body["active_voice"] == "piper:default"
    assert body["voice_degraded"] is False
    assert body["language"] == "auto"
    assert body["language_profile"]["home"] == "en"
    assert body["language_profile"]["fluency"] == 100
    assert body["presence"] == "User_Active"
    assert "openness" in body["traits"]
    assert "energy" in body["mood"]


# --- POST /chat: the Golden Path's chat_response + speech steps ---------------


@pytest.mark.skipif(not HAS_RHUBARB, reason="rhubarb binary not found on PATH")
def test_chat_broadcasts_chat_response_and_speech_with_visemes(client):
    c, _state = client
    with c.websocket_connect(
        "/ws/overlay", headers={"host": "127.0.0.1:8765"}
    ) as ws:
        ws.send_json(_hello())
        ws.receive_json()  # welcome

        response = c.post("/chat", json={"text": "hi there", "speak": True})
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "ok"
        utterance_id = body["utterance_id"]

        chat_response = ws.receive_json()
        assert chat_response["type"] == "chat_response"
        assert chat_response["payload"]["utterance_id"] == utterance_id
        assert chat_response["payload"]["text"] == "Hello there!"
        assert chat_response["payload"]["provider"] == "local"

        speech = ws.receive_json()
        assert speech["type"] == "speech"
        assert speech["payload"]["utterance_id"] == utterance_id
        assert speech["payload"]["chunk_seq"] == 0
        assert speech["payload"]["final"] is True
        assert speech["payload"]["audio_url"] == f"/audio/{utterance_id}_0.wav"
        assert speech["payload"]["delivery"] in (
            "deadpan",
            "animated",
            "subdued",
            "explanatory",
        )
        # real rhubarb ran against a real silent WAV -- at least the rest viseme
        assert len(speech["payload"]["visemes"]) >= 1
        assert all(
            v["shape_key"].startswith("viseme_")
            for v in speech["payload"]["visemes"]
        )
        # The fake TTS wrote mono; by the time the chunk is announced the file
        # the overlay will fetch is stereo (same track on both channels).
        with wave.open(speech["payload"]["wav_path"], "rb") as announced:
            assert announced.getnchannels() == 2
            assert announced.getnframes() == 8000


def test_chat_speak_false_skips_speech_broadcast(client):
    c, _state = client
    with c.websocket_connect(
        "/ws/overlay", headers={"host": "127.0.0.1:8765"}
    ) as ws:
        ws.send_json(_hello())
        ws.receive_json()  # welcome

        response = c.post("/chat", json={"text": "hi there", "speak": False})
        assert response.status_code == 200

        chat_response = ws.receive_json()
        assert chat_response["type"] == "chat_response"

        # no speech event should follow -- send a second, distinguishable
        # chat to confirm the next message really is its chat_response, not
        # a delayed speech broadcast from the first.
        c.post("/chat", json={"text": "second message", "speak": False})
        second = ws.receive_json()
        assert second["type"] == "chat_response"
        assert (
            second["payload"]["utterance_id"]
            != chat_response["payload"]["utterance_id"]
        )


def test_chat_logs_interactions_to_personality_store(client):
    c, state = client
    c.post("/chat", json={"text": "remember this", "speak": False})
    pending = state.store.pending_interactions()
    texts = [row["text"] for row in pending]
    assert "remember this" in texts
    assert "Hello there!" in texts


def test_the_model_is_shown_what_earlier_replies_did_not_only_what_they_said(
    client,
):
    c, state = client
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content)["messages"])
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": '{"say": "ok", "do": []}'}}]
            },
        )

    for entry in (
        state.router._local_pool._entries[0],
        state.local_pool._entries[0],
    ):
        entry.client._http = httpx.AsyncClient(
            base_url="http://127.0.0.1:11434/v1",
            transport=httpx.MockTransport(handler),
        )
    state.store.log_interaction("user", "count the words in a.txt")
    state.store.log_interaction(
        "assistant",
        "On it!",
        actions=[{"skill": "start_task", "args": {"goal": "count"}}],
    )
    c.post("/chat", json={"text": "and in b.txt?", "speak": False})
    past = [m for m in seen[0] if m["role"] == "assistant"]
    assert json.loads(past[0]["content"]) == {
        "say": "On it!",
        "do": [{"skill": "start_task", "args": {"goal": "count"}}],
    }
    assert all(set(m) == {"role", "content"} for m in seen[0])


def test_skills_can_be_looked_at_and_imported_through_the_api(client, tmp_path):
    import shutil

    from brain.skills.import_session import SkillImporter
    from brain.tests.test_agentskills import make_skill

    c, state = client
    repo = tmp_path / "upstream"
    make_skill(repo, "pdf-tools")

    def fetch(url, into):
        shutil.copytree(repo, into)
        return "abc123"

    from brain.main import app

    app.state.skill_importer = SkillImporter(
        lambda: state.settings.skills_dir,
        fetch=fetch,
        available=lambda: True,
        wsl2_allowed=lambda: False,
    )
    try:
        bad = c.post("/api/skills/import/preview", json={"url": "http://x/y"})
        assert bad.status_code == 400 and "https" in bad.json()["detail"]
        found = c.post(
            "/api/skills/import/preview",
            json={"url": "https://example.com/o/skills.git"},
        ).json()
        assert [s["name"] for s in found["skills"]] == ["pdf-tools"]
        assert not any(state.settings.skills_dir.glob("*/*"))
        done = c.post(
            "/api/skills/import",
            json={
                "preview_id": found["preview_id"],
                "skills": [{"id": "pdf-tools"}],
            },
        ).json()
        assert done["results"][0]["status"] == "installed"
        installed = c.get("/api/skills").json()["installed"]
        assert [s["id"] for s in installed] == ["skills/pdf-tools"]
        assert (
            installed[0]["enabled"] is False
        )  # imported skills start disabled
        gone = c.post(
            "/api/skills/import",
            json={"preview_id": "nope", "skills": [{"id": "x"}]},
        )
        assert gone.status_code == 400 and "expired" in gone.json()["detail"]
    finally:
        app.state.skill_importer.close()
        del app.state.skill_importer


def test_an_update_through_the_api_keeps_a_skill_on_unless_it_now_asks_for_more(
    client, tmp_path
):
    import shutil

    from brain.main import app
    from brain.skills.import_session import SkillImporter
    from brain.tests.test_agentskills import make_skill

    c, state = client
    repo = tmp_path / "upstream"
    make_skill(repo, "pdf-tools")
    head = {"sha": "a" * 40}

    def fetch(url, into):
        shutil.copytree(repo, into)
        return head["sha"]

    app.state.skill_importer = SkillImporter(
        lambda: state.settings.skills_dir,
        fetch=fetch,
        remote=lambda url: head["sha"],
        available=lambda: True,
        wsl2_allowed=lambda: False,
    )
    try:
        found = c.post(
            "/api/skills/import/preview",
            json={"url": "https://example.com/o/skills.git"},
        ).json()
        c.post(
            "/api/skills/import",
            json={
                "preview_id": found["preview_id"],
                "skills": [{"id": "pdf-tools"}],
            },
        )
        skill = "skills/pdf-tools"
        state.skill_state.put(
            skill, enabled=True, pinned=True, alias=None, changed_by="test"
        )
        head["sha"] = "b" * 40
        (repo / "pdf-tools" / "notes.md").write_text("more")
        rows = c.post("/api/skills/updates/check").json()["skills"]
        assert [(r["id"], r["status"]) for r in rows] == [(skill, "update")]
        plan = c.post(
            "/api/skills/updates/preview", json={"skills": [skill]}
        ).json()
        done = c.post(
            "/api/skills/import",
            json={"preview_id": plan["preview_id"], "skills": [{"id": skill}]},
        ).json()["results"][0]
        assert done["status"] == "installed" and not done.get("disabled")
        kept = state.skill_state.get(skill)
        assert kept.enabled and kept.pinned  # nothing new was asked for
        # a version that asks for a tool the old one did not: switched off
        md = repo / "pdf-tools" / "SKILL.md"
        md.write_text(
            md.read_text(encoding="utf-8").replace(
                "---\n#", "allowed-tools: Bash\n---\n#"
            )
        )
        head["sha"] = "c" * 40
        plan = c.post(
            "/api/skills/updates/preview", json={"skills": [skill]}
        ).json()
        done = c.post(
            "/api/skills/import",
            json={"preview_id": plan["preview_id"], "skills": [{"id": skill}]},
        ).json()["results"][0]
        assert done["status"] == "installed" and done["disabled"] is True
        assert state.skill_state.get(skill).enabled is False
        assert state.skill_state.get(skill).pinned is True
        bad = c.post("/api/skills/updates/preview", json={"skills": ["x/../y"]})
        assert bad.status_code == 400
    finally:
        app.state.skill_importer.close()
        del app.state.skill_importer


def test_a_skills_settings_are_listed_set_and_cleared_without_showing_secrets(
    client,
):
    c, state = client
    folder = state.settings.skills_dir / "src" / "scraper"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(
        "---\nname: scraper\ndescription: Scrapes.\n---\n"
        "Set FIRECRAWL_API_KEY, or FIRECRAWL_API_URL for your own server.\n"
    )
    got = c.get("/api/skills/settings", params={"skill": "src/scraper"}).json()
    rows = {r["name"]: r for r in got["needs"]}
    assert set(rows) == {"FIRECRAWL_API_KEY", "FIRECRAWL_API_URL"}
    assert not rows["FIRECRAWL_API_KEY"]["set"]
    body = {
        "skill": "src/scraper",
        "name": "FIRECRAWL_API_URL",
        "value": "http://localhost:3002",
    }
    c.post("/api/skills/settings", json=body)
    done = c.post(
        "/api/skills/settings",
        json={**body, "name": "FIRECRAWL_API_KEY", "value": "fc-secret"},
    ).json()
    rows = {r["name"]: r for r in done["needs"]}
    assert rows["FIRECRAWL_API_URL"]["value"] == "http://localhost:3002"
    assert (
        rows["FIRECRAWL_API_KEY"]["set"]
        and rows["FIRECRAWL_API_KEY"]["value"] == ""
    )
    assert "fc-secret" not in json.dumps(done)
    audit = "".join(
        p.read_text(encoding="utf-8")
        for p in state.settings.skill_audit_dir.rglob("*")
        if p.is_file()
    )
    assert "FIRECRAWL_API_KEY" in audit and "fc-secret" not in audit
    assert (
        c.post(
            "/api/skills/settings", json={**body, "name": "PATH"}
        ).status_code
        == 400
    )
    assert (
        c.post(
            "/api/skills/settings", json={**body, "skill": "nope/none"}
        ).status_code
        == 404
    )
    cleared = c.post(
        "/api/skills/settings", json={**body, "value": None}
    ).json()
    assert not {r["name"]: r for r in cleared["needs"]}["FIRECRAWL_API_URL"][
        "set"
    ]


def test_a_plain_request_to_become_an_installed_model_gets_the_changes_own_reply(
    client, monkeypatch
):
    """The model is not told which models are installed, so it may answer that it has none: the
    change is made all the same, and the user is told so rather than that."""
    c, state = client
    _wire_fakes(state, chat_reply="I don't have a model called mech Mike.")
    asked = []

    async def switch(request: str) -> str:
        asked.append(request)
        return "Switching to mech mike. Give me a minute to change."

    monkeypatch.setattr(
        state.evolution, "is_direct_look_request", lambda _t: True
    )
    monkeypatch.setattr(state.evolution, "change_appearance", switch)
    c.post("/chat", json={"text": "Change to mech Mike model", "speak": False})
    texts = [row["text"] for row in state.store.pending_interactions()]
    assert asked == ["Change to mech Mike model"]
    assert "Switching to mech mike. Give me a minute to change." in texts
    assert "I don't have a model called mech Mike." not in texts


def test_asking_for_a_transcript_of_a_path_transcribes_that_file(
    client, monkeypatch, tmp_path
):
    """The model sent no skill call: the path is read from the user's words."""
    c, state = client
    audio = tmp_path / "My Talk.wav"
    audio.write_bytes(b"x")

    async def transcribe(path, *, language=None):
        return "local", Transcript("the quick brown fox")

    monkeypatch.setattr(
        state.streaming_stt.coordinator, "transcribe", transcribe
    )
    c.post(
        "/chat",
        json={"text": f"Transcribe audio file {audio}", "speak": False},
    )
    saved = tmp_path / "My Talk.wav.transcript.txt"
    texts: list[str] = []
    for _ in range(100):
        texts = [row["text"] for row in state.store.pending_interactions()]
        if any("the quick brown fox" in t for t in texts):
            break
        time.sleep(0.05)
    assert saved.read_text(encoding="utf-8") == "the quick brown fox\n"
    assert any("the quick brown fox" in t for t in texts)


def test_a_reply_that_says_it_is_switching_but_sends_no_action_makes_the_change(
    client, monkeypatch
):
    """ "Now let's test the robot polygonal one" has no switch word, so it is not a direct request;
    the model said it is switching and left the action out."""
    c, state = client
    _wire_fakes(
        state,
        chat_reply='{"say": "Switching to the polygonal robot.", "do": []}',
    )
    asked = []

    async def switch(request: str) -> str:
        asked.append(request)
        return "Switching."

    monkeypatch.setattr(
        state.evolution, "is_direct_look_request", lambda _t: False
    )
    monkeypatch.setattr(
        state.evolution,
        "promised_look_change",
        lambda user, reply: (
            "robot polygonal"
            if "polygonal" in user and "Switching" in reply
            else None
        ),
    )
    monkeypatch.setattr(state.evolution, "change_appearance", switch)
    c.post(
        "/chat",
        json={"text": "Now let's test the robot polygonal one", "speak": False},
    )
    texts = [row["text"] for row in state.store.pending_interactions()]
    assert asked == ["robot polygonal"]
    assert (
        "Switching to the polygonal robot." in texts
    )  # its own words are kept


def test_the_event_stream_ends_when_the_daemon_is_stopping(client):
    """The status page's stream is open for as long as the page is, and uvicorn waits for it
    before it stops: it ends the moment the daemon is told to stop."""
    from brain import main

    c, _state = client
    main._stopping.set()
    try:
        with c.stream("GET", "/api/events?since=999999999") as response:
            assert response.status_code == 200
            assert (
                list(response.iter_lines()) == []
            )  # ended, with nothing more to say
    finally:
        main._stopping.clear()


def test_a_rebuild_the_user_asked_for_is_not_replaced_by_a_request_the_model_made_up(
    client, monkeypatch
):
    """ "rebuild yourself" came back as change_look "knight, palette #4A90D9/#F5A623": the designer's
    request, declined for an imported look, so nothing was rebuilt."""
    c, state = client
    _wire_fakes(
        state,
        chat_reply='{"say": "Alright, rebuilding.", "do": [{"skill": "change_look", "args": {"request": "knight, palette #4A90D9/#F5A623"}}]}',
    )
    asked = []

    async def change(request: str) -> str:
        asked.append(request)
        return "Rebuilding."

    monkeypatch.setattr(
        state.evolution,
        "is_direct_look_request",
        lambda t: t == "rebuild yourself",
    )
    monkeypatch.setattr(state.evolution, "change_appearance", change)
    c.post("/chat", json={"text": "rebuild yourself", "speak": False})
    assert asked == ["rebuild yourself"]


# --- synthetic WS golden path: hello -> welcome -> user_text_input -> chat_response + speech ---


@pytest.mark.skipif(not HAS_RHUBARB, reason="rhubarb binary not found on PATH")
def test_golden_path_user_text_input_over_websocket(client):
    c, _state = client
    with c.websocket_connect(
        "/ws/overlay", headers={"host": "127.0.0.1:8765"}
    ) as ws:
        ws.send_json(_hello())
        welcome = ws.receive_json()
        assert welcome["type"] == "welcome"

        ws.send_json(
            {
                "type": "user_text_input",
                "timestamp": time.time(),
                "payload": {"text": "hello", "client_id": "desktop_primary"},
            }
        )

        chat_response = ws.receive_json()
        assert chat_response["type"] == "chat_response"
        assert chat_response["payload"]["text"] == "Hello there!"

        speech = ws.receive_json()
        assert speech["type"] == "speech"
        assert len(speech["payload"]["visemes"]) >= 1


# --- POST /appearance/generate ---------------------------------------------------


def _valid_look_spec_payload() -> dict:
    return {
        "base_template": "primitive_blob",
        "has_face": True,
        "palette": {
            "primary": "#4A90D9",
            "secondary": "#FFFFFF",
            "accent": "#F5A623",
            "emissive": "#7FD1FF",
        },
        "wardrobe": {"outfit": "none", "footwear": "none"},
    }


def test_appearance_generate_accepts_valid_spec(client, monkeypatch):
    c, _state = client

    async def fake_compile_and_publish(
        settings, look_spec, *, is_user_present, on_status=None
    ):
        from brain.appearance.blender_gen import CompileResult

        return CompileResult(
            outcome="published",
            version=1,
            glb_path=Path("/tmp/x.glb"),
            manifest=None,
        )

    import brain.evolution as evolution_module

    monkeypatch.setattr(
        evolution_module, "compile_and_publish", fake_compile_and_publish
    )

    response = c.post("/appearance/generate", json=_valid_look_spec_payload())
    assert response.status_code == 202
    assert response.json() == {
        "status": "building",
        "task": "appearance_generation",
    }


def test_appearance_generate_rejects_bad_catalog_value_with_422(client):
    c, _state = client
    bad_spec = _valid_look_spec_payload()
    # Not a schema-level violation (socket_eyes accepts any string) -- only
    # catalog validation (validate_against_catalogs, called synchronously
    # by the endpoint before accepting) can catch this one.
    bad_spec["accessories"] = {"socket_eyes": "not_a_real_accessory_item"}
    response = c.post("/appearance/generate", json=bad_spec)
    assert response.status_code == 422


def test_appearance_generate_rejects_malformed_spec_with_422_from_pydantic(
    client,
):
    c, _state = client
    response = c.post(
        "/appearance/generate", json={"base_template": "primitive_blob"}
    )  # missing required fields
    assert response.status_code == 422


# --- POST /appearance/revert ------------------------------------------------------


def test_appearance_revert_with_no_history_reports_error_status(client):
    c, _state = client
    response = c.post("/appearance/revert")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "error"


def test_appearance_revert_rewrites_manifest_pointer(client):
    c, state = client
    build_json = {
        "glb_filename": "look-v1.glb",
        "sha256": "a" * 64,
        "created_at": 1.0,
        "status": "ok",
        "seed": 42,
        "evaluated_triangles": 100,
        "size_bytes": 20,
        "has_face": True,
        "speech_indicator_mode": "viseme_shapekeys",
        "capabilities": {
            "has_head": True,
            "has_arms": False,
            "has_legs": False,
            "has_face": True,
        },
        "viseme_shape_keys": [],
        "animation_clips": [],
        "bounds": {"height_m": 1, "width_m": 1, "depth_m": 1},
        "warnings": [],
    }
    manifest = append_version(None, build_json, _valid_look_spec_payload())
    manifest = append_version(
        manifest,
        {**build_json, "glb_filename": "look-v2.glb"},
        _valid_look_spec_payload(),
    )
    save_manifest(state.settings.deploy_dir, manifest)
    state.settings.current_dir.mkdir(parents=True, exist_ok=True)
    (state.settings.current_dir / "look-v1.glb").write_bytes(b"glTF-fake")

    response = c.post("/appearance/revert")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "reverted_to_version": 1}


# --- POST /reflect -----------------------------------------------------------------


def test_reflect_with_nothing_pending(client):
    c, _state = client
    response = c.post("/reflect")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "notes_created": 0,
        "trait_deltas": {},
    }


def test_reflect_applies_and_reports_real_deltas(client):
    c, state = client
    state.store.log_interaction("user", "I love trying new things")

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.dumps(
            {
                "trait_deltas": {"openness": 5},
                "mood_deltas": {},
                "memory_notes": ["likes novelty"],
            }
        )
        return httpx.Response(
            200, json={"choices": [{"message": {"content": payload}}]}
        )

    state.local_pool._entries[0].client._http = httpx.AsyncClient(
        base_url="http://127.0.0.1:11434/v1",
        transport=httpx.MockTransport(handler),
    )

    response = c.post("/reflect")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["notes_created"] == 1
    assert body["trait_deltas"] == {"openness": 5.0}


# --- GET /audio/{filename}, GET /assets/{filename}: path-traversal guards -----


def test_get_audio_rejects_path_traversal(client):
    c, _state = client
    assert c.get("/audio/..%2F..%2Fetc%2Fpasswd.wav").status_code == 404
    assert c.get("/audio/notawav.txt").status_code == 404
    assert c.get("/audio/nonexistent.wav").status_code == 404


def test_get_audio_serves_a_real_file(client):
    c, state = client
    wav_path = state.settings.voice_cache_dir / "real.wav"
    wav_path.parent.mkdir(parents=True, exist_ok=True)
    wav_path.write_bytes(b"RIFF-fake-wav-bytes")
    response = c.get("/audio/real.wav")
    assert response.status_code == 200
    assert response.content == b"RIFF-fake-wav-bytes"


def test_get_asset_rejects_path_traversal(client):
    c, _state = client
    assert c.get("/assets/..%2F..%2Fetc%2Fpasswd").status_code == 404
    assert c.get("/assets/nonexistent.glb").status_code == 404


def test_get_asset_serves_a_real_file(client):
    c, state = client
    state.settings.current_dir.mkdir(parents=True, exist_ok=True)
    glb_path = state.settings.current_dir / "look-v1.glb"
    glb_path.write_bytes(b"glTF-fake-bytes")
    response = c.get("/assets/look-v1.glb")
    assert response.status_code == 200
    assert response.content == b"glTF-fake-bytes"


def test_split_sentences_splits_on_terminators_and_keeps_trailing_fragment():
    from brain.pipeline import split_sentences

    assert split_sentences("Hi there! How are you? Fine.") == [
        "Hi there!",
        "How are you?",
        "Fine.",
    ]
    assert split_sentences("One. Two without terminator") == [
        "One.",
        "Two without terminator",
    ]
    assert split_sentences("Wait... what?!") == ["Wait...", "what?!"]
    assert split_sentences("...") == []
    assert split_sentences("") == []


@pytest.mark.skipif(not HAS_RHUBARB, reason="rhubarb binary not installed")
def test_multi_sentence_reply_is_spoken_as_ordered_chunks(client):
    c, state = client
    _wire_fakes(state, chat_reply="First one. Second one! Third?")
    with c.websocket_connect(
        "/ws/overlay", headers={"host": "127.0.0.1:8765"}
    ) as ws:
        ws.send_json(_hello())
        ws.receive_json()  # welcome

        utterance_id = c.post(
            "/chat", json={"text": "hi", "speak": True}
        ).json()["utterance_id"]
        assert ws.receive_json()["type"] == "chat_response"

        chunks = [ws.receive_json()["payload"] for _ in range(3)]

    assert [ch["chunk_seq"] for ch in chunks] == [0, 1, 2]
    assert [ch["final"] for ch in chunks] == [False, False, True]
    assert [ch["text"] for ch in chunks] == [
        "First one.",
        "Second one!",
        "Third?",
    ]
    assert [ch["audio_url"] for ch in chunks] == [
        f"/audio/{utterance_id}_{n}.wav" for n in range(3)
    ]
    assert {ch["utterance_id"] for ch in chunks} == {utterance_id}


def test_overlay_gets_current_placement_right_after_handshake(client):
    from brain.presence.placement import Rect, ScreenInfo

    c, state = client
    state.last_presence = (None, [ScreenInfo("DP-1", Rect(0, 0, 1920, 1080))])
    with c.websocket_connect(
        "/ws/overlay", headers={"host": "127.0.0.1:8765"}
    ) as ws:
        ws.send_json(_hello())
        assert ws.receive_json()["type"] == "welcome"
        position = ws.receive_json()
        assert position["type"] == "set_position"
        assert position["payload"]["screen_name"] == "DP-1"
        assert position["payload"]["hidden"] is False


def test_no_set_position_after_handshake_when_no_presence_telemetry_yet(client):
    c, state = client
    assert state.last_presence is None
    with c.websocket_connect(
        "/ws/overlay", headers={"host": "127.0.0.1:8765"}
    ) as ws:
        ws.send_json(_hello())
        assert ws.receive_json()["type"] == "welcome"
        # nothing else is queued for a client that connected before any telemetry
        c.post("/chat", json={"text": "hi", "speak": False})
        assert ws.receive_json()["type"] == "chat_response"


async def test_own_overlay_window_telemetry_does_not_make_the_avatar_flap(
    client,
):
    from brain.pipeline import _handle_presence_update
    from brain.presence.placement import Rect, ScreenInfo, WindowState

    _c, state = client
    screens = [
        ScreenInfo("DP-3", Rect(2560, 0, 2560, 1440)),
        ScreenInfo("DP-2", Rect(0, 0, 2560, 1440)),
    ]
    broadcasts: list[dict] = []

    async def fake_broadcast(event_type, payload):
        if event_type == "set_position":
            broadcasts.append(payload)

    state.hub.broadcast = fake_broadcast

    # No window: avatar goes to the primary screen's bottom-right corner.
    await _handle_presence_update(state, None, screens)
    assert len(broadcasts) == 1
    placed = state.last_placement

    # The adapter now reports the overlay's own window at exactly that spot
    # (focused input bar). It must be ignored -- no new placement, no flip.
    size = (
        state.settings.presence.avatar_width_px,
        state.settings.presence.avatar_height_px,
    )
    own = WindowState(
        Rect(placed.x, placed.y, *size), placed.screen_name, False, 1
    )
    for _ in range(5):
        await _handle_presence_update(state, own, screens)
    assert len(broadcasts) == 1
    assert state.last_placement == placed
    assert state.last_presence == (
        None,
        screens,
    )  # the bogus report was not remembered either

    # A genuine user window still moves the avatar.
    user = WindowState(Rect(2560, 0, 2560, 1396), "DP-3", False, 1)
    await _handle_presence_update(state, user, screens)
    assert len(broadcasts) == 2


@pytest.mark.skipif(not HAS_RHUBARB, reason="rhubarb binary not installed")
async def test_speak_logs_backend_and_warns_when_piper_fallback_was_used(
    client, caplog
):
    from brain.pipeline import _speak

    _c, state = client

    class _Failing(TTSBackend):
        async def synthesize(
            self,
            text,
            out_wav_path,
            *,
            voice_id=None,
            params=None,
            language=None,
        ) -> None:
            raise RuntimeError("remote down")

    # one remote that always fails, with the (silent-WAV) fake as the Piper fallback
    from brain.voice.tts import TTSPool

    state.tts_pool = TTSPool([("vox", _Failing())], _SilentWavTTSBackend())
    state.hub.broadcast = _noop_broadcast
    with caplog.at_level("INFO"):
        await _speak(state, "One. Two.", utterance_id="utt_log")
    messages = [r.getMessage() for r in caplog.records]
    assert any("speech utt_log chunk 1/2: backend=local" in m for m in messages)
    assert any("voice fallback" in m and "utt_log" in m for m in messages)


async def test_speak_with_no_tts_engine_at_all_still_shows_the_reply(client):
    # No voice files/engines configured whatsoever (TTSPool.is_empty): the
    # overlay's chat bubble is driven by the "speech" event, not
    # "chat_response" (which only reaches the Admin app's activity feed --
    # see brain/pipeline.py's own comment on this), so _speak must still
    # broadcast one per sentence, with no audio, instead of returning with
    # nothing broadcast at all.
    from brain.pipeline import _speak
    from brain.voice.tts import TTSPool

    _c, state = client
    state.tts_pool = TTSPool([], None)
    assert state.tts_pool.is_empty

    broadcasts: list[dict] = []

    async def record_broadcast(event_type, payload):
        if event_type == "speech":
            broadcasts.append(payload)

    state.hub.broadcast = record_broadcast
    await _speak(state, "One. Two.", utterance_id="utt_no_tts")

    assert [b["text"] for b in broadcasts] == ["One.", "Two."]
    assert all(b["visemes"] == [] for b in broadcasts)
    assert broadcasts[-1]["final"] is True


async def _noop_broadcast(event_type, payload):
    return None


async def test_lipsync_overlaps_next_sentence_and_chunks_stay_in_order(
    client, monkeypatch
):
    import asyncio

    import brain.pipeline as main_module

    _c, state = client
    events: list[str] = []
    broadcast_order: list[int] = []

    class _RecordingTTS(TTSBackend):
        async def synthesize(
            self,
            text,
            out_wav_path,
            *,
            voice_id=None,
            params=None,
            language=None,
        ) -> None:
            events.append(f"synth:{text}")
            await asyncio.sleep(0.01)
            out_wav_path.parent.mkdir(parents=True, exist_ok=True)
            out_wav_path.write_bytes(b"RIFF")

    # sentence 0's lip-sync is slow, sentence 1's is instant: 1 finishes first
    delays = {"A.": 0.3, "B.": 0.0}

    async def slow_lipsync(
        _lipsync, wav_path, *, has_face, dialog_text: str, language=None
    ):
        events.append(f"lip-start:{dialog_text}")
        await asyncio.sleep(delays[dialog_text])
        events.append(f"lip-end:{dialog_text}")
        return []

    async def record_broadcast(event_type, payload):
        if event_type == "speech":
            broadcast_order.append(payload["chunk_seq"])

    monkeypatch.setattr(main_module, "extract_visemes_if_needed", slow_lipsync)
    from brain.voice.tts import TTSPool

    state.tts_pool = TTSPool([], _RecordingTTS())
    state.hub.broadcast = record_broadcast
    await main_module._speak(state, "A. B.", utterance_id="utt_pipe")

    # synthesis of "B." started while "A."'s lip-sync was still running ...
    assert events.index("synth:B.") < events.index("lip-end:A.")
    # ... and even though B's lip-sync finished first, chunk 0 was broadcast first.
    assert events.index("lip-end:B.") < events.index("lip-end:A.")
    assert broadcast_order == [0, 1]


# --- live config reload: voice volume pushed to connected overlays ---------------


def test_reload_with_changed_volume_pushes_config_update(client):

    from brain.main import _apply_reloaded_settings

    c, state = client
    with c.websocket_connect(
        "/ws/overlay", headers={"host": "127.0.0.1:8765"}
    ) as ws:
        ws.send_json(_hello())
        assert ws.receive_json()["payload"]["config"]["voice"] == {
            "volume": 1.0
        }

        reloaded = state.settings.model_copy(deep=True)
        reloaded.voice.tts.volume = 0.3
        c.portal.call(_apply_reloaded_settings, state, reloaded)

        update = ws.receive_json()
        assert update["type"] == "config_update"
        assert update["payload"]["voice"] == {"volume": 0.3}
        assert (
            update["payload"]["presence"]["avatar_width_px"]
            == reloaded.presence.avatar_width_px
        )
    assert state.hub.settings.voice.tts.volume == 0.3


def test_reload_without_overlay_relevant_change_sends_nothing(client):
    from brain.main import _apply_reloaded_settings

    c, state = client
    with c.websocket_connect(
        "/ws/overlay", headers={"host": "127.0.0.1:8765"}
    ) as ws:
        ws.send_json(_hello())
        ws.receive_json()  # welcome

        reloaded = state.settings.model_copy(deep=True)
        reloaded.voice.tts.rate = 0.8  # not part of the overlay's config subset
        c.portal.call(_apply_reloaded_settings, state, reloaded)
        # _apply_reloaded_settings rebuilds state.router/local_pool for real (so an
        # edited [llm.local] actually takes effect) -- re-wire the fakes onto the
        # new ones, same as a real reload would need a real server still there.
        _wire_fakes(state)
        # Prove nothing was queued: the next thing the socket delivers is the
        # reply to a /chat we make afterwards, not a config_update.
        c.post("/chat", json={"text": "hi", "speak": False})
        assert ws.receive_json()["type"] != "config_update"


# --- the raw model reply is kept for the status page ------------------------------


def _chat_with_reply(tmp_path, monkeypatch, reply: str):
    from brain.events import bus

    settings = _settings(tmp_path)
    built_state = build_app_state(settings)
    _wire_fakes(built_state, chat_reply=reply)
    monkeypatch.setattr(
        "brain.main.build_app_state", lambda *a, **kw: built_state
    )
    before = max((e["seq"] for e in bus.since(0)), default=0)
    with TestClient(app, headers=_signed(built_state)) as c:
        assert (
            c.post(
                "/chat", json={"text": "hi there", "speak": False}
            ).status_code
            == 200
        )
        # Read before the app shuts down (it closes the database on exit).
        saved = [
            dict(r)
            for r in built_state.store._conn.execute(
                "SELECT i.role, i.text, r.raw FROM interactions i "
                "LEFT JOIN reply_raw r ON r.interaction_id = i.id ORDER BY i.id"
            )
        ]
    return saved, [e for e in bus.since(before)]


def test_raw_reply_is_emitted_and_saved_next_to_the_cleaned_text(
    tmp_path, monkeypatch
):
    saved, events = _chat_with_reply(
        tmp_path, monkeypatch, "*smiles* Hello there."
    )

    raw_events = [e for e in events if e["type"] == "reply.raw"]
    assert [e["data"]["text"] for e in raw_events] == ["*smiles* Hello there."]
    said = [e for e in events if e["type"] == "turn.reply"]
    assert (
        said and said[-1]["data"]["text"] == "Hello there."
    )  # cleaned: the stage direction is not spoken

    assistant = [r for r in saved if r["role"] == "assistant"]
    assert [(r["text"], r["raw"]) for r in assistant] == [
        ("Hello there.", "*smiles* Hello there.")
    ]
    assert [r["raw"] for r in saved if r["role"] == "user"] == [None]


def test_raw_reply_event_comes_before_the_turns_final_reply(
    tmp_path, monkeypatch
):
    _saved, events = _chat_with_reply(tmp_path, monkeypatch, "Hello there.")
    order = [
        e["type"] for e in events if e["type"] in ("reply.raw", "turn.reply")
    ]
    assert order == ["reply.raw", "turn.reply"]


def _install_pdf_skill(state, *, scripts: bool = False):
    from brain.skills.importer import install

    skills_dir = state.settings.skills_dir
    src = skills_dir.parent / "src" / "pdf-tools"
    src.mkdir(parents=True, exist_ok=True)
    (src / "SKILL.md").write_text(
        "---\nname: pdf-tools\ndescription: Extract text from PDFs. Use for PDFs.\n---\nbody\n"
    )
    if scripts:
        (src / "scripts").mkdir(exist_ok=True)
        (src / "scripts" / "run.sh").write_text("echo hi\n")
    assert install(
        src,
        skills_dir,
        source="example",
        commit="abc12345",
        category="docs/pdf",
        wsl2_allowed=lambda: False,
    ).ok
    return skills_dir


def test_api_skills_lists_installed_agent_skills_with_provenance_and_rejections(
    client,
):
    c, state = client
    skills_dir = _install_pdf_skill(state, scripts=True)
    (skills_dir / "broken").mkdir()
    (skills_dir / "broken" / "SKILL.md").write_text("not a skill")

    body = c.get("/api/skills").json()
    (k,) = body["installed"]
    assert (k["id"], k["name"], k["status"], k["has_scripts"]) == (
        "example/pdf-tools",
        "pdf-tools",
        "inert",
        False,
    )
    assert (k["tier"], k["enabled"], k["pinned"], k["exposure"]) == (
        "flagged",
        False,
        False,
        "absent",
    )  # imports start off
    assert (
        k["provenance"]["commit"] == "abc12345"
        and k["provenance"]["category"] == "docs/pdf"
    )
    assert (
        k["provenance"]["scripts_in_source"] is True
        and k["provenance"]["scripts_installed"] is False
    )
    assert [r["path"].endswith("broken") for r in body["rejected"]] == [True]
    assert body["skills"]  # the typed actions are unaffected
    assert (
        body["budget"]["in_prompt"] is False
        and body["budget"]["installed"] == 1
    )


def test_enabling_over_the_api_needs_confirmation_and_flagged_skills_need_the_name_typed(
    client,
):
    c, state = client
    _install_pdf_skill(state, scripts=True)  # scripts make it flagged
    post = lambda **kw: c.post(
        "/api/skills/state", json={"skill": "pdf-tools", **kw}
    )

    assert post(enabled=True).status_code == 409  # not confirmed
    assert (
        post(enabled=True, confirmed=True).status_code == 409
    )  # flagged: name not typed
    assert (
        post(enabled=True, confirmed=True, confirm_text="yes").status_code
        == 409
    )
    assert post(pinned=True).status_code == 409  # cannot pin a disabled skill
    assert (
        post(enabled=True, confirmed=True, confirm_text="pdf-tools").status_code
        == 200
    )
    assert post(pinned=True).status_code == 200
    k = c.get("/api/skills").json()["installed"][0]
    assert (k["enabled"], k["pinned"], k["exposure"], k["changed_by"]) == (
        True,
        True,
        "stub",
        "api",
    )
    assert k["stub_tokens"] > 0
    assert (
        post(enabled=False).status_code == 200
    )  # disabling needs no confirmation
    k = c.get("/api/skills").json()["installed"][0]
    assert (k["enabled"], k["pinned"]) == (False, False)  # and un-pins


def test_nothing_the_model_can_do_changes_skill_state(client):
    """Invariant 3: enabling is the user's act. The model reaches skills only through the registry."""
    _c, state = client
    names = {s.name for s in state.skills.enabled}
    assert names.isdisjoint(
        {
            "enable_skill",
            "disable_skill",
            "pin_skill",
            "skill_state",
            "use_skill",
        }
    )
    assert not any(
        "skill_state" in repr(s.handler) for s in state.skills.enabled
    )


def test_api_status_works_before_any_avatar_manifest_exists(client):
    """A fresh install has no asset manifest; the status endpoint must say so, not 500."""
    c, _state = client
    r = c.get("/api/status")
    assert r.status_code == 200
    assert (
        r.json()["look"]["current_version"] is None
        and r.json()["look"]["versions"] == 0
    )


# --- return-from-away greeting ----------------------------------------------


async def _transition(
    state, old, new, monkeypatch
) -> tuple[list[str], list[str]]:
    from brain.pipeline import _handle_presence_transition

    gestures: list[str] = []
    spoken: list[str] = []

    async def fake_broadcast(event_type, payload):
        if event_type == "play_gesture":
            gestures.append(payload["name"])

    async def fake_speak(_state, text, **_kw):
        spoken.append(text)

    state.hub.broadcast = fake_broadcast
    monkeypatch.setattr(
        type(state.hub), "connected_client_ids", ["desktop_primary"]
    )
    monkeypatch.setattr("brain.pipeline._speak", fake_speak)
    await _handle_presence_transition(state, old, new)
    return gestures, spoken


async def test_returning_from_away_greets_with_wave_and_speech(
    client, monkeypatch
):
    from brain.presence.state_machine import PresenceState

    _c, state = client
    gestures, spoken = await _transition(
        state, PresenceState.AWAY, PresenceState.ACTIVE, monkeypatch
    )
    assert gestures == ["greet"]
    assert len(spoken) == 1
    assert state.store.get_agent_state("last_greeting_timestamp") is not None


async def test_greeting_respects_cooldown_and_idle_is_not_a_return(
    client, monkeypatch
):
    from brain.presence.state_machine import PresenceState

    _c, state = client
    await _transition(
        state, PresenceState.AWAY, PresenceState.ACTIVE, monkeypatch
    )
    _g, spoken = await _transition(
        state, PresenceState.AWAY, PresenceState.ACTIVE, monkeypatch
    )
    assert spoken == []  # inside greet_cooldown_s

    state.store.set_agent_state("last_greeting_timestamp", None)
    _g, spoken = await _transition(
        state, PresenceState.IDLE, PresenceState.ACTIVE, monkeypatch
    )
    assert spoken == []  # idle -> active is not a login


async def test_greeting_can_be_disabled(client, monkeypatch):
    from brain.presence.state_machine import PresenceState

    _c, state = client
    state.settings.presence.greet_on_return = False
    gestures, spoken = await _transition(
        state, PresenceState.AWAY, PresenceState.ACTIVE, monkeypatch
    )
    assert gestures == [] and spoken == []


async def test_greeting_waits_for_overlay_then_speaks(client, monkeypatch):
    from brain.presence.state_machine import PresenceState

    _c, state = client
    calls = {"n": 0}

    def late_client(_self):
        calls["n"] += 1
        return [] if calls["n"] < 3 else ["desktop_primary"]

    async def fast_sleep(_s):
        return None

    _g, _spoken = await _transition(
        state, PresenceState.AWAY, PresenceState.ACTIVE, monkeypatch
    )
    state.settings.presence.greet_cooldown_s = 0
    monkeypatch.setattr(
        type(state.hub), "connected_client_ids", property(late_client)
    )
    monkeypatch.setattr("brain.pipeline.asyncio.sleep", fast_sleep)
    from brain.pipeline import _handle_presence_transition

    await _handle_presence_transition(
        state, PresenceState.AWAY, PresenceState.ACTIVE
    )
    assert calls["n"] >= 3 and state.pending_greeting is None


async def test_greeting_held_without_overlay_and_delivered_on_connect(
    client, monkeypatch
):
    from brain.pipeline import (
        _deliver_pending_greeting,
        _handle_presence_transition,
    )
    from brain.presence.state_machine import PresenceState

    _c, state = client
    spoken: list[str] = []

    async def fake_speak(_state, text, **_kw):
        spoken.append(text)

    async def noop_broadcast(*_a, **_k):
        return None

    state.hub.broadcast = noop_broadcast
    monkeypatch.setattr(type(state.hub), "connected_client_ids", [])
    monkeypatch.setattr("brain.pipeline._speak", fake_speak)
    monkeypatch.setattr("brain.pipeline._GREETING_CLIENT_WAIT_S", 0.0)
    state.store.set_agent_state("last_greeting_timestamp", None)

    await _handle_presence_transition(
        state, PresenceState.AWAY, PresenceState.ACTIVE
    )
    assert spoken == [] and state.pending_greeting is not None
    assert (
        state.store.get_agent_state("last_greeting_timestamp") is None
    )  # cooldown not spent

    task = _deliver_pending_greeting(state)
    assert task is not None
    await task
    assert len(spoken) == 1 and state.pending_greeting is None
    assert state.store.get_agent_state("last_greeting_timestamp") is not None


async def test_stale_held_greeting_is_dropped(client):
    import time

    from brain.pipeline import _deliver_pending_greeting

    _c, state = client
    state.pending_greeting = ("Hey, you're back!", time.time() - 10_000)
    assert _deliver_pending_greeting(state) is None
    assert state.pending_greeting is None


def test_mood_label_names_what_the_overlay_acts_out():
    from brain.personality.mood_label import mood_label

    assert mood_label({}) == "neutral"
    assert mood_label({"valence": 50, "energy": 50, "stress": 50}) == "neutral"
    assert mood_label({"valence": 20, "energy": 90, "stress": 10}) == "sad"
    assert mood_label({"valence": 50, "energy": 20, "stress": 50}) == "bored"
    assert mood_label({"valence": 80, "energy": 50, "stress": 20}) == "content"
    assert mood_label({"valence": 50, "energy": 80, "stress": 50}) == "curious"
    assert (
        mood_label({"valence": 10, "energy": 10, "stress": 90}) == "fidget"
    )  # stress first


# --- GET /appearance/options -----------------------------------------------------


def test_appearance_options_lists_bodies_and_changes_nothing(client):
    c, state = client
    deploy_dir = state.settings.deploy_dir
    before = sorted(p.name for p in deploy_dir.rglob("*"))
    response = c.get("/appearance/options")
    assert response.status_code == 200
    body = response.json()
    assert {b["id"] for b in body["bodies"]} >= {"primitive_blob"}
    assert "matte" in body["materials"]
    assert sorted(p.name for p in deploy_dir.rglob("*")) == before


# --- /appearance/preview ---------------------------------------------------------


def test_preview_rejects_a_bad_spec_like_generate_does(client):
    c, _state = client
    bad = _valid_look_spec_payload()
    bad["base_template"] = "no_such_template"
    assert c.post("/appearance/preview", json=bad).status_code == 422


def test_preview_runs_without_publishing_and_serves_its_picture(
    client, monkeypatch
):
    from brain.appearance import blender_gen
    from brain.appearance import preview as preview_mod

    c, state = client

    async def run_blender(settings, spec_path, out_glb, build_dir):
        out_glb.write_bytes(b"glTF")
        return {"status": "ok"}

    async def render(settings, glb, target, label):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"\x89PNG-preview")
        return target

    monkeypatch.setattr(blender_gen, "_run_blender", run_blender)
    monkeypatch.setattr(
        blender_gen, "_verify_build_output", lambda *a, **k: None
    )
    monkeypatch.setattr(preview_mod, "render_picture", render)

    started = c.post("/appearance/preview", json=_valid_look_spec_payload())
    assert started.status_code == 202
    preview_id = started.json()["id"]
    info: dict = {}
    for _ in range(200):
        info = c.get(f"/appearance/preview/{preview_id}").json()
        if info["state"] in ("ready", "failed"):
            break
        time.sleep(0.01)
    assert info["state"] == "ready"
    picture = c.get(f"/appearance/preview/{preview_id}/picture")
    assert picture.status_code == 200 and picture.content == b"\x89PNG-preview"
    assert not (state.settings.deploy_dir / "manifest.json").exists()

    assert c.delete(f"/appearance/preview/{preview_id}").status_code == 200
    assert c.get(f"/appearance/preview/{preview_id}").status_code == 404
    assert c.get(f"/appearance/preview/{preview_id}/picture").status_code == 404
    assert c.delete(f"/appearance/preview/{preview_id}").status_code == 404


# --- Model settings (docs/ADR_MODEL_SETTINGS_PAGE.md) ---------------------------------------------


def _install_toy(state, name: str = "toy") -> Path:
    folder = state.settings.deploy_dir / "assets" / "custom_templates"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.glb").write_bytes(b"glTF")
    return folder / f"{name}.glb"


def test_model_settings_list_describe_save_and_remove(client):
    c, state = client
    model = _install_toy(state)
    (model.parent / "held.glb").write_bytes(b"glTF")
    (model.parent / "held.hold").write_text("licence unchecked\n")

    listed = {
        m["id"]: m
        for m in c.get("/appearance/model-settings/models").json()["models"]
    }
    assert (
        listed["custom:toy"]["held"] is None
        and listed["custom:held"]["held"] == "licence unchecked"
    )

    info = c.get(
        "/appearance/model-settings", params={"body": "custom:toy"}
    ).json()
    assert (
        info["settings"] == {"format": 1}
        and info["choices"]["has_rig"] is False
    )
    assert "socket_neck" in info["choices"]["sockets"]

    doc = {
        "format": 1,
        "accessories": {"sockets": {"socket_neck": False}},
        "pose": {"face_yaw": 90},
    }
    assert c.post(
        "/appearance/model-settings/validate",
        json={"body": "custom:toy", "settings": doc},
    ).json()["ok"]
    assert (
        c.put(
            "/appearance/model-settings",
            json={"body": "custom:toy", "settings": doc},
        ).status_code
        == 200
    )
    saved = json.loads(
        (model.parent / "toy.config.json").read_text(encoding="utf-8")
    )
    assert saved == doc
    again = c.get(
        "/appearance/model-settings", params={"body": "custom:toy"}
    ).json()
    assert again["settings"] == doc and again["stale"] == []
    assert listed["custom:toy"]["customised"] is False
    after = {
        m["id"]: m
        for m in c.get("/appearance/model-settings/models").json()["models"]
    }
    assert after["custom:toy"]["customised"] is True

    bad = c.put(
        "/appearance/model-settings",
        json={
            "body": "custom:toy",
            "settings": {"format": 1, "pose": {"arm_spread": 99}},
        },
    )
    assert bad.status_code == 422 and bad.json()["detail"]["errors"]
    assert (
        json.loads(
            (model.parent / "toy.config.json").read_text(encoding="utf-8")
        )
        == doc
    )  # unchanged

    # a stale entry is shown, then removed
    stale = {
        "format": 1,
        "animations": {"clips": {"Gone": False}},
        "pose": {"face_yaw": 90},
    }
    (model.parent / "toy.config.json").write_text(json.dumps(stale))
    stale["accessories"] = {"sockets": {"socket_nowhere": False}}
    (model.parent / "toy.config.json").write_text(json.dumps(stale))
    shown = c.get(
        "/appearance/model-settings", params={"body": "custom:toy"}
    ).json()
    assert any("socket_nowhere" in s for s in shown["stale"])
    assert (
        c.delete(
            "/appearance/model-settings/stale", params={"body": "custom:toy"}
        ).status_code
        == 200
    )
    cleaned = json.loads(
        (model.parent / "toy.config.json").read_text(encoding="utf-8")
    )
    assert not cleaned.get("accessories", {}).get("sockets")
    assert cleaned["pose"] == {"face_yaw": 90}


def test_model_settings_refuse_ids_that_are_not_installed_bodies(client):
    c, _state = client
    for body in (
        "custom:missing",
        "../etc/passwd",
        "custom:../x",
        "primitive_blob",
        "",
    ):
        assert (
            c.get(
                "/appearance/model-settings", params={"body": body}
            ).status_code
            == 422
        ), body
        assert (
            c.put(
                "/appearance/model-settings",
                json={"body": body, "settings": {"format": 1}},
            ).status_code
            == 422
        ), body


def test_model_settings_hold_credits_and_face(client):
    c, state = client
    model = _install_toy(state)
    assert (
        c.put(
            "/appearance/model-settings/hold",
            json={"body": "custom:toy", "reason": "check licence"},
        ).status_code
        == 200
    )
    assert (model.parent / "toy.hold").read_text(
        encoding="utf-8"
    ).strip() == "check licence"
    assert (
        c.put(
            "/appearance/model-settings/hold", json={"body": "custom:toy"}
        ).status_code
        == 200
    )
    assert not (model.parent / "toy.hold").exists()
    assert (
        c.put(
            "/appearance/model-settings/hold",
            json={"body": "custom:toy", "reason": "a\nb"},
        ).status_code
        == 422
    )

    done = c.put(
        "/appearance/model-settings/credits",
        json={
            "body": "custom:toy",
            "credits": {
                "title": "Toy",
                "author": "A",
                "license": "CC-BY-NC-4.0",
            },
        },
    )
    assert done.json()["credits"]["title"] == "Toy"
    info = c.get(
        "/appearance/model-settings", params={"body": "custom:toy"}
    ).json()
    assert info["licence_asks"] == [
        "credit the author",
        "non-commercial use only",
    ]
    assert (
        c.put(
            "/appearance/model-settings/credits",
            json={"body": "custom:toy", "credits": {"title": 3}},
        ).status_code
        == 422
    )

    assert (
        c.put(
            "/appearance/model-settings/face",
            json={"body": "custom:toy", "face": {"mouth": {"x": 0.5}}},
        ).status_code
        == 422
    )  # none to edit
    (model.parent / "toy.face.json").write_text(
        json.dumps(
            {
                "eye_l": {"x": 0.4, "z": 0.8, "w": 0.1, "h": 0.1},
                "eye_r": {"x": 0.6, "z": 0.8, "w": 0.1, "h": 0.1},
                "mouth": {"x": 0.5, "z": 0.7, "w": 0.2, "h": 0.05},
                "oval": True,
            }
        )
    )
    ok = c.put(
        "/appearance/model-settings/face",
        json={"body": "custom:toy", "face": {"mouth": {"z": 0.65}}},
    ).json()["face"]
    assert (
        ok["mouth"]["z"] == 0.65
        and ok["mouth"]["x"] == 0.5
        and ok["oval"] is True
    )
    assert (
        c.put(
            "/appearance/model-settings/face",
            json={"body": "custom:toy", "face": {"mouth": {"z": 3}}},
        ).status_code
        == 422
    )
    assert (
        c.put(
            "/appearance/model-settings/face",
            json={"body": "custom:toy", "face": {"nose": {"x": 0.1}}},
        ).status_code
        == 422
    )


def test_the_alignment_sheet_builds_with_unsaved_settings_and_saves_nothing(
    client, monkeypatch
):
    from brain.appearance import blender_gen
    from brain.appearance import preview as preview_mod

    c, state = client
    model = _install_toy(state)
    seen: dict = {}

    async def run_blender(
        settings, spec_path, out_glb, build_dir, settings_override=None
    ):
        seen["spec"] = json.loads(spec_path.read_text(encoding="utf-8"))
        seen["override"] = (
            json.loads(settings_override.read_text(encoding="utf-8"))
            if settings_override
            else None
        )
        out_glb.write_bytes(b"glTF")
        return {"status": "ok"}

    async def render(settings, glb, target, label):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"\x89PNG")
        return target

    monkeypatch.setattr(blender_gen, "_run_blender", run_blender)
    monkeypatch.setattr(
        blender_gen, "_verify_build_output", lambda *a, **k: None
    )
    monkeypatch.setattr(preview_mod, "render_picture", render)

    doc = {
        "format": 1,
        "accessories": {
            "placement": {"socket_waist": {"pouch": {"scale": 0.5}}}
        },
    }
    started = c.post(
        "/appearance/model-settings/alignment",
        json={"body": "custom:toy", "settings": doc},
    )
    assert started.status_code == 202
    info: dict = {}
    for _ in range(200):
        info = c.get(f"/appearance/preview/{started.json()['id']}").json()
        if info["state"] in ("ready", "failed"):
            break
        time.sleep(0.01)
    assert info["state"] == "ready"
    assert seen["override"] == doc
    assert (
        seen["spec"]["accessories"]["socket_waist"] == "pouch"
    )  # the placed item is the one shown
    assert len([v for v in seen["spec"]["accessories"].values() if v]) >= 6
    assert not (model.parent / "toy.config.json").exists()
    assert not (state.settings.deploy_dir / "manifest.json").exists()

    bad = c.post(
        "/appearance/model-settings/alignment",
        json={
            "body": "custom:toy",
            "settings": {"format": 1, "pose": {"arm_spread": 99}},
        },
    )
    assert bad.status_code == 422


def test_rebuild_is_offered_only_for_the_model_the_current_look_is_on(
    client, monkeypatch
):
    c, state = client
    _install_toy(state)
    assert (
        c.post(
            "/appearance/model-settings/rebuild", json={"body": "custom:toy"}
        ).status_code
        == 422
    )  # no look yet
    scheduled: list = []
    monkeypatch.setattr(
        state.evolution, "schedule_generate_from_full_spec", scheduled.append
    )
    spec = _valid_look_spec_payload() | {"base_template": "custom:toy"}
    build_json = {
        "glb_filename": "look-v1.glb",
        "sha256": "a" * 64,
        "created_at": 1.0,
        "status": "ok",
        "seed": 42,
        "evaluated_triangles": 100,
        "size_bytes": 20,
        "has_face": True,
        "speech_indicator_mode": "viseme_shapekeys",
        "capabilities": {
            "has_head": True,
            "has_arms": False,
            "has_legs": False,
            "has_face": True,
        },
        "viseme_shape_keys": [],
        "animation_clips": [],
        "bounds": {"height_m": 1, "width_m": 1, "depth_m": 1},
        "warnings": [],
    }
    save_manifest(
        state.settings.deploy_dir, append_version(None, build_json, spec)
    )
    done = c.post(
        "/appearance/model-settings/rebuild", json={"body": "custom:toy"}
    )
    assert (
        done.status_code == 202
        and scheduled
        and scheduled[0].base_template == "custom:toy"
    )
    _install_toy(state, "other")
    assert (
        c.post(
            "/appearance/model-settings/rebuild", json={"body": "custom:other"}
        ).status_code
        == 422
    )


def test_the_alignment_sheet_can_render_chosen_items_only(client):
    from brain.appearance import model_settings

    c, state = client
    _install_toy(state)
    deploy = state.settings.deploy_dir

    everything = model_settings.alignment_spec(
        deploy, "custom:toy", {"format": 1}
    )
    worn = {k: v for k, v in everything.accessories.model_dump().items() if v}
    assert len(worn) >= 6

    only = model_settings.alignment_spec(
        deploy,
        "custom:toy",
        {"format": 1},
        {socket: None for socket in worn if socket != "socket_waist"},
    )
    assert {k: v for k, v in only.accessories.model_dump().items() if v} == {
        "socket_waist": worn["socket_waist"]
    }

    # an unmentioned socket keeps its default; an unknown socket or item is refused
    kept = model_settings.alignment_spec(
        deploy, "custom:toy", {"format": 1}, {"socket_waist": None}
    )
    assert (
        kept.accessories.socket_waist is None
        and kept.accessories.socket_neck == worn.get("socket_neck")
    )
    for bad in ({"socket_nowhere": None}, {"socket_waist": "no-such-item"}):
        with pytest.raises(model_settings.SettingsError):
            model_settings.alignment_spec(
                deploy, "custom:toy", {"format": 1}, bad
            )

    refused = c.post(
        "/appearance/model-settings/alignment",
        json={
            "body": "custom:toy",
            "settings": {"format": 1},
            "items": {"socket_waist": "no-such-item"},
        },
    )
    assert refused.status_code == 422


# --- multi-language chat (docs/ADR_MULTI_LANGUAGE_CHAT.md), es_MX as the second language ---

_ES_MX_TURN = "Hola, ¿cómo estás? Quiero que me ayudes con esto, por favor."


async def _chat_in_spanish(state, monkeypatch):
    from brain.pipeline import _handle_chat_text

    sent: list[tuple[str, dict]] = []

    async def fake_broadcast(event_type, payload):
        sent.append((event_type, payload))

    state.hub.broadcast = fake_broadcast
    prompts: list[str] = []

    def fake_emit(event_type, payload=None, **_kw):
        if event_type == "turn.prompt" and payload is not None:
            prompts.append(payload["system_prompt"])

    monkeypatch.setattr("brain.pipeline.emit", fake_emit)
    state.language.set_pin("es_MX")
    await _handle_chat_text(state, _ES_MX_TURN)
    return sent, prompts


async def test_spanish_turn_with_no_spanish_voice_is_shown_but_not_spoken(
    client, monkeypatch
):
    _c, state = client
    _wire_fakes(state, chat_reply="¡Claro que sí! Con gusto te ayudo.")
    sent, prompts = await _chat_in_spanish(state, monkeypatch)

    assert "Reply in Mexican Spanish." in prompts[0]
    replies = [p for t, p in sent if t == "chat_response"]
    assert replies[0]["language"] == "es-mx"
    assert replies[0]["text"] == "¡Claro que sí! Con gusto te ayudo."
    # An honest, once-only notice in Spanish; nothing was spoken.
    assert "no tengo voz" in replies[1]["text"]
    assert not [t for t, _ in sent if t == "speech"]
    rows = state.store._conn.execute(
        "SELECT role, language FROM interactions ORDER BY id"
    ).fetchall()
    assert {r["language"] for r in rows} == {"es-mx"}


async def test_spanish_turn_is_spoken_when_a_spanish_voice_exists(
    client, monkeypatch
):
    _c, state = client
    _wire_fakes(state, chat_reply="¡Claro que sí! Con gusto te ayudo.")
    state.tts_pool._local_caps = TTSCapabilities(languages=("en", "es-mx"))
    sent, _prompts = await _chat_in_spanish(state, monkeypatch)

    speech = [p for t, p in sent if t == "speech"]
    assert speech and speech[0]["language"] == "es-mx"
    assert speech[0]["reply_rtl"] is False
    assert state.tts_pool._local.languages == ["es-mx", "es-mx"]
    assert len([t for t, _ in sent if t == "chat_response"]) == 1  # no notice


def _two_engine_pool(state):
    from brain.voice.tts import TTSPool

    english, spanish = _SilentWavTTSBackend(), _SilentWavTTSBackend()
    state.tts_pool = TTSPool(
        [("pocket_cpu", english), ("pocket_es", spanish)],
        None,
        capabilities={
            "pocket_cpu": TTSCapabilities(foreign_text=True, cloning=True),
            "pocket_es": TTSCapabilities(languages=("es",), cloning=True),
        },
    )
    return english, spanish


def _character(state, **profile):
    from brain.config import LanguageConfig, LanguageProfileConfig
    from brain.language import LanguageProfile

    state.language.profile = LanguageProfile(
        LanguageConfig(
            default="en",
            enabled=["en", "es-mx"],
            profile=LanguageProfileConfig(**profile),
        )
    )


async def test_fluent_character_speaks_spanish_natively(client, monkeypatch):
    _c, state = client
    _wire_fakes(state, chat_reply="¡Claro que sí! Con gusto te ayudo.")
    english, spanish = _two_engine_pool(state)
    await _chat_in_spanish(state, monkeypatch)
    assert spanish.languages and not english.languages


async def test_less_fluent_character_speaks_spanish_with_the_home_accent(
    client, monkeypatch
):
    _c, state = client
    _wire_fakes(state, chat_reply="¡Claro que sí! Con gusto te ayudo.")
    english, spanish = _two_engine_pool(state)
    _character(state, fluency=60)  # below the native threshold
    sent, prompts = await _chat_in_spanish(state, monkeypatch)
    # The English-voice engine read the Spanish text; no "no native voice" notice.
    assert english.languages and not spanish.languages
    assert len([t for t, _ in sent if t == "chat_response"]) == 1
    assert "still learning Mexican Spanish" in prompts[0]


async def test_code_switching_reply_is_spoken_per_language_span(
    client, monkeypatch
):
    _c, state = client
    _wire_fakes(
        state,
        chat_reply="Claro que sí, con mucho gusto te ayudo. I will check the weather for you right now.",
    )
    english, spanish = _two_engine_pool(state)
    _character(state, code_switching=80)
    sent, prompts = await _chat_in_spanish(state, monkeypatch)
    langs = [p["language"] for t, p in sent if t == "speech"]
    assert langs == ["es-mx", "en"]
    assert spanish.languages and english.languages
    assert "switch language yourself" in prompts[0]
    # The stored record carries the dominant language of the mixed reply.
    row = state.store._conn.execute(
        "SELECT language FROM interactions WHERE role='assistant' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert row["language"] in ("es-mx", "en")


async def test_english_only_recognizer_is_announced_once_for_spoken_spanish(
    client, monkeypatch
):
    from brain.pipeline import _handle_chat_text

    _c, state = client
    _wire_fakes(state)
    state.settings.voice.stt.local.model_size = "base.en"
    sent = []

    async def fake_broadcast(t, p):
        sent.append((t, p))

    state.hub.broadcast = fake_broadcast
    state.language.set_pin("es_MX")
    for _ in range(2):
        await _handle_chat_text(
            state, _ES_MX_TURN, speak=False, heard=("es", 0.9)
        )
    notices = [
        p["text"]
        for t, p in sent
        if t == "chat_response" and p["provider"] == "language"
    ]
    assert len(notices) == 1 and "solo entiende inglés" in notices[0]


async def test_reply_in_another_language_is_routed_by_what_was_written(
    client, monkeypatch
):
    _c, state = client
    # The turn is Spanish, but the model answered in English: the English
    # engine speaks it, not the Spanish one.
    _wire_fakes(
        state,
        chat_reply="Okay, I will switch to German now. How are you today?",
    )
    english, spanish = _two_engine_pool(state)
    sent, _ = await _chat_in_spanish(state, monkeypatch)
    assert english.languages and not spanish.languages
    replies = [p for t, p in sent if t == "chat_response"]
    assert replies[0]["language"] == "en"


async def test_plain_language_request_is_honoured_even_if_the_model_sends_no_action(
    client, monkeypatch
):
    from brain.pipeline import _handle_chat_text

    _c, state = client
    _wire_fakes(state, chat_reply="Okay, I'll talk to you in German now.")

    async def quiet(*a, **k):
        return None

    state.hub.broadcast = quiet
    await _handle_chat_text(
        state, "Please talk to me in German from now on.", speak=False
    )
    assert state.language.pin == "de"
    await _handle_chat_text(
        state, "Go back to detecting my language automatically.", speak=False
    )
    assert state.language.pin is None


# --- Language settings page endpoints (/language/*) ---------------------------------


def _language_doc(c, **over):
    doc = c.get("/language/settings").json()["settings"]
    doc.update(over)
    return doc


def test_language_settings_get_reports_source_and_options(client):
    c, _state = client
    body = c.get("/language/settings").json()
    assert body["source"] == "config.toml"
    assert body["settings"]["profile"]["fluency"] == 100
    assert body["pin"] is None
    assert "en" in body["speakable_languages"]


def test_language_settings_save_applies_live_and_persists(client):
    c, state = client
    doc = _language_doc(
        c,
        profile={
            "home": "en",
            "fluency": 55,
            "fluency_by_language": {"es_MX": 25},
            "code_switching": 30,
            "voice_languages": ["en"],
        },
    )
    r = c.put("/language/settings", json=doc)
    assert r.status_code == 200 and r.json()["source"] == "page"
    # Applied to the running brain with no restart...
    assert state.language.profile.fluency("es-mx") == 25
    assert state.language.profile.code_switching == 30
    assert c.get("/health").json()["language_profile"]["fluency"] == 55
    # ...and survives a restart: a new brain reads the saved file.
    from brain import language_settings

    assert language_settings.effective(state.settings).profile.fluency == 55


def test_language_settings_invalid_document_is_refused_and_changes_nothing(
    client,
):
    c, state = client
    r = c.put("/language/settings", json=_language_doc(c, code_switching=500))
    assert r.status_code == 422 and "code_switching" in r.json()["detail"]
    assert c.get("/language/settings").json()["source"] == "config.toml"
    assert state.language.profile.code_switching == 0


def test_language_settings_reset_returns_to_config(client):
    c, state = client
    c.put("/language/settings", json=_language_doc(c, code_switching=70))
    assert state.language.profile.code_switching == 70
    body = c.delete("/language/settings").json()
    assert body["source"] == "config.toml"
    assert state.language.profile.code_switching == 0


def test_language_pin_endpoint(client):
    c, state = client
    assert (
        c.put("/language/pin", json={"code": "es_MX"}).json()["pin"] == "es-mx"
    )
    assert state.language.pin == "es-mx"
    assert c.put("/language/pin", json={"code": "auto"}).json()["pin"] is None
    assert c.put("/language/pin", json={"code": "!!"}).status_code == 422


async def test_spanish_reply_to_an_english_turn_is_spoken_by_the_spanish_engine(
    client, monkeypatch
):
    """Seen live: the turn was detected as English, the model answered in Spanish, and the
    English engine read it. The voice follows the language written, with the regional tag.
    """
    from brain.pipeline import _handle_chat_text

    _c, state = client
    _wire_fakes(
        state,
        chat_reply="¡Me siento genial! Todo fluyendo, listo para lo que necesites.",
    )
    english, spanish = _two_engine_pool(state)
    sent = []

    async def fake_broadcast(t, p):
        sent.append((t, p))

    state.hub.broadcast = fake_broadcast
    from brain.config import LanguageConfig

    state.language.apply(LanguageConfig(enabled=["en", "es-mx"]))
    state.language.resolver.current = "en"
    # An English-looking turn the detector cannot call Spanish (one ambiguous word).
    await _handle_chat_text(state, "ok", speak=True)
    assert spanish.languages and not english.languages
    replies = [p for t, p in sent if t == "chat_response"]
    assert replies[0]["language"] == "es-mx"
    speech = [p for t, p in sent if t == "speech"]
    assert {p["language"] for p in speech} == {"es-mx"}


async def test_users_message_is_tagged_with_what_it_is_written_in_not_the_pin(
    client, monkeypatch
):
    from brain.pipeline import _handle_chat_text

    _c, state = client
    _wire_fakes(state, chat_reply="Claro, aquí estoy para lo que necesites.")

    async def fake_broadcast(event_type, payload):
        pass

    state.hub.broadcast = fake_broadcast
    state.language.set_pin("es_MX")
    await _handle_chat_text(
        state, "Please tell me how you are doing today, my friend."
    )
    await _handle_chat_text(
        state, "ok"
    )  # too little to tell: the turn language
    rows = state.store._conn.execute(
        "SELECT role, language FROM interactions ORDER BY id"
    ).fetchall()
    users = [r["language"] for r in rows if r["role"] == "user"]
    assert users == ["en", "es-mx"]


async def test_the_return_greeting_is_written_by_the_character_and_remembered(
    client, monkeypatch
):
    from brain.presence.state_machine import PresenceState

    _c, state = client
    state.store.set_persona("You are a French butler.")
    prompts: list[list[dict]] = []

    async def fake_chat(messages, **_kw):
        prompts.append(messages)
        return "stub", f"Bonsoir, Monsieur {len(prompts)}."

    monkeypatch.setattr(state.local_pool, "chat", fake_chat)
    _g, spoken = await _transition(
        state, PresenceState.AWAY, PresenceState.ACTIVE, monkeypatch
    )
    assert spoken == ["Bonsoir, Monsieur 1."]
    assert "French butler" in prompts[0][0]["content"]
    assert "earlier returns" not in prompts[0][1]["content"]

    # the next return is told what was said before, so it does not repeat it
    state.store.set_agent_state("last_greeting_timestamp", None)
    _g, spoken = await _transition(
        state, PresenceState.AWAY, PresenceState.ACTIVE, monkeypatch
    )
    assert spoken == ["Bonsoir, Monsieur 2."]
    assert '"Bonsoir, Monsieur 1."' in prompts[1][1]["content"]


async def test_the_return_greeting_falls_back_to_the_fixed_line(
    client, monkeypatch
):
    from brain.presence.state_machine import PresenceState

    _c, state = client

    async def broken_chat(*_a, **_kw):
        raise RuntimeError("model is down")

    monkeypatch.setattr(state.local_pool, "chat", broken_chat)
    _g, spoken = await _transition(
        state, PresenceState.AWAY, PresenceState.ACTIVE, monkeypatch
    )
    assert len(spoken) == 1 and spoken[0]  # one of the fixed lines


def test_a_changed_token_applies_to_the_running_daemon(client, monkeypatch):
    c, state = client
    old = _signed(state)
    assert c.get("/api/status", headers=old).status_code == 200
    state.tokens.path.write_text("z" * 40)
    assert c.get("/api/status", headers=old).status_code == 401
    assert (
        c.get("/api/status", headers=auth.bearer_headers("z" * 40)).status_code
        == 200
    )


def test_a_changed_token_drops_open_sockets(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "RECHECK_S", 0.05)
    built_state = build_app_state(_settings(tmp_path))
    _wire_fakes(built_state)
    monkeypatch.setattr(
        "brain.main.build_app_state", lambda *a, **kw: built_state
    )
    with (
        TestClient(app, headers=_signed(built_state)) as c,
        c.websocket_connect(
            "/ws/overlay",
            headers=_signed(built_state) | {"host": "127.0.0.1:8765"},
        ) as ws,
    ):
        ws.send_json(_hello())
        assert ws.receive_json()["type"] == "welcome"
        built_state.tokens.path.write_text("y" * 40)
        with pytest.raises(WebSocketDisconnect) as closed:
            for _ in range(50):
                ws.receive_json()
        assert closed.value.code == 4401


# --- inference capacity (brain/capacity.py) ---------------------------------------


def test_the_overlay_tells_the_governor_when_the_user_is_busy(client):
    c, state = client

    def say(ws, kind, payload):
        ws.send_json(
            {"type": kind, "timestamp": time.time(), "payload": payload}
        )

    with c.websocket_connect(
        "/ws/overlay", headers={"host": "127.0.0.1:8765"}
    ) as ws:
        ws.send_json(_hello())
        ws.receive_json()
        say(ws, "interaction_state", {"state": "active", "client_id": "d"})
        for _ in range(200):
            if state.capacity.dialogue_active():
                break
            time.sleep(0.01)
        assert c.get("/api/status").json()["capacity"]["dialogue_active"]
        say(ws, "interaction_state", {"state": "idle", "client_id": "d"})
        for _ in range(200):
            if not state.capacity.dialogue_active():
                break
            time.sleep(0.01)
    status = c.get("/api/status").json()["capacity"]
    assert status["dialogue_active"] is False
    assert status["backends"]["local"]["agent_slots"] == 0  # one slot: none


def test_the_configured_slots_become_the_governors_backends(tmp_path):
    from brain.capacity import Backend, backends_from

    settings = _settings(
        tmp_path,
        llm={
            "local": {
                "base_url": "http://127.0.0.1:1/v1",
                "model": "m",
                "max_parallel_slots": 4,
            },
            "cloud": {
                "a": {
                    "provider_type": "openai",
                    "base_url": "http://x/v1",
                    "model": "m",
                    "api_key": "k",
                    "max_concurrency": 2,
                    "requests_per_minute": 30,
                },
                "off": {
                    "provider_type": "openai",
                    "base_url": "http://x/v1",
                    "model": "m",
                    "api_key": "k",
                    "enabled": False,
                },
            },
        },
    )
    assert backends_from(settings.llm) == {
        "local": Backend(4, lend=True),
        "a": Backend(2, requests_per_minute=30),
    }


# --- skill permissions (brain/skills/approval.py, permissions.py) -----------------


def test_a_question_reaches_the_overlay_and_its_click_is_the_answer(client):
    c, state = client
    result = {}
    asking = threading.Thread(
        target=lambda: result.update(
            c.post("/api/skills/permissions/test").json()
        )
    )
    asking.start()
    for _ in range(200):  # asked before any overlay is there to see it
        if state.approvals.pending():
            break
        time.sleep(0.01)
    with c.websocket_connect(
        "/ws/overlay", headers={"host": "127.0.0.1:8765"}
    ) as ws:
        ws.send_json(_hello())
        while (message := ws.receive_json())["type"] != (
            "agent_permission_request"
        ):
            pass
        question = message["payload"]
        assert question["kind"] == "test" and question["lines"]
        ws.send_json(
            {
                "type": "agent_permission_response",
                "timestamp": time.time(),
                "payload": {
                    "request_id": question["request_id"],
                    "decision": "allow_once",
                },
            }
        )
        while (message := ws.receive_json())["type"] != (
            "agent_permission_resolved"
        ):
            pass
        assert message["payload"]["decision"] == "allow_once"
        asking.join(timeout=5)
    assert result == {"decision": "allow_once", "how": "clicked"}
    assert state.permissions.list() == []  # a test stores nothing
    logged = "".join(
        p.read_text(encoding="utf-8")
        for p in state.settings.skill_audit_dir.glob("*.jsonl")
    )
    assert "permission.asked" in logged and "permission.answered" in logged


def test_permissions_are_listed_and_forgotten_with_the_token_only(client):
    c, state = client
    state.permissions.add(
        "repo/skill", [("network", "internet")], "fingerprint"
    )
    url = "/api/skills/repo/skill/permissions"
    for method, path in (
        ("get", "/api/skills/permissions"),
        ("delete", url),
        ("post", "/api/skills/permissions/test"),
    ):
        anonymous = getattr(c, method)(path, headers={"Authorization": ""})
        assert anonymous.status_code == 401
    [listed] = c.get("/api/skills/permissions").json()["permissions"]
    assert (listed["skill_id"], listed["target"]) == ("repo/skill", "internet")
    assert c.delete(url).json() == {"skill": "repo/skill", "removed": 1}
    assert state.permissions.list() == []


@pytest.mark.skipif(
    not sandbox_available(),
    reason="docs/ADR_WINDOWS_PORT.md 2.5: until phase 8, the real app's own "
    "catalog offers no skill at all without bwrap",
)
def test_skill_search_finds_enabled_skills_with_the_token_only(client):
    c, state = client
    folder = state.settings.skills_dir / "src" / "pdf-tools"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(
        "---\nname: pdf-tools\ndescription: Merge PDF files.\n---\nbody\n"
    )
    assert (
        c.get(
            "/api/skills/search?q=pdf", headers={"Authorization": ""}
        ).status_code
        == 401
    )
    found = c.get("/api/skills/search?q=merge%20a%20pdf").json()
    assert found["stubs"] == [
        {"id": "src/pdf-tools", "stub": "pdf-tools: Merge PDF files."}
    ]
    assert found["decision"]["skill_id"] == "src/pdf-tools"
    assert c.get("/api/skills/search?q=%20").status_code == 400
    assert c.get("/api/skills/search?q=zebra").json()["stubs"] == []


def _last_said(state):
    return state.store.recent_conversation(10, 60)[-1]


def _overlay_text(ws, text):
    ws.send_json(
        {
            "type": "user_text_input",
            "timestamp": time.time(),
            "payload": {"text": text, "client_id": "desktop_primary"},
        }
    )


def _until(ws, kind):
    while (message := ws.receive_json())["type"] != kind:
        pass
    return message["payload"]


def test_a_typed_answer_on_the_overlay_answers_the_question(client):
    c, state = client
    state.approvals._typed_arm = 0
    result = {}
    asking = threading.Thread(
        target=lambda: result.update(
            c.post("/api/skills/permissions/test").json()
        )
    )
    with c.websocket_connect(
        "/ws/overlay", headers={"host": "127.0.0.1:8765"}
    ) as ws:
        ws.send_json(_hello())
        asking.start()
        _until(ws, "agent_permission_request")
        # the same word through the HTTP chat is conversation, not an answer
        c.post("/chat", json={"text": "yes", "speak": False})
        assert len(state.approvals.pending()) == 1
        _overlay_text(ws, "Yes.")
        assert _until(ws, "agent_permission_resolved")["how"] == "typed"
        asking.join(timeout=5)
    assert result == {"decision": "allow_once", "how": "typed"}


async def test_saying_yes_out_loud_answers_nothing(client):
    _, state = client
    waiting = asyncio.create_task(
        state.approvals.ask(Question("access", "s", "t", ("x",)))
    )
    await asyncio.sleep(0)
    await _handle_chat_text(state, "Yes.", speak=False, heard=("en", 0.9))
    assert not waiting.done()
    last = _last_said(state)
    assert "by voice" in last["content"]
    state.approvals.close()
    assert not (await waiting).allowed


async def test_telling_the_companion_to_forget_takes_the_permission_back(
    client,
):
    _, state = client
    state.permissions.add("repo/git", [("network", "internet")], "f")
    await _handle_chat_text(state, "Forget my permissions for git", speak=False)
    assert state.permissions.list() == []
    said = _last_said(state)["content"]
    assert "repo/git" in said
    await _handle_chat_text(state, "forget my permissions for git", speak=False)
    said = _last_said(state)["content"]
    assert "nothing like that" in said
    logged = "".join(
        p.read_text(encoding="utf-8")
        for p in state.settings.skill_audit_dir.glob("*.jsonl")
    )
    assert '"by": "chat"' in logged or '"by":"chat"' in logged


def test_the_list_says_what_applies_and_single_permissions_can_go(client):
    c, state = client
    state.permissions.add(
        "repo/skill",
        [("network", "internet"), ("network", "local")],
        "stale",
    )
    listed = c.get("/api/skills/permissions").json()["permissions"]
    assert [p["in_force"] for p in listed] == [False, False]
    assert listed[0]["description"] == "Use the internet (any site)"
    url = "/api/skills/repo/skill/permissions?tool=network&target=local"
    assert c.delete(url).json()["removed"] == 1
    assert [p.target for p in state.permissions.list()] == ["internet"]
    anonymous = c.delete(
        "/api/skills/permissions", headers={"Authorization": ""}
    )
    assert anonymous.status_code == 401
    assert c.delete("/api/skills/permissions").json()["removed"] == 1
    assert state.permissions.list() == []


def test_a_long_sentence_is_spoken_in_parts():
    from brain.pipeline import MAX_SPOKEN_CHARS, split_sentences

    long = "He posted to the newsgroup, " * 20 + "and then wrote his own."
    parts = split_sentences(long)
    assert all(len(p) <= MAX_SPOKEN_CHARS for p in parts)
    assert all(p.endswith(",") for p in parts[:-1])
    assert " ".join(parts) == long
    words = split_sentences("word " * 100)
    assert all(len(p) <= MAX_SPOKEN_CHARS for p in words)
    assert " ".join(words) == ("word " * 100).strip()


async def test_a_right_to_left_reply_is_marked_for_the_bubble(
    client, monkeypatch
):
    _c, state = client
    state.tts_pool._local_caps = TTSCapabilities(
        languages=("en", "es-mx", "he")
    )
    _wire_fakes(state, chat_reply="שלום לך, מה שלומך היום?")
    sent, _prompts = await _chat_in_spanish(state, monkeypatch)

    speech = [p for t, p in sent if t == "speech"]
    assert speech and speech[0]["reply_language"] == "he"
    assert speech[0]["reply_rtl"] is True
