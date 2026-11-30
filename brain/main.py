"""Entrypoint: wires config, personality, routing, appearance evolution,
voice, presence, and the overlay IPC hub into one running FastAPI app, plus
the background loops (periodic reflection + autonomous-redesign
eligibility, mood decay, the desktop presence bridge, ephemeral-audio GC).

Run directly (`python -m brain.main`) or via the systemd unit in
deploy/systemd/deskmate-brain.service.

HTTP routes also double as a manual test surface --
`curl -X POST localhost:8765/chat -d '{"text": "hi"}'` exercises the whole
router/personality/voice pipeline without a WebSocket client.
"""

from __future__ import annotations

import asyncio
import base64
import importlib
import json
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, WebSocket
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel

from brain import language_settings
from brain.app_state import AppState
from brain.appearance import model_settings
from brain.appearance.blender_gen import is_build_running
from brain.appearance.build_options import build_options
from brain.appearance.manifest import load_manifest
from brain.appearance.preview import PreviewBusy, clear_previews
from brain.appearance.spec import (
    CatalogError,
    LookSpec,
    validate_against_catalogs,
)
from brain.appearance.thumbnails import ensure_thumbnails
from brain.background import (
    _gc_loop,
    _mood_broadcast_loop,
    _mood_decay_loop,
    _reflection_loop,
)
from brain.config import (
    MOOD_NAMES,
    TRAIT_NAMES,
    Settings,
    get_settings,
    subscribe_if_running,
)
from brain.events import bus, emit
from brain.evolution import AvatarEvolution
from brain.ipc.server import OverlayHub, welcome_config_subset
from brain.language import TurnLanguage
from brain.llm_pool import LLMPool, LocalLLMClient
from brain.personality.manager import PersonalityManager
from brain.personality.profiles import ProfileError
from brain.personality.reflect import run_reflection
from brain.personality.state import PersonalityStore
from brain.pipeline import (
    _broadcast_set_position,
    _deliver_pending_greeting,
    _greet_personality,
    _handle_appearance_progress,
    _handle_chat_text,
    _handle_presence_transition,
    _handle_presence_update,
)
from brain.presence.desktop_bridge import DesktopPresenceBridge, PresenceState
from brain.presence.placement import (
    ScreenInfo,
    WindowState,
)
from brain.router import build_router
from brain.skills.agentskills import discover as discover_agent_skills
from brain.skills.builtin import register_builtin
from brain.skills.manage import (
    StateChangeError,
    build_views,
    change_state,
    summarize,
    view_json,
)
from brain.skills.registry import SkillRegistry
from brain.skills.state import SkillStateStore
from brain.voice.lipsync import RhubarbLipSync
from brain.voice.stt import StreamingSTT, build_stt_coordinator
from brain.voice.tts import build_tts_pool
from brain.voice.voice_select import SeedVoiceSelector

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)
logger = logging.getLogger("deskmate.main")


