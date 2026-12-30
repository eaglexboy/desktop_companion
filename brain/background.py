"""
The daemon's background loops: reflection, mood decay and broadcast, voice cache
clean-up, and dropping clients when the access token changes.
"""

from __future__ import annotations

import asyncio
import logging
import time

from brain import auth
from brain.app_state import AppState
from brain.appearance.blender_gen import is_build_running
from brain.events import emit
from brain.ipc.server import CLOSE_UNAUTHORIZED
from brain.personality.mood_label import mood_label
from brain.personality.reflect import (
    maybe_trigger_autonomous_redesign,
    run_reflection,
)
from brain.presence.state_machine import PresenceState

logger = logging.getLogger("deskmate.main")

_GC_INTERVAL_S = 300.0
_GC_TTL_S = 600.0


# --- background loops -----------------------------------------------------------


async def _reflection_loop(state: AppState) -> None:
    """One combined cycle: autonomous-redesign eligibility is evaluated in
    the same reflect.py pass as personality reflection itself, not on a
    separate timer."""
    while True:
        await asyncio.sleep(state.settings.personality.reflection_interval_s)
        try:
            result = await run_reflection(
                state.store,
                state.local_pool,
                state.language.autonomous(),
                tiered=state.personalities.active_id is not None,
            )
            if result.changed:
                # A crash loses at most one cycle of what the character earned.
                await asyncio.to_thread(
                    state.personalities.snapshot, "reflection"
                )
        except Exception:
            logger.exception("reflection loop iteration failed")
        try:
            await maybe_trigger_autonomous_redesign(
                state.store,
                is_build_running=is_build_running,
                is_user_interacting=lambda: state.interaction_active,
                redesign_cooldown_hours_min=state.settings.appearance.redesign_cooldown_hours_min,
                redesign_cooldown_hours_max=state.settings.appearance.redesign_cooldown_hours_max,
                autonomous_redesign_probability=state.settings.appearance.autonomous_redesign_probability,
                on_eligible=state.evolution.trigger_b_on_eligible,
            )
        except Exception:
            logger.exception("Trigger-B eligibility check failed")


async def _mood_decay_loop(state: AppState) -> None:
    while True:
        await asyncio.sleep(state.settings.personality.mood_decay_interval_s)
        try:
            state.store.decay_mood(state.settings.personality.mood_half_life_s)
        except Exception:
            logger.exception("mood decay loop iteration failed")


async def _mood_broadcast_loop(state: AppState) -> None:
    """Tells the overlay how the companion feels, as a label (`mood_label`) and the dimensions, so
    that it plays the idles that go with it (a droop when low, folded arms when bored...).
    """
    while True:
        try:
            mood = state.store.get_mood()
            await state.hub.broadcast(
                "mood_update", {"mood": mood_label(mood), **mood}
            )
        except Exception:
            logger.exception("mood broadcast loop iteration failed")
        await asyncio.sleep(_MOOD_BROADCAST_INTERVAL_S)


_MOOD_BROADCAST_INTERVAL_S = 30.0


async def _token_loop(state: AppState) -> None:
    """A changed access token takes effect on open sockets too: they are closed, and
    a client holding the new one reconnects."""
    last = state.auth_token
    while True:
        await asyncio.sleep(auth.RECHECK_S)
        try:
            token = state.auth_token
            if token != last:
                last = token
                await state.hub.close_all(code=CLOSE_UNAUTHORIZED)
                emit("auth.token_changed", {})
                logger.info("access token changed; connected clients dropped")
        except Exception:
            logger.exception("access token check failed")


async def _gc_loop(state: AppState) -> None:
    """Sweeps ephemeral synthesized-speech WAVs older than _GC_TTL_S --
    these are write-once playback artifacts (GET /audio/{utterance_id}.wav),
    never read again once the overlay has played them."""
    while True:
        await asyncio.sleep(_GC_INTERVAL_S)
        try:
            cutoff = time.time() - _GC_TTL_S
            for wav_path in state.settings.voice_cache_dir.glob("*.wav"):
                try:
                    if wav_path.stat().st_mtime < cutoff:
                        wav_path.unlink()
                except OSError:
                    pass  # already gone, or a permissions race -- not worth logging every tick
        except Exception:
            logger.exception("voice cache GC iteration failed")


async def _tts_keep_warm_loop(state: AppState) -> None:
    """Keeps the remote speech engines warm: after `voice.tts.keep_warm_s` of
    silence, sends each one the same throwaway request the return greeting uses.
    Skipped while the user is away (the return warm-up covers that) and while the
    pool has spoken recently. A failed warm-up is only logged; the real request
    decides whether an engine is down."""
    while True:
        interval = state.settings.voice.tts.keep_warm_s
        if interval <= 0:
            await asyncio.sleep(30.0)
            continue
        pool = state.tts_pool
        await asyncio.sleep(max(1.0, interval - pool.idle_s()))
        try:
            pool = state.tts_pool
            bridge = state.desktop_bridge
            away = bridge is not None and bridge.state == PresenceState.AWAY
            if (
                pool.has_remote
                and not away
                and pool.idle_s() >= state.settings.voice.tts.keep_warm_s
            ):
                await pool.warm_up(
                    state.settings.voice_cache_dir / "_keepwarm.wav"
                )
        except Exception:
            logger.exception("TTS keep-warm iteration failed")
