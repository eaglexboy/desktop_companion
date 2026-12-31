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
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, WebSocket
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from brain import auth, language_settings
from brain.agents import plan as planning
from brain.agents.loop import Dependencies, skill_available
from brain.agents.manager import PROGRESS, TaskManager
from brain.agents.proposal import PlanProposer
from brain.agents.store import TaskStore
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
    _token_loop,
    _tts_keep_warm_loop,
)
from brain.capacity import InferenceCapacityGovernor, backends_from
from brain.config import (
    MOOD_NAMES,
    TRAIT_NAMES,
    Settings,
    get_settings,
    subscribe_if_running,
)
from brain.events import bus, emit, llm_purpose
from brain.evolution import AvatarEvolution
from brain.idle import wording
from brain.idle.address import find_name
from brain.idle.runner import IdleCompanion, Signals, Voice
from brain.idle.store import APPROVED, DISMISSED, PENDING, IdleStore
from brain.ipc.server import OverlayHub, welcome_config_subset
from brain.language import TurnLanguage, language_name
from brain.llm_pool import LLMPool, LocalLLMClient, thinking
from brain.messages import (
    interface_language,
    message,
    set_gender_source,
    set_interface_language,
    ui,
)
from brain.personality.manager import PersonalityManager
from brain.personality.profiles import ProfileError
from brain.personality.prompts import (
    default_persona,
    describe_mood,
    describe_traits,
)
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
    say_about_permissions,
    say_to_user,
    task_finished,
    task_notice,
)
from brain.presence.placement import (
    ScreenInfo,
    WindowState,
)
from brain.presence.sources.base import PresenceSource
from brain.presence.state_machine import PresenceState
from brain.router import build_router
from brain.skills.agentskills import discover as discover_agent_skills
from brain.skills.agentskills import read_provenance
from brain.skills.approval import (
    ALLOW_ONCE,
    ALWAYS_ALLOW,
    DENY,
    REQUEST_EVENT,
    ApprovalDesk,
    Question,
)
from brain.skills.audit import AuditLog
from brain.skills.builtin import DELEGATION, register_builtin
from brain.skills.import_session import ImportRefused, SkillImporter
from brain.skills.manage import (
    StateChangeError,
    build_views,
    change_state,
    resolve,
    set_vetted,
    summarize,
    view_json,
)
from brain.skills.needs import needs_json
from brain.skills.permissions import (
    PermissionStore,
    TaskGrant,
    describe,
    describe_stored,
)
from brain.skills.registry import SkillRegistry
from brain.skills.runtime import SkillRuntime
from brain.skills.sandbox import sandbox_available
from brain.skills.selection import SelectionError, SkillCatalog
from brain.skills.skill_env import SkillEnvError, SkillEnvStore
from brain.skills.state import SkillStateStore
from brain.voice.lipsync import RhubarbLipSync
from brain.voice.stt import StreamingSTT, build_stt_coordinator
from brain.voice.tts import build_tts_pool
from brain.voice.voice_select import SeedVoiceSelector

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

    desktop_bridge: PresenceSource | None = None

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
        get_language=lambda: state_holder["state"].language.autonomous(),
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

    async def _on_typed_answer(text: str) -> bool:
        state = state_holder["state"]
        outcome = state.approvals.answer_typed(text)
        if outcome == "not_offered":  # said beside the receive loop
            task = asyncio.create_task(
                say_about_permissions(
                    state,
                    state.language.autonomous(),
                    ("permission.always_not_offered", {}),
                )
            )
            state.background_tasks.append(task)
            task.add_done_callback(state.background_tasks.remove)
        return outcome is not None

    async def _on_user_text_input(
        _client_id: str, text: str, heard: tuple | None = None
    ) -> None:
        await _handle_chat_text(state_holder["state"], text, heard=heard)

    async def _on_interaction_state(
        _client_id: str, interaction_state: str
    ) -> None:
        state = state_holder["state"]
        state.interaction_active = interaction_state == "active"
        if state.interaction_active:
            state.note_activity()
        state.capacity.set_interacting(state.interaction_active)
        await state.tasks.refresh_presence()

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
        state_holder["state"].capacity.speech_finished(utterance_id)
        await state_holder["state"].tasks.refresh_presence()

    async def _on_task_cancel() -> None:
        state = state_holder["state"]
        state.capacity.cancel_dedicated()
        state.tasks.cancel_all()

    async def _on_permission_response(request_id: str, decision: str) -> None:
        state_holder["state"].approvals.answer(request_id, decision)

    async def _on_overlay_connected(client_id: str) -> None:
        for question in state_holder["state"].approvals.pending():
            await hub.send_to(client_id, REQUEST_EVENT, question)
        if working := state_holder["state"].tasks.progress_now():
            await hub.send_to(client_id, PROGRESS, working)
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
        on_permission_response=_on_permission_response,
        on_task_cancel=_on_task_cancel,
        on_typed_answer=_on_typed_answer,
    )

    def _record_permission(event: str, **fields: object) -> None:
        AuditLog(settings.skill_audit_dir).write(event, **fields)

    if settings.presence.active:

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

        if os.name == "nt":
            from brain.presence.sources.windows import WindowsDesktopSource

            desktop_bridge = WindowsDesktopSource(
                settings.presence.idle_after_s,
                _on_presence_update,
                on_transition=_on_presence_transition,
            )
        else:
            from brain.presence.sources.linux_kde import LinuxKdeDesktopSource

            desktop_bridge = LinuxKdeDesktopSource(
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

    skill_state = SkillStateStore(settings.personality_db_path)
    permissions = PermissionStore(settings.personality_db_path)
    approvals = ApprovalDesk(hub.send_to_overlays, _record_permission)
    language = TurnLanguage(language_settings.effective(settings), store, emit)
    set_interface_language(language.interface)
    set_gender_source(language.genders)

    def _show_in_new_language() -> None:
        """Sends connected overlays their text again."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # not serving yet: the welcome will carry it
            return
        task = loop.create_task(
            hub.broadcast("config_update", welcome_config_subset(hub.settings))
        )
        interface_updates.add(task)
        task.add_done_callback(interface_updates.discard)

    interface_updates: set[asyncio.Task] = set()
    language.on_interface_change = _show_in_new_language
    capacity = InferenceCapacityGovernor(backends_from(settings.llm))
    catalog = SkillCatalog(lambda: state_holder["state"].settings, skill_state)
    # An enabled installed skill is reached through these, so it never depends on which built-in ones are on.
    skills.keep_on = lambda: (
        DELEGATION
        if state_holder["state"].settings.agents.enabled and catalog.enabled()
        else frozenset()
    )
    runtime = SkillRuntime(
        settings,
        lambda: state_holder["state"].settings,
        states=skill_state,
        permissions=permissions,
        desk=approvals,
        audit=AuditLog(settings.skill_audit_dir),
        skill_env=SkillEnvStore(settings.skill_env_path),
        wsl2_allowed=lambda: state_holder["state"].settings.skills.wsl2_allowed,
    )
    idle_store = IdleStore(
        settings.personality_db_path, limit=settings.idle.wish_limit
    )
    tasks = _build_tasks(
        settings,
        state_holder,
        router,
        capacity,
        catalog,
        runtime,
        approvals,
        hub,
    )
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
        skill_state=skill_state,
        tokens=auth.TokenSource(auth.token_path(settings)),
        permissions=permissions,
        approvals=approvals,
        capacity=capacity,
        skill_catalog=catalog,
        skill_runtime=runtime,
        tasks=tasks,
        idle_store=idle_store,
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
    state.idle = _build_idle(state_holder, router, idle_store, tasks)
    router.observe_capacity(state.capacity)
    return state


def _build_idle(state_holder, router, idle_store, tasks) -> IdleCompanion:
    """What the companion does on its own while nobody is using it."""

    def now_state() -> AppState:
        return state_holder["state"]

    def away() -> bool | None:
        bridge = now_state().desktop_bridge
        if bridge is None:
            return None
        return bridge.state != PresenceState.ACTIVE

    def persona() -> str:
        # The same character the chat speaks with: description, every trait
        # that leans one way, and the mood, not only the strongest traits.
        store = now_state().store
        name = store.get_identity_name()
        text = store.get_persona().strip()
        parts = [
            (
                text + ("" if name in text else f" Your name is {name}.")
                if text
                else default_persona(name)
            )
        ]
        traits = describe_traits(store.get_traits())
        if traits:
            parts.append("Your personality: " + "; ".join(traits) + ".")
        mood = describe_mood(store.get_mood())
        parts.append(
            "Your current mood: "
            + ("; ".join(mood) if mood else "neutral, nothing stands out")
            + "."
        )
        return " ".join(parts)

    def backend_for(choice: str) -> str:
        preference = (
            now_state().settings.agents.backend if choice == "auto" else choice
        )
        return router.agent_backend(preference)

    def address() -> str:
        """ ", Ann" from a name in the user's memory notes, else ", sir" or
        ", ma'am" from the gender noted for them, else nothing."""
        state = now_state()
        language = state.language.autonomous()
        notes = sorted(
            state.store.all_memory_notes(), key=lambda n: not n[1]
        )  # pinned first, newest first within each
        if name := find_name(note.note for note, _ in notes):
            return message(language, "idle.address.name", name=name)
        return message(language, "idle.address")

    async def say(text: str) -> None:
        state = now_state()
        await say_to_user(state, text, aloud=state.settings.idle.ask_aloud)

    def question(
        skill_id: str, items: tuple[tuple[str, str], ...]
    ) -> tuple[str, tuple[str, ...]]:
        lines = tuple(
            describe(tool, target, interface_language())
            for tool, target in items
        )
        return (
            ui("ask.idle.title", skill=skill_id),
            (*lines, ui("ask.idle.only")),
        )

    async def word(skill_id: str, address_: str) -> str | None:
        state = now_state()
        language = state.language.autonomous()
        prompt = wording.build_prompt(
            persona(), language_name(language), skill_id, address_
        )
        with llm_purpose("idle"):
            _, text = await state.local_pool.chat(
                [{"role": "user", "content": prompt}], max_tokens=120
            )
        return text

    voice = Voice(
        say=say,
        ask=lambda q: now_state().approvals.ask(q),
        skill_enabled=lambda skill_id: skill_available(
            now_state().skill_catalog, skill_id
        ),
        address=address,
        fixed=lambda address_, skill: message(
            now_state().language.autonomous(),
            "idle.ask.say",
            address=address_,
            skill=skill,
        ),
        question=question,
        word=word,
    )

    return IdleCompanion(
        idle_store,
        lambda: now_state().settings,
        tasks,
        Signals(
            quiet_s=lambda: time.monotonic() - now_state().last_activity,
            away=away,
            interacting=lambda: now_state().interaction_active,
            persona=persona,
            backend_for=backend_for,
        ),
        record=lambda event, **fields: AuditLog(
            now_state().settings.skill_audit_dir
        ).write(event, **fields),
        voice=voice,
        personality=lambda: now_state().personalities.active_id,
    )


def _build_tasks(
    settings, state_holder, router, capacity, catalog, runtime, approvals, hub
) -> TaskManager:
    """The agent task manager, wired to the model, the skills and the user."""

    async def chat(messages, max_tokens, backend):
        current = state_holder["state"].settings
        # a request that is let to think with no cap may take far longer than a task's usual
        long = thinking.get() is not None
        return await router.agent_chat(
            messages,
            max_tokens=max_tokens,
            backend=backend,
            timeout_s=(
                current.idle.request_timeout_s
                if long
                else current.agents.request_timeout_s
            ),
        )

    routing = router.routing_chat()

    review = planning.reviewer(routing) if routing else None

    def available(ref: str) -> bool:
        return skill_available(catalog, ref)

    def dependencies(announce) -> Dependencies:
        current = state_holder["state"].settings
        return Dependencies(
            chat=chat,
            capacity=capacity,
            catalog=catalog,
            runtime=runtime,
            store=task_store,
            ask=approvals.ask,
            announce=announce,
            context_tokens=current.llm.smallest_context_tokens,
            review=review,
            reply_tokens=current.agents.reply_tokens,
            propose=proposer if current.agents.plans else None,
        )

    task_store = TaskStore(settings.personality_db_path)
    proposer = PlanProposer(
        lambda: state_holder["state"].settings.agents,
        task_store,
        approvals.ask,
        available,
        review,
    )

    async def finished(task) -> None:
        await task_finished(state_holder["state"], task)

    async def notice(key: str, values: dict) -> None:
        await task_notice(state_holder["state"], key, values)

    async def grant_for(request) -> TaskGrant:
        return await runtime.broker.grant_for_request(
            request.text,
            spoken=request.spoken,
            typed_counts_as_approved=state_holder[
                "state"
            ].settings.skills.typed_counts_as_approved,
        )

    return TaskManager(
        task_store,
        lambda: state_holder["state"].settings,
        dependencies,
        hub.broadcast,
        backend=lambda: router.agent_backend(
            state_holder["state"].settings.agents.backend
        ),
        dialogue_active=capacity.dialogue_active,
        on_finished=finished,
        on_notice=notice,
        grant_for=grant_for,
        language=lambda: state_holder["state"].language.autonomous(),
    )


# --- app lifecycle ---------------------------------------------------------------


async def _apply_reloaded_settings(
    state: AppState, new_settings: Settings
) -> None:
    """After a config.toml reload: keep what the hub hands to *new* clients
    current, and push the overlay-relevant subset (`config_update`, the same
    shape as `welcome.config`) to connected clients -- but only when it
    actually changed, so editing an unrelated key doesn't spam the overlay.

    Also rebuilds the local LLM client and the router (both bake a given
    settings snapshot into a real connection object, e.g. the base URL, not
    just hold a reference to it) and swaps in the new settings object itself
    -- without this, editing `[llm.local]` (by hand, or through the Admin
    app's own first-run page / llm_setup.py) had no effect on any real
    completion until brain was fully restarted, only on the next thing that
    happened to call `get_settings()` fresh. Caught 2026-12-10: a chat reply
    kept coming from an old test endpoint for over an hour after config.toml
    was corrected and `brain.config: Config reloaded` had already logged."""
    changed = welcome_config_subset(new_settings) != welcome_config_subset(
        state.hub.settings
    )
    state.hub.update_settings(new_settings)
    state.capacity.configure(backends_from(new_settings.llm))
    state.tokens.path = auth.token_path(new_settings)

    new_local_pool = LLMPool(
        [("local", LocalLLMClient(new_settings.llm.local), [])]
    )
    new_router = build_router(new_settings)
    state.evolution.wire_tools(new_router)
    state.evolution.update_settings(new_settings, new_local_pool)
    state.router = new_router
    state.local_pool = new_local_pool
    state.settings = new_settings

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
    state.personalities.ensure_default()
    clear_previews(
        state.settings
    )  # a preview never outlives the process that made it

    idle = state.idle
    assert idle is not None  # built with the state
    background = [
        asyncio.create_task(_render_missing_look_thumbnails(state)),
        asyncio.create_task(_reflection_loop(state)),
        asyncio.create_task(_mood_decay_loop(state)),
        asyncio.create_task(_mood_broadcast_loop(state)),
        asyncio.create_task(_gc_loop(state)),
        asyncio.create_task(_token_loop(state)),
        asyncio.create_task(_tts_keep_warm_loop(state)),
        asyncio.create_task(idle.run()),
    ]
    if state.desktop_bridge is not None:
        background.append(asyncio.create_task(state.desktop_bridge.run()))
    state.background_tasks = background

    logger.info("deskmate brain daemon up: %s", state.store.get_identity_name())
    try:
        yield
    finally:
        unsubscribe_settings()
        await state.tasks.aclose()
        state.approvals.close()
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
        if getattr(app.state, "skill_importer", None) is not None:
            app.state.skill_importer.close()
        state.permissions.close()
        state.tasks.close()


app = FastAPI(title="deskmate brain", lifespan=lifespan)


def _auth_token(scope) -> str:
    state = getattr(scope["app"].state, "deskmate", None)
    return state.auth_token if state is not None else ""


# Every request and socket needs the access token. /health also answers without one, saying
# only that the daemon is up.
app.add_middleware(
    auth.RequireToken, get_token=_auth_token, open_paths=frozenset({"/health"})
)

# Set when the daemon is told to stop: the event stream for the status page ends at once.
_stopping = asyncio.Event()


def _state(app_: FastAPI) -> AppState:
    return app_.state.deskmate


# --- REST surface -----------------------------------------------------------


class ChatRequest(BaseModel):
    text: str
    speak: bool = True


@app.get("/health")
async def health(request: Request):
    state = _state(app)
    if not auth.is_authorized(
        request.headers.get("authorization", ""), state.auth_token
    ):
        return {"status": "ok"}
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
        state.settings.skills_dir,
        installed,
        state.skill_state.all(),
        wsl2_allowed=lambda: state.settings.skills.wsl2_allowed,
    )
    return {
        "enabled": enabled,
        "sandbox_available": sandbox_available(),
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
        state.settings.skills_dir,
        installed,
        state.skill_state.all(),
        wsl2_allowed=lambda: state.settings.skills.wsl2_allowed,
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
        AuditLog(state.settings.skill_audit_dir).write(
            "skill.state_refused", skill=req.skill, by="api", reason=str(exc)
        )
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    AuditLog(state.settings.skill_audit_dir).write(
        "skill.state",
        skill=changed.skill_id,
        enabled=changed.enabled,
        pinned=changed.pinned,
        alias=changed.alias,
        by="api",
    )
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


class SkillImportPreview(BaseModel):
    url: str = ""  # a git repository, or
    hub: str = ""  # a hub ("clawhub") and the skills chosen from it
    refs: list[str] = Field(default_factory=list, max_length=20)


class SkillSettingRequest(BaseModel):
    skill: str
    name: str
    value: str | None = None  # None clears it


class SkillUpdatePreview(BaseModel):
    skills: list[str] = Field(max_length=300)


class SkillImportPick(BaseModel):
    id: str
    with_scripts: bool = False
    accept_findings: bool = False
    force: bool = False


class SkillImportRun(BaseModel):
    preview_id: str
    skills: list[SkillImportPick]


def _skill_importer(state: AppState) -> SkillImporter:
    found = getattr(app.state, "skill_importer", None)
    if found is None:
        found = SkillImporter(
            lambda: _state(app).settings.skills_dir,
            wsl2_allowed=lambda: _state(app).settings.skills.wsl2_allowed,
        )
        app.state.skill_importer = found
    return found


@app.post("/api/skills/import/preview")
async def api_skill_import_preview(req: SkillImportPreview):
    """Fetches a repository of skills and lists what is in it, with what each
    would need to be installed. Installs nothing."""
    state = _state(app)
    importer_ = _skill_importer(state)
    try:
        if req.hub:
            found = await asyncio.to_thread(
                importer_.preview_hub, req.hub, req.refs
            )
        else:
            found = await asyncio.to_thread(importer_.preview, req.url)
    except ImportRefused as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    AuditLog(state.settings.skill_audit_dir).write(
        "skill.import_preview",
        origin=req.url or req.hub,
        found=len(found["skills"]),
    )
    return found


@app.post("/api/skills/updates/check")
async def api_skill_updates_check():
    """Asks each installed skill's source whether it has a newer version.
    Installs and changes nothing."""
    state = _state(app)
    rows = await asyncio.to_thread(_skill_importer(state).check_updates)
    AuditLog(state.settings.skill_audit_dir).write(
        "skill.update_check",
        checked=len(rows),
        available=sum(r["status"] == "update" for r in rows),
    )
    return {"skills": rows}


@app.post("/api/skills/updates/preview")
async def api_skill_updates_preview(req: SkillUpdatePreview):
    """Fetches the newer version of the chosen skills and shows what changed,
    like an import preview. Install the result with `/api/skills/import`."""
    state = _state(app)
    try:
        return await asyncio.to_thread(
            _skill_importer(state).preview_update, req.skills
        )
    except ImportRefused as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _skill_env(state) -> SkillEnvStore:
    return SkillEnvStore(state.settings.skill_env_path)


def _hints(view) -> tuple[str, ...]:
    """Names the importer noted from the repository's README when it installed the skill."""
    found = read_provenance(view.skill.path).get("env_hints")
    return tuple(str(n) for n in found) if isinstance(found, list) else ()


def _installed_view(state, ref: str):
    installed, _ = discover_agent_skills(state.settings.skills_dir)
    views = build_views(
        state.settings.skills_dir,
        installed,
        state.skill_state.all(),
        wsl2_allowed=lambda: state.settings.skills.wsl2_allowed,
    )
    try:
        return resolve(views, ref)
    except StateChangeError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/skills/settings")
async def api_skill_settings(skill: str):
    """What an installed skill needs (declared by it, or found in its files) and
    whether each is set. A secret's value is never returned."""
    state = _state(app)
    view = _installed_view(state, skill)
    needs = await asyncio.to_thread(needs_json, view.skill, (), _hints(view))
    return await asyncio.to_thread(_skill_env(state).describe, view.id, needs)


@app.post("/api/skills/settings")
async def api_skill_setting(req: SkillSettingRequest):
    """Sets or clears one value for one installed skill. Audited by name, never by value."""
    state = _state(app)
    view = _installed_view(state, req.skill)
    store = _skill_env(state)
    try:
        if req.value is None:
            await asyncio.to_thread(store.clear, view.id, req.name)
        else:
            await asyncio.to_thread(store.set, view.id, req.name, req.value)
    except SkillEnvError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    AuditLog(state.settings.skill_audit_dir).write(
        "skill.setting",
        skill=view.id,
        name=req.name,
        action="clear" if req.value is None else "set",
        by="api",
    )
    needs = await asyncio.to_thread(needs_json, view.skill, (), _hints(view))
    return await asyncio.to_thread(store.describe, view.id, needs)


@app.get("/api/skills/hub/search")
async def api_skill_hub_search(
    hub: str = "clawhub", q: str = "", cursor: str = "", safe: bool = True
):
    """What a skill hub lists for a search, or its most downloaded skills for
    an empty search. Downloads nothing."""
    try:
        return await asyncio.to_thread(
            _skill_importer(_state(app)).search_hub, hub, q, cursor, safe
        )
    except ImportRefused as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/skills/import")
async def api_skill_import(req: SkillImportRun):
    """Installs the chosen skills from a list shown by the preview, one after
    another. They arrive disabled; enabling is a separate, confirmed step."""
    state = _state(app)
    try:
        results = await asyncio.to_thread(
            _skill_importer(state).install,
            req.preview_id,
            [p.model_dump() for p in req.skills],
        )
    except ImportRefused as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    # An update that makes a skill ask for more than it did is not left switched on:
    # turning it on again is the usual, confirmed step.
    for r in results:
        if r["status"] == "installed" and r.get("widened"):
            current = state.skill_state.get(r["skill"])
            if current is not None and current.enabled:
                state.skill_state.put(
                    r["skill"],
                    enabled=False,
                    pinned=current.pinned,
                    alias=current.alias,
                    changed_by="update",
                )
                r["disabled"] = True
                r["messages"].append(
                    "switched off because "
                    + "; ".join(r["widened"])
                    + ": read it, then enable it again"
                )
    AuditLog(state.settings.skill_audit_dir).write(
        "skill.import",
        by="api",
        installed=[r["skill"] for r in results if r["status"] == "installed"],
        refused=[r["id"] for r in results if r["status"] == "refused"],
    )
    return {"results": results}


@app.get("/api/skills/import/{preview_id}/detail")
async def api_skill_import_detail(preview_id: str, skill: str):
    """Everything about one skill in a list shown by the preview, including
    the text of its README, so a person can see what it needs beyond variables.
    """
    try:
        return await asyncio.to_thread(
            _skill_importer(_state(app)).detail, preview_id, skill
        )
    except ImportRefused as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/skills/import/{preview_id}")
async def api_skill_import_discard(preview_id: str):
    _skill_importer(_state(app)).discard(preview_id)
    return {"discarded": True}


@app.get("/api/skills/search")
async def api_skills_search(q: str, category: str | None = None):
    """What the companion's skill search finds for a request among the enabled
    skills, and what it would do about it. Asks no model."""
    state = _state(app)
    try:
        found = await asyncio.to_thread(state.skill_catalog.find, q, category)
    except SelectionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    chosen = await state.skill_catalog.select(q)
    return {
        "stubs": [{"id": i, "stub": t} for i, t in found.stubs],
        "dropped": list(found.dropped),
        "tokens_used": found.tokens_used,
        "budget": found.budget,
        "decision": {
            "kind": chosen.kind,
            "skill_id": chosen.skill_id,
            "how": chosen.how,
        },
    }


class SkillVetRequest(BaseModel):
    skill: str
    vetted: bool = True
    # The skill's name typed back by the user who reviewed its files.
    confirm_text: str = ""


@app.post("/api/skills/vet")
async def api_skill_vet(req: SkillVetRequest):
    """Marks a flagged skill as reviewed, so that it can be offered "Always
    allow" until its files change; or takes the mark back. Not reachable by the
    model."""
    state = _state(app)
    installed, _ = discover_agent_skills(state.settings.skills_dir)
    views = build_views(
        state.settings.skills_dir,
        installed,
        state.skill_state.all(),
        wsl2_allowed=lambda: state.settings.skills.wsl2_allowed,
    )
    try:
        view = await asyncio.to_thread(
            set_vetted,
            state.permissions,
            views,
            req.skill,
            vetted=req.vetted,
            confirm_text=req.confirm_text,
        )
    except StateChangeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    AuditLog(state.settings.skill_audit_dir).write(
        "skill.vetted", skill=view.id, vetted=req.vetted, by="api"
    )
    return {"skill": view.id, "vetted": req.vetted}


@app.get("/api/skills/permissions")
async def api_skill_permissions():
    """The "always allow" answers, each in words, and whether it still applies
    (a skill whose files changed is asked about again)."""
    state = _state(app)
    return {
        "permissions": await asyncio.to_thread(
            describe_stored, state.permissions, state.settings.skills_dir
        )
    }


def _forget(state: AppState, skill_id: str | None, **narrow) -> dict:
    removed = state.permissions.revoke(skill_id, **narrow)
    AuditLog(state.settings.skill_audit_dir).write(
        "permission.revoked",
        skill=skill_id or "*",
        removed=removed,
        by="api",
        **narrow,
    )
    return {"skill": skill_id, "removed": removed}


@app.delete("/api/skills/permissions")
async def api_forget_all_permissions():
    """Forgets every "always allow" of every skill."""
    return _forget(_state(app), None)


@app.delete("/api/skills/{skill_id:path}/permissions")
async def api_forget_skill_permissions(
    skill_id: str, tool: str | None = None, target: str | None = None
):
    """Forgets the "always allow" answers of one skill, installed or not: all of
    them, or only those of the given tool and target."""
    narrow = {
        k: v for k, v in (("tool", tool), ("target", target)) if v is not None
    }
    return _forget(_state(app), skill_id, **narrow)


@app.get("/api/tasks")
async def api_tasks():
    """The agent tasks: running and recent, and what holds work back."""
    state = _state(app)
    return {**state.tasks.status(), "capacity": state.capacity.status()}


@app.get("/api/tasks/{task_id}")
async def api_task(task_id: str):
    state = _state(app)
    task = state.tasks.get(task_id)
    if task is None:
        raise HTTPException(404, "no such task")
    return {**state.tasks.view(task), "log": state.tasks.logs(task_id)}


@app.post("/api/tasks/{task_id}/cancel")
async def api_cancel_task(task_id: str):
    """Stops a running task. The same as telling the companion to stop."""
    if not _state(app).tasks.cancel(task_id):
        raise HTTPException(404, "that task is not running")
    return {"task_id": task_id, "cancelled": True}


@app.get("/api/plans")
async def api_plans():
    """The latest plans (a job split into tasks), with each task's state."""
    return {"plans": _state(app).tasks.plans()}


@app.get("/api/plans/{plan_id}")
async def api_plan(plan_id: str):
    plan = _state(app).tasks.plan_view(plan_id)
    if plan is None:
        raise HTTPException(404, "no such plan")
    return plan


@app.post("/api/plans/{plan_id}/cancel")
async def api_cancel_plan(plan_id: str):
    """Stops a plan: what runs is stopped and what has not started never will."""
    if not _state(app).tasks.cancel_plan(plan_id):
        raise HTTPException(404, "that plan is not running")
    return {"plan_id": plan_id, "cancelled": True}


class IdleWishRequest(BaseModel):
    decision: str  # "approved", "dismissed" or "pending"


def _idle(state: AppState) -> tuple[IdleCompanion, IdleStore]:
    assert state.idle is not None and state.idle_store is not None
    return state.idle, state.idle_store


@app.get("/api/idle")
async def api_idle():
    """The companion's own time: whether it is on, what it may spend, what it
    refused for want of an approval (for the user to approve for next time),
    and its private log."""
    state = _state(app)
    idle, store = _idle(state)
    cfg = state.settings.idle
    return {
        "enabled": cfg.enabled,
        "backend": cfg.backend,
        "budget": idle.budget_view(),
        "running": state.tasks.idle_tasks(),
        "wishes": [w.view() for w in store.wishes()],
        "suggestions": store.suggestions(),
        "runs": [_idle_run(state, run) for run in store.runs(20)],
        "thoughts": (
            store.thoughts(30, notes_only=True) if cfg.monologue else []
        ),
    }


def _idle_run(state: AppState, run: dict) -> dict:
    """A run, with how its task is going."""
    task = state.tasks.get(run["task_id"]) if run.get("task_id") else None
    return {
        **run,
        "status": task.status if task else "",
        "summary": task.summary if task else "",
        "error": task.error if task else "",
        "turns": task.turns_used if task else 0,
        "tokens": task.tokens_used if task else 0,
    }


@app.get("/api/idle/runs/{task_id}")
async def api_idle_run(task_id: str):
    """One thing it did on its own: what it thought, request by request, and
    each step it took (the same log as the Tasks list)."""
    state = _state(app)
    idle, store = _idle(state)
    run = next((r for r in store.runs(200) if r["task_id"] == task_id), None)
    if run is None:
        raise HTTPException(404, "no such run")
    log = state.tasks.logs(task_id)
    task = state.tasks.get(task_id)
    ended = (task.finished_at if task else None) or time.time()
    saved = set()
    for line in log:
        if line["action"] == "save":
            try:
                path = json.loads(line["input"] or "{}").get("path")
            except (ValueError, AttributeError):
                continue
            if isinstance(path, str):
                saved.add(path.replace("\\", "/").lstrip("/"))
    files = await asyncio.to_thread(idle.home().files)
    return {
        "run": _idle_run(state, run),
        "prompt": store.prompt_of(task_id),
        "thoughts": store.thoughts_of(task_id),
        "log": log,
        "wishes": [w.view() for w in store.wishes_of_run(run["run_id"])],
        # what it wrote or changed during this run: saved by it, or modified while it was going
        "files": [
            f.view()
            for f in files
            if f.path in saved or run["started_at"] <= f.modified <= ended + 2
        ],
    }


@app.get("/api/idle/home")
async def api_idle_home():
    """What the companion has kept in its own folder, newest first, for the user to read."""
    idle, _ = _idle(_state(app))
    home = idle.home()
    files = await asyncio.to_thread(home.files)
    return {
        "folder": str(home.folder),
        "files": [f.view() for f in files],
    }


@app.get("/api/idle/home/file")
async def api_idle_home_file(path: str):
    idle, _ = _idle(_state(app))
    read = await asyncio.to_thread(idle.home().read, path)
    if read is None:
        raise HTTPException(404, "no such file")
    text, cut = read
    return {"path": path, "text": text, "cut": cut}


@app.post("/api/idle/suggestions/{suggestion_id}")
async def api_idle_suggestion(suggestion_id: int, req: IdleWishRequest):
    """Done with a skill the companion suggested (it has been looked at, or is not wanted): it stays out of
    the list, and is not suggested again. Nothing is installed by this."""
    _, store = _idle(_state(app))
    if req.decision not in ("dismissed", "pending"):
        raise HTTPException(422, "decision must be dismissed or pending")
    if not store.decide_suggestion(
        suggestion_id, DISMISSED if req.decision == "dismissed" else PENDING
    ):
        raise HTTPException(404, "no such suggestion")
    return {"id": suggestion_id, "status": req.decision}


@app.post("/api/idle/wishes/{wish_id}")
async def api_idle_wish(wish_id: int, req: IdleWishRequest):
    """The user's answer to something the companion wanted while alone: allow it
    for idle use from now on, dismiss it, or put it back. This is not an
    "always allow" for the user's own requests."""
    state = _state(app)
    _, store = _idle(state)
    status = {
        "approved": APPROVED,
        "dismissed": DISMISSED,
        "pending": PENDING,
    }.get(req.decision)
    if status is None:
        raise HTTPException(
            422, "decision must be approved, dismissed or pending"
        )
    wish = next((w for w in store.wishes() if w.id == wish_id), None)
    if wish is None:
        raise HTTPException(404, "no such wish")
    if status == APPROVED and wish.flagged:
        raise HTTPException(
            409,
            "its files have findings: review them on this page first, then it can ask again",
        )
    store.decide(wish_id, status)
    AuditLog(state.settings.skill_audit_dir).write(
        "idle.decided",
        skill=wish.skill_id,
        tool=wish.tool_name,
        target=wish.target,
        decision=status,
        by="api",
    )
    return {"id": wish_id, "status": status}


@app.delete("/api/idle/wishes/{wish_id}")
async def api_idle_forget_wish(wish_id: int):
    _, store = _idle(_state(app))
    if not store.forget(wish_id):
        raise HTTPException(404, "no such wish")
    return {"id": wish_id, "removed": True}


@app.post("/api/idle/stop")
async def api_idle_stop():
    """Stops what the companion is doing on its own, now."""
    idle, _ = _idle(_state(app))
    return {"stopped": idle.stop_for_user()}


@app.post("/api/skills/permissions/test")
async def api_test_permission_prompt():
    """Shows a sample question on the overlay and returns the answer, to check
    that asking works. It grants and stores nothing."""
    state = _state(app)
    answer = await state.approvals.ask(
        Question(
            kind="test",
            skill="",
            title=ui("ask.test.title"),
            lines=(
                ui("ask.may.internet"),
                ui("ask.may.read_folder", path="/an/example/folder"),
            ),
            choices=(ALLOW_ONCE, ALWAYS_ALLOW, DENY),
        )
    )
    return {"decision": answer.decision, "how": answer.how}


@app.get("/api/events")
async def api_events(request: Request, since: int = 0):
    """Server-sent stream of what the brain is doing (see brain/events.py):
    the retained backlog after `since` (or Last-Event-ID), then live events.
    Read-only; for the status page."""
    last_id = request.headers.get("last-event-id")
    if last_id and last_id.isdigit():
        since = max(since, int(last_id))

    state = _state(app)
    token = state.auth_token  # the stream ends if this stops being the token

    async def stream():
        with bus.subscribe() as queue:
            sent = since
            for event in bus.since(since):
                sent = event["seq"]
                yield f"id: {sent}\ndata: {json.dumps(event)}\n\n"
            stopping = asyncio.ensure_future(_stopping.wait())
            written = time.monotonic()
            try:
                while not _stopping.is_set() and state.auth_token == token:
                    getting = asyncio.ensure_future(queue.get())
                    done, _ = await asyncio.wait(
                        {getting, stopping},
                        timeout=auth.RECHECK_S,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if getting not in done:
                        getting.cancel()
                        if stopping in done:
                            return  # the daemon is stopping: end the stream so it can
                        if await request.is_disconnected():
                            return
                        if time.monotonic() - written >= 15.0:
                            written = time.monotonic()
                            yield ": keepalive\n\n"
                        continue
                    event = getting.result()
                    if (
                        event["seq"] <= sent
                    ):  # already replayed from the backlog
                        continue
                    sent = event["seq"]
                    written = time.monotonic()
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
        "capacity": state.capacity.status(),
        "tasks": state.tasks.status(),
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
        Exception  # noqa: BLE001 -- the engine's own failure, shown as is
    ) as exc:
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
        Exception  # noqa: BLE001 -- the engine's own failure, shown as is
    ) as exc:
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
    notes: list[str] = []
    try:
        if isinstance(model, str):
            await manager.change_model(profile_id, model, notes)
        updated = await asyncio.to_thread(manager.update, profile_id, changes)
        # a new name renames the folder, so the id may have changed
        detail = await asyncio.to_thread(manager.detail, updated.id)
        return {**detail, "model_notes": notes}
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

    from brain.logsetup import configure_logging

    configure_logging("brain")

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
                state.approvals.close()  # a waiting request would hold the stop up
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