def build_app_state(settings: Settings | None = None) -> AppState:
    settings = settings or get_settings()
    settings.ensure_dirs()

    store = PersonalityStore(
        settings.personality_db_path,
        TRAIT_NAMES,
        MOOD_NAMES,
        identity_name=settings.personality.identity_name,
    )
    local_pool = LLMPool([("local", LocalLLMClient(settings.llm.local), [])])
    router = build_router(settings)

    desktop_bridge: DesktopPresenceBridge | None = None

    def _get_presence_state() -> PresenceState:
        return (
            desktop_bridge.state
            if desktop_bridge is not None
            else PresenceState.ACTIVE
        )

    async def _on_appearance_progress(payload: dict) -> None:
        await _handle_appearance_progress(state_holder["state"], payload)

    evolution = AvatarEvolution(
        settings,
        store,
        local_pool,
        get_presence_state=_get_presence_state,
        on_progress=_on_appearance_progress,
    )
    evolution.wire_tools(router)

    tts_pool = build_tts_pool(settings)
    stt_coordinator = build_stt_coordinator(settings)
    streaming_stt = StreamingSTT(
        stt_coordinator,
        silence_threshold_ms=settings.voice.stt.silence_threshold_ms,
    )
    lipsync = RhubarbLipSync(
        settings.voice.rhubarb_bin, settings.voice.lipsync_recognizer
    )

    state_holder: dict[str, AppState] = {}

    async def _on_user_text_input(
        _client_id: str, text: str, heard: tuple | None = None
    ) -> None:
        await _handle_chat_text(state_holder["state"], text, heard=heard)

    async def _on_interaction_state(
        _client_id: str, interaction_state: str
    ) -> None:
        state_holder["state"].interaction_active = interaction_state == "active"

    async def _on_asset_swap_result(
        ok: bool, version: int, error: str | None
    ) -> None:
        if ok:
            logger.info(
                "overlay reported asset_swap_result ok for version %s", version
            )
        else:
            logger.warning(
                "overlay reported asset_swap_result failure for version %s: %s",
                version,
                error,
            )
            state_holder["state"].evolution.handle_asset_swap_failure(version)

    async def _on_speech_finished(_client_id: str, utterance_id: str) -> None:
        logger.debug("speech_finished: %s", utterance_id)

    async def _on_overlay_connected(_client_id: str) -> None:
        last = state_holder["state"].last_presence
        if last is not None:
            await _broadcast_set_position(state_holder["state"], *last)
        _deliver_pending_greeting(state_holder["state"])

    hub = OverlayHub(
        settings,
        get_manifest=lambda: load_manifest(settings.deploy_dir),
        streaming_stt=streaming_stt,
        on_user_text_input=_on_user_text_input,
        get_stt_language=lambda: state_holder["state"].language.stt_hint(),
        on_interaction_state=_on_interaction_state,
        on_asset_swap_result=_on_asset_swap_result,
        on_speech_finished=_on_speech_finished,
        on_client_connected=_on_overlay_connected,
    )

    if settings.presence.dbus_service_name:

        async def _on_presence_update(
            window: WindowState | None, screens: list[ScreenInfo]
        ) -> None:
            await _handle_presence_update(
                state_holder["state"], window, screens
            )

        async def _on_presence_transition(
            old_state: PresenceState, new_state: PresenceState
        ) -> None:
            await _handle_presence_transition(
                state_holder["state"], old_state, new_state
            )

        desktop_bridge = DesktopPresenceBridge(
            settings.presence.dbus_service_name,
            settings.presence.dbus_object_path,
            settings.presence.idle_after_s,
            _on_presence_update,
            on_transition=_on_presence_transition,
        )

    skills = SkillRegistry(
        disabled=set(settings.skills.disabled),
        max_actions=settings.skills.max_actions_per_reply,
    )
    register_builtin(skills)

    language = TurnLanguage(language_settings.effective(settings), store, emit)
    state = AppState(
        settings=settings,
        store=store,
        router=router,
        evolution=evolution,
        local_pool=local_pool,
        tts_pool=tts_pool,
        streaming_stt=streaming_stt,
        lipsync=lipsync,
        voice_selector=SeedVoiceSelector(
            settings, store, evolution.current_look_spec
        ),
        hub=hub,
        desktop_bridge=desktop_bridge,
        skills=skills,
        skill_state=SkillStateStore(settings.personality_db_path),
        language=language,
        personalities=PersonalityManager(
            settings,
            store,
            tts_pool,
            evolution,
            greet=lambda profile: _greet_personality(
                state_holder["state"], profile
            ),
            language=language,
        ),
    )
    state_holder["state"] = state
    return state


# --- app lifecycle ---------------------------------------------------------------


async def _apply_reloaded_settings(
    state: AppState, new_settings: Settings
) -> None:
    """After a config.toml reload: keep what the hub hands to *new* clients
    current, and push the overlay-relevant subset (`config_update`, the same
    shape as `welcome.config`) to connected clients -- but only when it
    actually changed, so editing an unrelated key doesn't spam the overlay."""
    changed = welcome_config_subset(new_settings) != welcome_config_subset(
        state.hub.settings
    )
    state.hub.update_settings(new_settings)
    if changed:
        await state.hub.broadcast(
            "config_update", welcome_config_subset(new_settings)
        )


async def _render_missing_look_thumbnails(state: AppState) -> None:
    """Gives every look version a picture for the status page's Looks tab,
    including ones whose .glb is long pruned (rebuilt from the stored spec)."""
    try:
        await ensure_thumbnails(state.settings)
    except Exception:
        logger.exception("look thumbnail backfill failed")


@asynccontextmanager
async def lifespan(app: FastAPI):
    state = build_app_state()
    app.state.deskmate = state

    # The config watcher calls back on its own thread; hop onto the event loop.
    loop = asyncio.get_running_loop()

    def _on_settings_reloaded(new_settings: Settings) -> None:
        try:
            loop.call_soon_threadsafe(
                lambda: asyncio.create_task(
                    _apply_reloaded_settings(state, new_settings)
                )
            )
        except RuntimeError:  # loop already closed (shutdown race)
            pass

    unsubscribe_settings = subscribe_if_running(_on_settings_reloaded)

    state.evolution.reconcile_staged_on_boot()
    state.personalities.restore_on_boot()
    clear_previews(
        state.settings
    )  # a preview never outlives the process that made it

    background = [
        asyncio.create_task(_render_missing_look_thumbnails(state)),
        asyncio.create_task(_reflection_loop(state)),
        asyncio.create_task(_mood_decay_loop(state)),
        asyncio.create_task(_mood_broadcast_loop(state)),
        asyncio.create_task(_gc_loop(state)),
    ]
    if state.desktop_bridge is not None:
        background.append(asyncio.create_task(state.desktop_bridge.run()))
    state.background_tasks = background

    logger.info("deskmate brain daemon up: %s", state.store.get_identity_name())
    try:
        yield
    finally:
        unsubscribe_settings()
        state.personalities.snapshot("shutdown")
        state.previews.discard_all()
        for task in background:
            task.cancel()
        await asyncio.gather(*background, return_exceptions=True)
        await state.router.aclose()
        await state.local_pool.aclose()
        await state.tts_pool.aclose()
        state.store.close()
        state.skill_state.close()


app = FastAPI(title="deskmate brain", lifespan=lifespan)

# Set when the daemon is told to stop: the event stream for the status page ends at once.
_stopping = asyncio.Event()


def _state(app_: FastAPI) -> AppState:
    return app_.state.deskmate


# --- REST surface -----------------------------------------------------------


class ChatRequest(BaseModel):
    text: str
    speak: bool = True


@app.get("/health")
async def health():
    state = _state(app)
    presence = (
        state.desktop_bridge.state
        if state.desktop_bridge is not None
        else PresenceState.ACTIVE
    )
    return {
        "status": "ok",
        "name": state.store.get_identity_name(),
        "active_voice": _describe_active_voice(
            state.settings, state.voice_selector
        ),
        "voice_degraded": state.tts_pool.is_degraded,
        "language": state.language.pin or "auto",
        "active_personality": state.personalities.active_id,
        "speakable_languages": state.tts_pool.speakable_languages(),
        "language_profile": state.language.profile.describe(),
        "presence": presence,
        "traits": state.store.get_traits(),
        "mood": state.store.get_mood(),
    }


_STARTED_AT = time.time()


@app.get("/api/skills")
async def api_skills():
    """Read-only view of the skill registry for the status page: every
    registered skill (enabled or not), its parameters, usage counters, and the
    exact block the model is given."""
    state = _state(app)
    enabled = state.settings.skills.enabled
    installed, rejected = discover_agent_skills(state.settings.skills_dir)
    views = build_views(
        state.settings.skills_dir, installed, state.skill_state.all()
    )
    return {
        "enabled": enabled,
        "max_actions_per_reply": state.skills.max_actions,
        "skills": state.skills.describe(),
        "prompt_block": state.skills.prompt_block() if enabled else "",
        # Agent Skills (SKILL.md) installed from other people: catalogued, never run and never put in the prompt
        # until the agent runtime exists. `budget` is what their pinned stubs would cost.
        "installed": [view_json(v) for v in views],
        "rejected": rejected,
        "budget": summarize(
            state.settings.skills,
            state.settings.llm.smallest_context_tokens(),
            views,
        ),
    }


class SkillStateRequest(BaseModel):
    skill: str
    enabled: bool | None = None
    pinned: bool | None = None
    alias: str | None = None
    # The client must really have asked the user (typed or clicked, never spoken). A flagged skill also needs its
    # name typed back in `confirm_text`. The server can only check that these are present.
    confirmed: bool = False
    confirm_text: str = ""


@app.post("/api/skills/state")
async def api_skill_state(req: SkillStateRequest):
    """Enable, disable, pin or alias an installed Agent Skill. Not reachable by the model: no typed action calls
    this, and replies are only ever parsed into registry skills."""
    state = _state(app)
    installed, _ = discover_agent_skills(state.settings.skills_dir)
    views = build_views(
        state.settings.skills_dir, installed, state.skill_state.all()
    )
    try:
        changed = change_state(
            state.skill_state,
            views,
            req.skill,
            enabled=req.enabled,
            pinned=req.pinned,
            alias=req.alias,
            confirmed=req.confirmed,
            confirm_text=req.confirm_text,
            changed_by="api",
            max_pinned=state.settings.skills.max_pinned,
        )
    except StateChangeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    emit(
        "skill.state",
        {
            "skill": changed.skill_id,
            "enabled": changed.enabled,
            "pinned": changed.pinned,
            "by": "api",
        },
    )
    return {
        "skill": changed.skill_id,
        "enabled": changed.enabled,
        "pinned": changed.pinned,
        "alias": changed.alias,
    }


@app.get("/api/events")
async def api_events(request: Request, since: int = 0):
    """Server-sent stream of what the brain is doing (see brain/events.py):
    the retained backlog after `since` (or Last-Event-ID), then live events.
    Read-only; for the status page."""
    last_id = request.headers.get("last-event-id")
    if last_id and last_id.isdigit():
        since = max(since, int(last_id))

    async def stream():
        with bus.subscribe() as queue:
            sent = since
            for event in bus.since(since):
                sent = event["seq"]
                yield f"id: {sent}\ndata: {json.dumps(event)}\n\n"
            stopping = asyncio.ensure_future(_stopping.wait())
            try:
                while not _stopping.is_set():
                    getting = asyncio.ensure_future(queue.get())
                    done, _ = await asyncio.wait(
                        {getting, stopping},
                        timeout=15.0,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if getting not in done:
                        getting.cancel()
                        if stopping in done:
                            return  # the daemon is stopping: end the stream so it can
                        if await request.is_disconnected():
                            return
                        yield ": keepalive\n\n"
                        continue
                    event = getting.result()
                    if (
                        event["seq"] <= sent
                    ):  # already replayed from the backlog
                        continue
                    sent = event["seq"]
                    yield f"id: {sent}\ndata: {json.dumps(event)}\n\n"
            finally:
                stopping.cancel()

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/status")
async def api_status():
    """Read-only runtime state that only exists in this process's memory, for
    the standalone status page (status_page/). Everything on disk it reads
    for itself."""
    state = _state(app)
    placement = state.last_placement
    window, screens = (
        state.last_presence if state.last_presence is not None else (None, [])
    )
    manifest = load_manifest(state.settings.deploy_dir)
    return {
        "started_at": _STARTED_AT,
        "overlay_clients": state.hub.connected_client_ids,
        "interaction_active": state.interaction_active,
        "build_running": is_build_running(),
        "placement": (
            None
            if placement is None
            else {
                "x": placement.x,
                "y": placement.y,
                "screen": placement.screen_name,
                "hidden": placement.hidden,
            }
        ),
        "window": (
            None
            if window is None
            else {
                "x": window.rect.x,
                "y": window.rect.y,
                "w": window.rect.w,
                "h": window.rect.h,
                "screen": window.screen_name,
                "fullscreen": window.fullscreen,
            }
        ),
        "screens": [
            {
                "name": s.name,
                "x": s.rect.x,
                "y": s.rect.y,
                "w": s.rect.w,
                "h": s.rect.h,
            }
            for s in screens
        ],
        "look": {
            "current_version": (
                manifest.current_version if manifest is not None else None
            ),
            "versions": len(manifest.versions) if manifest is not None else 0,
            "summary": state.evolution.current_look_summary(),
        },
    }


def _describe_active_voice(
    settings: Settings, selector: SeedVoiceSelector
) -> str:
    """The seed voice the companion has persisted (agent_state.current_voice_id,
    written by SeedVoiceSelector) when remote seed voices are in use;
    otherwise derived from the real active TTS config."""
    tts_config = settings.voice.tts
    if tts_config.active_backend == "remote":
        stored = selector.current_voice_id()
        if stored and any(
            stored.startswith(f"remote:{name}:seed:")
            for name in tts_config.remote
        ):
            return stored
        enabled = tts_config.enabled_remote_instances()
        if enabled:
            name = next(
                (n for n, e in tts_config.remote.items() if e is enabled[0]),
                "remote",
            )
            return f"remote:{name}"
    return f"piper:{Path(tts_config.local.voice_model_path).stem}"


@app.post("/chat")
async def chat(req: ChatRequest):
    state = _state(app)
    utterance_id = await _handle_chat_text(state, req.text, speak=req.speak)
    return {"status": "ok", "utterance_id": utterance_id}


@app.get("/appearance/options")
async def appearance_options():
    """What the Build page may offer: per usable body, which controls apply and
    their choices, with the reason when one does not (docs/ADR_BUILD_YOUR_LOOK.md).
    Read-only; reads the deploy directory and runs nothing."""
    state = _state(app)
    return await asyncio.to_thread(build_options, state.settings.deploy_dir)


# --- Language settings (the Admin app's Language page; brain/language_settings.py) ----------------


def _language_view(state: AppState) -> dict:
    return language_settings.describe(
        state.settings, state.language.pin, state.tts_pool.speakable_languages()
    )


@app.get("/language/settings")
async def language_settings_get():
    return _language_view(_state(app))


@app.put("/language/settings")
async def language_settings_save(document: dict):
    """Validate, save and apply live (no restart)."""
    state = _state(app)
    try:
        config = language_settings.parse(document)
    except language_settings.LanguageSettingsError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    await asyncio.to_thread(
        language_settings.save, state.settings.deploy_dir, config
    )
    state.language.apply(config)
    emit("language.settings", {"source": "page"})
    return _language_view(state)


@app.delete("/language/settings")
async def language_settings_reset():
    """Forget the saved settings; `config.toml`'s values apply again."""
    state = _state(app)
    await asyncio.to_thread(language_settings.reset, state.settings.deploy_dir)
    state.language.apply(state.settings.language)
    emit("language.settings", {"source": "config.toml"})
    return _language_view(state)


class LanguagePinRequest(BaseModel):
    code: str  # a language, or "auto"


@app.put("/language/pin")
async def language_pin(req: LanguagePinRequest):
    state = _state(app)
    try:
        state.language.set_pin(req.code)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return _language_view(state)


# --- Personality profiles (docs/ADR_PERSONALITY_PROFILES.md; the Admin app's Personalities page) ------


def _profile_error(exc: ProfileError) -> HTTPException:
    missing = str(exc).startswith("no personality")
    return HTTPException(status_code=404 if missing else 422, detail=str(exc))


class PersonalityCreateRequest(BaseModel):
    # from_current: save the running companion under this name; otherwise a new, empty character.
    from_current: bool = False
    display_name: str
    identity_name: str | None = None
    persona: str | None = None
    look_lock: str | None = None
    traits: dict[str, float] | None = None
    memory: dict | None = None
    voice: dict | None = None


class PersonalityVoiceRequest(BaseModel):
    audio_base64: str | None = None  # a WAV; null removes the sample
    filename: str = ""  # what the file was called, kept to show


@app.get("/personalities")
async def personalities_list():
    return await asyncio.to_thread(_state(app).personalities.listing)


@app.get("/personalities/engines")
async def personalities_engines():
    """The speech engines a voice can be pinned to, in the order they are tried."""
    return {"engines": _state(app).personalities.engines()}


@app.get("/personalities/engines/{name}/settings")
async def personalities_engine_settings(name: str):
    """What one speech engine says it accepts (its own `/capabilities`), so the page can show them."""
    try:
        found = await _state(app).personalities.engine_settings(name)
    except (
        Exception
    ) as exc:  # noqa: BLE001 -- the engine's own failure, shown as is
        raise HTTPException(
            status_code=502,
            detail=f"the engine did not answer ({type(exc).__name__})",
        ) from None
    if found is None:
        raise HTTPException(
            status_code=404, detail="that engine cannot describe its settings"
        )
    return found


class VoicePreviewRequest(BaseModel):
    id: str  # the personality whose saved sample is used
    text: str = ""
    engine: str | None = None
    sample_text: str = ""
    params: dict = {}
    use_sample: bool = True
    engines: list[str] = []
    engine_params: dict[str, dict] = {}


@app.post("/personalities/voice/preview")
async def personalities_voice_preview(req: VoicePreviewRequest):
    """Speak a line with the draft voice and return the audio. Nothing is saved or changed."""
    try:
        wav, engine = await _state(app).personalities.preview_voice(
            req.id,
            req.text,
            engine=req.engine,
            sample_text=req.sample_text,
            params=req.params,
            use_sample=req.use_sample,
            engines=req.engines,
            engine_params=req.engine_params,
        )
    except ProfileError as exc:
        raise _profile_error(exc) from None
    except (
        Exception
    ) as exc:  # noqa: BLE001 -- the engine's own failure, shown as is
        raise HTTPException(
            status_code=502, detail=f"{type(exc).__name__}: {exc}"[:300]
        ) from None
    return Response(
        wav,
        media_type="audio/wav",
        headers={"X-Voice-Engine": engine, "Cache-Control": "no-store"},
    )


@app.get("/personalities/{profile_id}")
async def personalities_get(profile_id: str):
    try:
        return await asyncio.to_thread(
            _state(app).personalities.detail, profile_id
        )
    except ProfileError as exc:
        raise _profile_error(exc) from None


@app.get("/personalities/{profile_id}/picture.png")
async def personalities_picture(profile_id: str):
    manager = _state(app).personalities
    try:
        path = manager.profiles.thumbnail_path(profile_id)
    except ProfileError:
        raise HTTPException(status_code=404) from None
    if not path.is_file():
        raise HTTPException(status_code=404)
    return FileResponse(path, media_type="image/png")


@app.post("/personalities", status_code=201)
async def personalities_create(req: PersonalityCreateRequest):
    manager = _state(app).personalities
    try:
        if req.from_current:
            profile = await asyncio.to_thread(
                manager.create_from_current, req.display_name
            )
        else:
            profile = await asyncio.to_thread(
                manager.create_blank, req.model_dump(exclude={"from_current"})
            )
    except ProfileError as exc:
        raise _profile_error(exc) from None
    return await asyncio.to_thread(manager.detail, profile.id)


class PersonalityImportRequest(BaseModel):
    package_base64: str
    display_name: str | None = None  # blank: the file's own name, made unique
    engines: list[str] = []  # the speech engines to use, first choice first


def _package_bytes(text: str) -> bytes:
    try:
        return base64.b64decode(text, validate=True)
    except ValueError:
        raise HTTPException(
            status_code=422, detail="the file is not valid base64"
        ) from None


@app.get("/personalities/{profile_id}/export")
async def personalities_export(profile_id: str):
    """A personality as a file to share (identity, temperament, voice and look)."""
    try:
        name, data = await asyncio.to_thread(
            _state(app).personalities.export_package, profile_id
        )
    except ProfileError as exc:
        raise _profile_error(exc) from None
    return Response(
        data,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{name}.deskmate-persona.zip"'
        },
    )


@app.post("/personalities/import/inspect")
async def personalities_import_inspect(req: PersonalityImportRequest):
    """What importing this file would make, so the page can show it first. Writes nothing."""
    try:
        return await asyncio.to_thread(
            _state(app).personalities.inspect_package,
            _package_bytes(req.package_base64),
        )
    except ProfileError as exc:
        raise _profile_error(exc) from None


@app.post("/personalities/import", status_code=201)
async def personalities_import(req: PersonalityImportRequest):
    """Clone a personality from a file, with the speech engines chosen for it."""
    manager = _state(app).personalities
    try:
        notes: list[str] = []
        profile = await asyncio.to_thread(
            manager.import_package,
            _package_bytes(req.package_base64),
            display_name=req.display_name,
            engines=req.engines,
            notes=notes,
        )
        status = await asyncio.to_thread(manager.animations, profile)
        if status is not None and (status["missing"] or not status["ready"]):
            notes.append(manager.start_animations(profile.id)[1].rstrip("."))
        detail = await asyncio.to_thread(manager.detail, profile.id)
        return {**detail, "import_notes": notes}
    except ProfileError as exc:
        raise _profile_error(exc) from None


@app.post("/personalities/{profile_id}/animations")
async def personalities_animations(profile_id: str):
    """Make the animations the personality's model lacks (in the background)."""
    manager = _state(app).personalities
    try:
        started, message = manager.start_animations(profile_id)
        detail = await asyncio.to_thread(manager.detail, profile_id)
    except ProfileError as exc:
        raise _profile_error(exc) from None
    if not started:
        raise HTTPException(status_code=409, detail=message)
    return {**detail, "message": message}


@app.put("/personalities/{profile_id}")
async def personalities_update(profile_id: str, changes: dict):
    manager = _state(app).personalities
    changes = dict(changes)
    model = changes.pop("model", None)
    try:
        if isinstance(model, str):
            await manager.change_model(profile_id, model)
        await asyncio.to_thread(manager.update, profile_id, changes)
        return await asyncio.to_thread(manager.detail, profile_id)
    except ProfileError as exc:
        raise _profile_error(exc) from None


@app.put("/personalities/{profile_id}/voice")
async def personalities_voice(profile_id: str, req: PersonalityVoiceRequest):
    manager = _state(app).personalities
    try:
        data = (
            base64.b64decode(req.audio_base64, validate=True)
            if req.audio_base64
            else None
        )
    except ValueError:
        raise HTTPException(
            status_code=422, detail="the voice sample is not valid base64"
        ) from None
    try:
        await asyncio.to_thread(
            manager.set_voice_sample, profile_id, data, req.filename
        )
        return await asyncio.to_thread(manager.detail, profile_id)
    except ProfileError as exc:
        raise _profile_error(exc) from None


@app.delete("/personalities/{profile_id}")
async def personalities_delete(profile_id: str):
    try:
        await asyncio.to_thread(_state(app).personalities.delete, profile_id)
    except ProfileError as exc:
        raise _profile_error(exc) from None
    return {"status": "deleted"}


@app.post("/personalities/save")
async def personalities_save():
    """Save the live character into the active profile now."""
    manager = _state(app).personalities
    if manager.active_id is None:
        raise HTTPException(status_code=409, detail="no personality is active")
    ok = await asyncio.to_thread(manager.snapshot, "api")
    if not ok:
        raise HTTPException(status_code=500, detail="it could not be saved")
    return {"status": "saved"}


@app.post("/personalities/{profile_id}/load", status_code=202)
async def personalities_load(profile_id: str):
    started, text = _state(app).personalities.start_load(profile_id)
    if not started:
        raise HTTPException(status_code=409, detail=text)
    return {"status": "loading", "message": text}


# --- Model settings (docs/ADR_MODEL_SETTINGS_PAGE.md) -------------------------------------------
# A body is named by id and the model_settings module turns it into files; no path comes in.


class ModelSettingsRequest(BaseModel):
    body: str
    settings: dict | None = None
    reason: str | None = None
    credits: dict | None = None
    face: dict | None = None
    # alignment sheet only: socket -> the item to render there, or null for nothing
    items: dict[str, str | None] | None = None


def _settings_error(exc: model_settings.SettingsError) -> HTTPException:
    return HTTPException(status_code=422, detail=str(exc))


def _report(report) -> dict:
    return {"errors": report.errors, "stale": report.stale, "ok": report.ok}


@app.get("/appearance/model-settings/models")
async def model_settings_models():
    """The installed bodies, held ones marked, for the Model settings page's list."""
    deploy = _state(app).settings.deploy_dir
    return {
        "models": await asyncio.to_thread(model_settings.list_models, deploy)
    }


@app.get("/appearance/model-settings")
async def model_settings_get(body: str):
    deploy = _state(app).settings.deploy_dir
    try:
        return await asyncio.to_thread(model_settings.describe, deploy, body)
    except model_settings.SettingsError as exc:
        raise _settings_error(exc) from None


@app.post("/appearance/model-settings/validate")
async def model_settings_validate(req: ModelSettingsRequest):
    deploy = _state(app).settings.deploy_dir
    try:
        report = await asyncio.to_thread(
            model_settings.validate, deploy, req.body, req.settings
        )
    except model_settings.SettingsError as exc:
        raise _settings_error(exc) from None
    return _report(report)


@app.put("/appearance/model-settings")
async def model_settings_save(req: ModelSettingsRequest):
    """Validate and save a body's settings. Applies from the next build of a look on it."""
    deploy = _state(app).settings.deploy_dir
    try:
        report = await asyncio.to_thread(
            model_settings.save, deploy, req.body, req.settings
        )
    except model_settings.SettingsError as exc:
        raise _settings_error(exc) from None
    if not report.ok:
        raise HTTPException(status_code=422, detail=_report(report))
    return _report(report)


@app.delete("/appearance/model-settings/stale")
async def model_settings_remove_stale(body: str):
    deploy = _state(app).settings.deploy_dir
    try:
        report = await asyncio.to_thread(
            model_settings.remove_stale, deploy, body
        )
    except model_settings.SettingsError as exc:
        raise _settings_error(exc) from None
    if not report.ok:
        raise HTTPException(status_code=422, detail=_report(report))
    return _report(report)


@app.put("/appearance/model-settings/hold")
async def model_settings_hold(req: ModelSettingsRequest):
    """Hold a custom model back with `reason`, or release it (no reason)."""
    deploy = _state(app).settings.deploy_dir
    try:
        await asyncio.to_thread(
            model_settings.set_availability, deploy, req.body, req.reason
        )
    except model_settings.SettingsError as exc:
        raise _settings_error(exc) from None
    return {"status": "held" if req.reason else "released"}


@app.put("/appearance/model-settings/credits")
async def model_settings_credits(req: ModelSettingsRequest):
    deploy = _state(app).settings.deploy_dir
    try:
        saved = await asyncio.to_thread(
            model_settings.save_credits, deploy, req.body, req.credits
        )
    except model_settings.SettingsError as exc:
        raise _settings_error(exc) from None
    return {"credits": saved}


@app.put("/appearance/model-settings/face")
async def model_settings_face(req: ModelSettingsRequest):
    deploy = _state(app).settings.deploy_dir
    try:
        saved = await asyncio.to_thread(
            model_settings.save_face, deploy, req.body, req.face
        )
    except model_settings.SettingsError as exc:
        raise _settings_error(exc) from None
    return {"face": saved}


@app.post("/appearance/model-settings/alignment", status_code=202)
async def model_settings_alignment(req: ModelSettingsRequest):
    """A throwaway build of the body with one item in every socket it carries, using `settings`
    (not saved), rendered to a picture. Read it with the ordinary /appearance/preview routes.
    """
    state = _state(app)
    deploy = state.settings.deploy_dir
    try:
        spec = await asyncio.to_thread(
            model_settings.alignment_spec,
            deploy,
            req.body,
            req.settings or {},
            req.items,
        )
        report = await asyncio.to_thread(
            model_settings.validate,
            deploy,
            req.body,
            req.settings or {"format": 1},
        )
    except model_settings.SettingsError as exc:
        raise _settings_error(exc) from None
    if not report.ok:
        raise HTTPException(status_code=422, detail=_report(report))
    try:
        preview = state.previews.start(
            state.settings,
            spec,
            settings_override=req.settings or {"format": 1},
            summary=f"alignment sheet for {req.body}",
        )
    except PreviewBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return preview.public()


@app.post("/appearance/model-settings/rebuild", status_code=202)
async def model_settings_rebuild(req: ModelSettingsRequest):
    """Rebuild the current look so a saved change reaches it: the same call Apply makes, a new
    version (docs/ADR_LOOK_HISTORY.md). Refused unless the current look is on this body.
    """
    state = _state(app)
    deploy = state.settings.deploy_dir
    try:
        current = await asyncio.to_thread(
            model_settings.current_look_spec, deploy, req.body
        )
    except model_settings.SettingsError as exc:
        raise _settings_error(exc) from None
    try:
        validate_against_catalogs(current, deploy)
    except CatalogError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    state.evolution.schedule_generate_from_full_spec(current)
    return {"status": "building", "task": "appearance_generation"}


@app.post("/appearance/preview", status_code=202)
async def appearance_preview(look_spec: LookSpec):
    """Starts a throwaway build of `look_spec` and a picture of it. Nothing is
    published and the live look is untouched (docs/ADR_BUILD_YOUR_LOOK.md)."""
    state = _state(app)
    try:
        validate_against_catalogs(look_spec, state.settings.deploy_dir)
    except CatalogError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    try:
        preview = state.previews.start(state.settings, look_spec)
    except PreviewBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return preview.public()


@app.get("/appearance/preview/{preview_id}")
async def appearance_preview_status(preview_id: str):
    preview = _state(app).previews.get(preview_id)
    if preview is None:
        raise HTTPException(status_code=404, detail="no such preview")
    return preview.public()


@app.get("/appearance/preview/{preview_id}/picture")
async def appearance_preview_picture(preview_id: str):
    preview = _state(app).previews.get(preview_id)
    picture = preview.picture if preview is not None else None
    if picture is None or not picture.is_file():
        raise HTTPException(
            status_code=404, detail="no picture for that preview"
        )
    return FileResponse(
        picture, media_type="image/png", headers={"Cache-Control": "no-store"}
    )


@app.delete("/appearance/preview/{preview_id}")
async def appearance_preview_discard(preview_id: str):
    if not _state(app).previews.discard(preview_id):
        raise HTTPException(status_code=404, detail="no such preview")
    return {"status": "discarded"}


@app.post("/appearance/generate", status_code=202)
async def appearance_generate(look_spec: LookSpec):
    state = _state(app)
    try:
        validate_against_catalogs(look_spec, state.settings.deploy_dir)
    except CatalogError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    state.evolution.schedule_generate_from_full_spec(look_spec)
    return {"status": "building", "task": "appearance_generation"}


@app.post("/appearance/revert")
async def appearance_revert():
    state = _state(app)
    before = load_manifest(state.settings.deploy_dir)
    before_version = before.current_version if before is not None else None
    message = await state.evolution.revert_appearance()
    after = load_manifest(state.settings.deploy_dir)
    if after is not None and after.current_version != before_version:
        return {"status": "ok", "reverted_to_version": after.current_version}
    return {"status": "error", "message": message}


@app.post("/reflect")
async def reflect():
    state = _state(app)
    result = await run_reflection(
        state.store,
        state.local_pool,
        state.language.autonomous(),
        tiered=state.personalities.active_id is not None,
    )
    if result.changed:
        await asyncio.to_thread(state.personalities.snapshot, "reflection")
    return {
        "status": "ok",
        "notes_created": result.notes_created,
        "trait_deltas": result.trait_deltas,
    }


@app.get("/audio/{filename}")
async def get_audio(filename: str):
    state = _state(app)
    if "/" in filename or "\\" in filename or not filename.endswith(".wav"):
        raise HTTPException(status_code=404)
    path = (state.settings.voice_cache_dir / filename).resolve()
    if (
        path.parent != state.settings.voice_cache_dir.resolve()
        or not path.is_file()
    ):
        raise HTTPException(status_code=404)
    return FileResponse(path, media_type="audio/wav")


@app.get("/assets/{filename}")
async def get_asset(filename: str):
    state = _state(app)
    if "/" in filename or "\\" in filename:
        raise HTTPException(status_code=404)
    path = (state.settings.current_dir / filename).resolve()
    if (
        path.parent != state.settings.current_dir.resolve()
        or not path.is_file()
    ):
        raise HTTPException(status_code=404)
    return FileResponse(path, media_type="model/gltf-binary")


@app.websocket("/ws/overlay")
async def ws_overlay(websocket: WebSocket):
    await _state(app).hub.handle_connection(websocket)


def run() -> None:
    import uvicorn

    class _Server(uvicorn.Server):
        async def shutdown(self, sockets=None) -> None:
            # uvicorn waits for every open connection to close before it stops, and the overlay's
            # socket and the status page's event stream never do: closing them is what lets it stop
            # at once instead of at systemd's timeout.
            # (run as `python -m brain.main` this file is `__main__`, and uvicorn serves the
            # `brain.main` it imports itself: the app and the flag to set are that one's)
            served = importlib.import_module("brain.main")
            served._stopping.set()
            state = getattr(served.app.state, "deskmate", None)
            if state is not None:
                await state.hub.close_all()
            await super().shutdown(sockets=sockets)

    settings = get_settings()
    _Server(
        uvicorn.Config(
            "brain.main:app",
            host=settings.server.host,
            port=settings.server.port,
            log_level="info",
            # whatever is still open after this is closed, so a stop is never left to be killed
            timeout_graceful_shutdown=10,
        )
    ).run()


if __name__ == "__main__":
    run()
