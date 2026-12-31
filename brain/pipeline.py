"""
The chat and speech pipeline shared by POST /chat and the overlay socket: sentence
splitting, speaking a reply, handling typed or spoken text, presence updates and
the return greeting.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
from pathlib import Path

from brain.agents import report
from brain.agents.request import set_request
from brain.agents.stop import is_stop_request
from brain.app_state import AppState
from brain.appearance.manifest import load_manifest
from brain.capacity import COMPANION, DedicatedModeActive
from brain.events import begin_turn, emit, llm_purpose
from brain.ipc.server import project_manifest
from brain.language import (
    detect_language_request,
    dominant_language,
    identify_text,
    is_rtl,
    language_name,
    native_name,
    primary_language,
    split_language_spans,
)
from brain.messages import has_language, message
from brain.personality.prompts import build_system_prompt, rank_memory_notes
from brain.personality.state import MAX_STANDING_IN_PROMPT
from brain.presence.placement import (
    ScreenInfo,
    WindowState,
    choose_position,
    is_own_window,
)
from brain.presence.state_machine import PresenceState
from brain.router import ReplyFormat
from brain.skills import permission_chat
from brain.skills.builtin import NOT_STARTED, gesture_intensity
from brain.skills.registry import SkillCall
from brain.skills.reply import (
    FORMAT_REMINDER,
    REPAIR_PROMPT,
    is_structured,
    parse_reply,
)
from brain.skills.transcribe import requested_path, transcribe_file
from brain.voice.delivery import pick_delivery
from brain.voice.lipsync import extract_visemes_if_needed
from brain.voice.plaintext import to_plain_speech
from brain.voice.stereo import ensure_stereo_wav
from brain.voice.tts import SpeechUnavailable

logger = logging.getLogger("deskmate.main")

_LONG_REPLY_CHARS = 280  # pick_delivery's is_long_or_code heuristic


# --- shared chat/speech pipeline (used by both POST /chat and the WS
# user_text_input/audio-transcription paths) -----------------------------------


def _is_long_or_code(text: str) -> bool:
    return len(text) > _LONG_REPLY_CHARS or "```" in text


# Sentence terminators: a run of non-terminator characters followed by one or
# more of . ! ? -- the same boundary rule the TalkWithMe reference client uses
# to keep each TTS request short enough to finish inside a remote timeout.
_SENTENCE_RE = re.compile(r"[^.!?。！？]*[.!?。！？]+")
# A longer sentence is spoken in parts: one request for all of it can outlast a
# remote voice's `timeout_s` (a CPU voice takes about 3 s for 100 characters),
# and the rest of the reply then falls back to the local voice.
MAX_SPOKEN_CHARS = 220
_CLAUSE_RE = re.compile(r"[;:,，；：、](?=\s|$)|\s[—–-](?=\s)|[，；：、]")


def _parts(sentence: str, limit: int = MAX_SPOKEN_CHARS) -> list[str]:
    """`sentence` in pieces no longer than `limit`, cut after a comma or the
    like where there is one in reach, else between words."""
    parts = []
    while len(sentence) > limit:
        head = sentence[:limit]
        ends = [m.end() for m in _CLAUSE_RE.finditer(head)]
        cut = ends[-1] if ends and ends[-1] >= limit // 3 else head.rfind(" ")
        if cut <= 0:
            cut = limit
        parts.append(sentence[:cut].strip())
        sentence = sentence[cut:].strip()
    return [*parts, sentence]


def split_sentences(text: str) -> list[str]:
    """Splits a reply into speakable sentences; a trailing fragment with no
    terminator is kept as its own final sentence. Fragments with no word
    characters (a stray "..." or "!") are dropped -- there is nothing to say."""
    sentences: list[str] = []
    last_end = 0
    for match in _SENTENCE_RE.finditer(text):
        sentences.append(match.group(0).strip())
        last_end = match.end()
    sentences.append(text[last_end:].strip())
    return [
        part for s in sentences for part in _parts(s) if re.search(r"\w", part)
    ]


def _written_language(state: AppState, text: str, language: str) -> str | None:
    """The language `text` is clearly written in when it is not `language`
    (as the configured regional tag), else None. A clear lead, not a high share:
    the identifier splits its score among similar languages, so a plain Spanish
    sentence tops out near 0.4."""
    guess = identify_text(text)
    if (
        len(guess) > 0
        and len(text.split()) >= 4
        and primary_language(guess[0][0]) != primary_language(language)
        and guess[0][1] >= 0.35
        and guess[0][1] >= 2 * (guess[1][1] if len(guess) > 1 else 0.0)
    ):
        return state.language.regional(guess[0][0])
    return None


def _message_language(state: AppState, text: str, language: str) -> str:
    """The language recorded for the user's own message: what it is written in
    when that is clear, else the turn language. Not the turn language alone, which
    follows a pin: someone who pinned Spanish and writes English wrote English.
    """
    return _written_language(state, text, language) or language


def _reply_spans(
    state: AppState, text: str, language: str
) -> list[tuple[str, str]]:
    """The reply as (text, language) spans: one span unless the character
    code-switches or barely speaks the language (answers mostly in its home
    language with the odd word of the user's)."""
    profile = state.language.profile
    if not profile.mixes(language):
        # The model is told to follow the user's language, so a reply can come
        # back in a different one than the turn's (the turn language is a
        # detection, not a promise). Route by what was actually written, so a
        # voice never reads text in a language it was not chosen for.
        written = _written_language(state, text, language)
        return [(text, written or language)]
    return split_language_spans(
        text,
        language,
        by_phrase=profile.code_switching >= 50 or profile.below_floor(language),
    )


async def _announce_language(
    state: AppState, language: str, key: str, *, spoken: bool
) -> None:
    """Says once per language and kind what the voice can and cannot do, in
    that language. Shown and stored like any reply; spoken only when it can be
    (the accented notice is, the no-voice one cannot be)."""
    seen = state.language_notices
    if (language, key) in seen:
        return
    seen.add((language, key))
    # The language's own name reads naturally inside its own sentence; a line
    # that fell back to English names it in English.
    name = (
        native_name(language)
        if has_language(language)
        else language_name(language)
    )
    await _say(
        state,
        language,
        message(language, key, language=name),
        provider="language",
        spoken=spoken,
    )


async def _say(
    state: AppState,
    language: str,
    text: str,
    *,
    provider: str,
    spoken: bool,
    aloud: str | None = None,
) -> str:
    """A line of the companion's own (no model): stored and shown like any
    reply, and spoken if asked (`aloud` instead, where reading all of it out
    would not do). Returns its utterance id."""
    state.store.log_interaction(
        "assistant", text, provider=provider, language=language
    )
    utterance_id = f"utt_{int(time.time() * 1000)}"
    await state.hub.broadcast(
        "chat_response",
        {
            "utterance_id": utterance_id,
            "text": text,
            "provider": provider,
            "escalated": False,
            "rationale": "",
            "language": language,
        },
    )
    if spoken:
        await _speak(
            state,
            aloud or text,
            utterance_id=utterance_id,
            language=language,
            notify=False,
        )
    return utterance_id


def _task_not_started(ran: list[dict]) -> str:
    """Why a `start_task` the reply relied on did not start, else ''."""
    for r in ran:
        if r["skill"] != "start_task":
            continue
        if not r["ok"]:
            return str(r["error"] or "it was refused")
        text = str(r["result"] or "")
        if text.startswith(NOT_STARTED):
            return text[len(NOT_STARTED) :]
    return ""


async def _still_working(
    state: AppState, language: str, *, spoken: bool
) -> str:
    """The companion has been handed over to a task (Dedicated Task Mode): no
    model is asked, it glances up and says so."""
    await state.hub.broadcast(
        "play_gesture",
        {
            "name": "think",
            "clip": "think",
            "loop": False,
            "intensity": gesture_intensity(state),
        },
    )
    await _say(
        state,
        language,
        message(language, "task.busy"),
        provider="task",
        spoken=spoken,
    )
    return message(language, "task.busy")


def _brief(goal: str, limit: int = 500) -> str:
    """What was asked, to be said back when the helper gave no name for it: the
    first sentence (the rest tends to be a list of steps), whole unless it is
    very long, as its end often says the most (where to save it)."""
    goal = " ".join(goal.split())
    goal = re.split(r"(?<=[.!?])\s", goal, maxsplit=1)[0].rstrip(".!?")
    if len(goal) <= limit:
        return goal
    return goal[:limit].rsplit(" ", 1)[0].rstrip(".,;:") + " and more"


async def task_finished(state: AppState, task) -> None:
    """Tells the user how a task ended (a cancelled one needs no telling), by
    voice unless they are in the middle of talking to the companion: the answer
    to what they asked, or that what they wanted done is done, and where any
    file is."""
    if task.status == "cancelled":
        return
    # as it was asked, even if the user has spoken another language since
    language = task.language or state.language.autonomous()
    ended = task.report
    aloud = None
    spoken_text = ""  # the same words with web addresses short enough to hear
    if task.status != "completed":
        text = message(
            language,
            "task.failed",
            error=to_plain_speech(task.error, language),
        )
    else:
        summary = "" if task.summary == "done" else task.summary
        if ended is not None and ended.kind == report.ACTION:
            name = to_plain_speech(ended.name, language).rstrip(".")
            text = message(
                language, "task.finished", ask=name or _brief(task.goal)
            )
        else:
            text = message(
                language,
                "task.done",
                summary=to_plain_speech(summary, language, keep_urls=True),
            ).strip()
            spoken_text = message(
                language,
                "task.done",
                summary=to_plain_speech(summary, language),
            ).strip()
            if spoken_text != text:
                aloud = spoken_text
        if ended is not None and ended.path:
            key = "task.file_offer" if ended.openable else "task.file"
            # a path is for reading, not for hearing
            aloud = f"{spoken_text or text} {message(language, f'{key}_aloud')}"
            text = f"{text} {message(language, key, path=ended.path)}"
            if ended.openable:
                state.file_offer = (ended.path, time.monotonic())
    await _say(
        state,
        language,
        text,
        provider="task",
        spoken=not state.capacity.dialogue_active(),
        aloud=aloud,
    )


def _answer_file_offer(state: AppState, text: str) -> str | None:
    """The key of what to say if this message answers "should I open it?",
    having opened the file on a yes. Any message ends the offer."""
    offer, state.file_offer = state.file_offer, None
    if offer is None or state.approvals.pending():
        state.file_offer = offer  # a permission question's answer comes first
        return None
    path, asked_at = offer
    wanted = report.read_yes_no(text)
    if wanted is None or time.monotonic() - asked_at > report.OFFER_S:
        return None
    if not wanted:
        return "task.not_opened"
    return "task.opening" if report.open_file(path) else "task.open_failed"


async def task_notice(state: AppState, key: str, values: dict) -> None:
    """A word about a task that is under way (a plan's milestone, how long it
    will take), spoken unless the user is in the middle of talking."""
    language = state.language.autonomous()
    shown = {
        k: to_plain_speech(v, language) if isinstance(v, str) else v
        for k, v in values.items()
    }
    await _say(
        state,
        language,
        message(language, key, **shown),
        provider="task",
        spoken=not state.capacity.dialogue_active(),
    )


async def say_to_user(state: AppState, text: str, *, aloud: bool) -> None:
    """A line the companion starts on its own, to ask the user for something
    (brain/idle/). Shown like any reply, and spoken unless the user is
    already in the middle of talking or `aloud` is off."""
    await _say(
        state,
        state.language.autonomous(),
        text,
        provider="idle",
        spoken=aloud and not state.capacity.dialogue_active(),
    )


async def say_about_permissions(
    state: AppState,
    language: str,
    reply: permission_chat.Reply,
    *,
    spoken: bool = True,
) -> str:
    key, values = reply
    return await _say(
        state,
        language,
        message(language, key, **values),
        provider="permissions",
        spoken=spoken,
    )


async def _speak(
    state: AppState,
    text: str,
    *,
    utterance_id: str | None = None,
    language: str | None = None,
    notify: bool = True,
) -> None:
    """Speaks a reply one sentence at a time. Each sentence is its own TTS
    request, lip-sync pass, and `speech` envelope (`chunk_seq`, `final`), sent
    as soon as it is ready -- so the first sentence plays while the next is
    still synthesizing, and no single request has to fit a whole reply inside
    a remote engine's timeout.

    Synthesis is strictly sequential (one engine, one GPU), but each
    sentence's lip-sync runs in the background while the *next* sentence
    synthesizes, and envelopes are broadcast in order as each lip-sync
    finishes. Doing lip-sync inline (as an earlier version did) added its
    full duration to every sentence's latency and left audible gaps."""
    utterance_id = utterance_id or f"utt_{int(time.time() * 1000)}"
    profile = state.language.profile
    chunks: list[tuple[str, str | None]]
    reply_language = language  # the dominant language: drives bubble direction
    if state.tts_pool.is_empty:
        # No engine at all (e.g. Piper missing and no remote configured):
        # synthesize() below will fail every chunk and the per-chunk handler
        # already broadcasts text-only -- same as a mid-utterance synthesis
        # failure. Speaking nothing must not mean showing nothing.
        chunks = [(sentence, language) for sentence in split_sentences(text)]
    elif language is None:
        chunks = [(sentence, None) for sentence in split_sentences(text)]
    else:
        # One language per reply unless the character code-switches (ADR 2.6.1);
        # then each language span is its own chunk, spoken with its own routing.
        spans = _reply_spans(state, text, language)
        reply_language = dominant_language(spans, language)
        chunks = []
        for span_text, span_language in spans:
            if span_language != language:
                try:
                    state.tts_pool.plan(
                        span_language,
                        home_language=profile.home,
                        accented=profile.accented(span_language),
                    )
                except SpeechUnavailable:
                    # Nearest speakable language: the turn's own.
                    logger.info(
                        "no voice for %r span; speaking it in %r",
                        span_language,
                        language,
                    )
                    span_language = language
            chunks += [(s_, span_language) for s_ in split_sentences(span_text)]
        try:
            plan = state.tts_pool.plan(
                language,
                home_language=profile.home,
                accented=profile.accented(language),
            )
        except SpeechUnavailable:
            # Shown and stored already; mispronounced speech presented as
            # correct is worse than none, so there is no wrong-language fallback.
            logger.warning(
                "no voice for language %r; reply not spoken", language
            )
            if notify:
                await _announce_language(
                    state, language, "lang.no_voice", spoken=False
                )
            return
        # Only the no-native-engine fallback is announced; an accent the
        # character has by fluency is just the character.
        if plan.mode == "accented" and plan.reason == "fallback" and notify:
            await _announce_language(
                state, language, "lang.accented", spoken=True
            )
    sentences = [c[0] for c in chunks]
    delivery = pick_delivery(
        state.store.get_traits(), state.store.get_mood(), _is_long_or_code(text)
    )
    has_face = state.evolution.current_has_face()
    # Chosen once per utterance (never mid-sentence); a failure here must not
    # stop speech -- the pool just uses each engine's own default voice.
    remote_params = None
    try:
        # A personality that brings its own voice keeps it (ADR_PERSONALITY_PROFILES 2.6).
        selection = (
            None
            if state.personalities.owns_voice
            else state.voice_selector.select()
        )
        if selection is not None:
            remote_params = {selection.instance: {"seed": selection.seed}}
    except Exception:
        logger.exception(
            "voice selection failed for utterance %r; using default voice",
            utterance_id,
        )

    async def lipsync(
        wav_path: Path,
        sentence: str,
        chunk_seq: int,
        chunk_language: str | None,
    ) -> list:
        # Lipsync is a separate failure domain from synthesis: rhubarb being
        # unavailable (or erroring on this particular clip) must not throw away
        # perfectly good audio that already exists on disk -- degrade to no
        # visemes (a static mouth) rather than skipping the whole broadcast.
        try:
            return await extract_visemes_if_needed(
                state.lipsync,
                wav_path,
                has_face=has_face,
                dialog_text=sentence,
                language=chunk_language,
            )
        except Exception:
            logger.exception(
                "lipsync failed for utterance %r chunk %d; broadcasting with no visemes",
                utterance_id,
                chunk_seq,
            )
            return []

    async def broadcast_when_ready(
        chunk_seq: int,
        sentence: str,
        wav_path: Path,
        lip_task: asyncio.Task,
        previous: asyncio.Task | None,
        chunk_language: str | None,
    ) -> None:
        visemes = await lip_task
        if previous is not None:
            await previous  # keep chunks in order even if a later lip-sync finishes first
        # After lip-sync (rhubarb reads the mono original). Audio that stays
        # mono still plays, so a failure here must not drop the chunk.
        try:
            await asyncio.to_thread(ensure_stereo_wav, wav_path)
        except Exception:
            logger.exception(
                "stereo conversion failed for utterance %r chunk %d; sending as-is",
                utterance_id,
                chunk_seq,
            )
        state.capacity.speech_started(utterance_id)
        await state.tasks.refresh_presence()
        await state.hub.broadcast(
            "speech",
            {
                "utterance_id": utterance_id,
                "chunk_seq": chunk_seq,
                "final": chunk_seq == len(sentences) - 1,
                "wav_path": str(wav_path),
                "audio_url": f"/audio/{utterance_id}_{chunk_seq}.wav",
                "text": sentence,
                "language": chunk_language,
                "reply_language": reply_language,
                "reply_rtl": is_rtl(reply_language),
                "delivery": delivery,
                "visemes": [
                    {
                        "start_s": v.start_s,
                        "end_s": v.end_s,
                        "shape_key": v.shape_key,
                    }
                    for v in visemes
                ],
            },
        )

    previous: asyncio.Task | None = None
    for chunk_seq, (sentence, chunk_language) in enumerate(chunks):
        # Before the try: the lines after it use the path even when synthesis failed.
        wav_path = (
            state.settings.voice_cache_dir / f"{utterance_id}_{chunk_seq}.wav"
        )
        try:
            started = time.monotonic()
            backend = await state.tts_pool.synthesize(
                sentence,
                wav_path,
                remote_params=remote_params,
                language=chunk_language,
                home_language=profile.home,
                accented=bool(
                    chunk_language and profile.accented(chunk_language)
                ),
            )
            seed = (remote_params or {}).get(backend, {}).get("seed")
            emit(
                "speech.chunk",
                {
                    "utterance_id": utterance_id,
                    "seq": chunk_seq + 1,
                    "total": len(sentences),
                    "backend": backend,
                    "seed": seed,
                    "synth_s": round(time.monotonic() - started, 2),
                    "chars": len(sentence),
                },
            )
            logger.info(
                "speech %s chunk %d/%d: backend=%s seed=%s synth=%.1fs chars=%d",
                utterance_id,
                chunk_seq + 1,
                len(sentences),
                backend,
                seed,
                time.monotonic() - started,
                len(sentence),
            )
            if backend == "local" and state.tts_pool.has_remote:
                logger.warning(
                    "voice fallback: speech %s chunk %d/%d was spoken by local Piper, not the remote voice",
                    utterance_id,
                    chunk_seq + 1,
                    len(sentences),
                )
        except Exception:
            # A voice-pipeline failure must never take down chat itself, nor
            # leave the overlay's own bubble silent. chat_response (emitted
            # earlier) only ever reaches the Admin app's activity feed --
            # "nothing in the brain reads events back" by brain/events.py's
            # own design -- so without also reaching the overlay here, this
            # reply never showed up on screen at all, not even as text.
            # Falls through to the same lip_task/broadcast_when_ready() every
            # successful chunk goes through, pointing at a wav_path that was
            # never written: the overlay's own skipUnplayableChunk()
            # (Main.qml) already exists for exactly this -- "a missing or
            # broken audio file never starts, so it never stops either" --
            # shows the bubble, plays nothing, and advances to the next
            # chunk on its own. lipsync() and broadcast_when_ready() below
            # each already tolerate a missing wav_path themselves (a failed
            # rhubarb run / wave.open() raises, both are caught locally),
            # so nothing more is needed here than not skipping them.
            logger.exception(
                "TTS synthesis failed for utterance %r chunk %d; sending as text-only (no audio)",
                utterance_id,
                chunk_seq,
            )

        lip_task = asyncio.create_task(
            lipsync(wav_path, sentence, chunk_seq, chunk_language)
        )
        previous = asyncio.create_task(
            broadcast_when_ready(
                chunk_seq,
                sentence,
                wav_path,
                lip_task,
                previous,
                chunk_language,
            )
        )

    if previous is not None:
        try:
            await previous
        except Exception:
            logger.exception(
                "broadcasting speech for utterance %r failed", utterance_id
            )


# How much recent chat the model sees each turn: 6 exchanges is enough to
# follow a thread ("yes, that one") without bloating the prompt of a small
# local model; a gap longer than an hour starts a fresh conversation.
CONVERSATION_HISTORY_MESSAGES = 12
CONVERSATION_HISTORY_MAX_AGE_S = 3600.0


async def _handle_chat_text(
    state: AppState,
    text: str,
    *,
    speak: bool = True,
    heard: tuple[str | None, float | None] | None = None,
) -> str:
    """Shared by POST /chat and any client->daemon text (typed
    user_text_input, or a finalized audio_stream_end transcription --
    OverlayHub's on_user_text_input callback doesn't distinguish the two,
    deliberately: whether the user typed or spoke, it's the same event)."""
    store = state.store
    state.note_activity()
    begin_turn()
    # `heard` is a recognizer's own (language, confidence) for spoken input.
    language = state.language.resolve(text, heard or (None, None))
    emit("turn.start", {"text": text, "speak": speak, "language": language})
    if reply := permission_chat.reply_to(state, text, spoken=heard is not None):
        store.log_interaction(
            "user", text, language=_message_language(state, text, language)
        )
        return await say_about_permissions(state, language, reply, spoken=speak)
    if key := _answer_file_offer(state, text):
        store.log_interaction(
            "user", text, language=_message_language(state, text, language)
        )
        reply = message(language, key)
        await _say(state, language, reply, provider="task", spoken=speak)
        return reply
    stt = state.settings.voice.stt
    if (
        heard is not None
        and primary_language(language) != "en"
        and stt.active_backend == "local"
        and stt.local.model_size.endswith(".en")
    ):
        # An English-only recognizer cannot have understood this; say so once.
        await _announce_language(
            state, language, "stt.english_only", spoken=True
        )
    set_request(text, spoken=heard is not None)
    state.language.note_user_gender(text)
    skills_block = (
        state.skills.prompt_block() if state.settings.skills.enabled else ""
    )
    if (
        skills_block
        and state.settings.agents.enabled
        and (hint := state.skill_catalog.hint())
    ):
        skills_block = f"{skills_block}\n{hint}"
    repeat_note = ""
    if (
        skills_block
        and state.settings.agents.enabled
        and state.skills.get("start_task")
    ):
        skills_block = f"{skills_block}\n{state.tasks.state_line()}"
        repeat_note = state.tasks.repeat_note()
    system_prompt = build_system_prompt(
        agent_name=store.get_identity_name(),
        persona=store.get_persona(),
        standing_notes=_standing_notes(store, text),
        traits=store.get_traits(),
        mood=store.get_mood(),
        memory_notes=[
            n.note
            for n in rank_memory_notes(
                state.personalities.memory_candidates(limit=20), text
            )[:10]
        ],
        look_summary=state.evolution.look_context(),
        skills_block=skills_block,
        language=language,
        language_notes=state.language.prompt_notes(language, text),
    )
    emit("turn.prompt", {"system_prompt": system_prompt})
    history = store.recent_conversation(
        CONVERSATION_HISTORY_MESSAGES, CONVERSATION_HISTORY_MAX_AGE_S
    )
    store.log_interaction(
        "user", text, language=_message_language(state, text, language)
    )
    reply_format = (
        ReplyFormat(FORMAT_REMINDER, REPAIR_PROMPT, is_structured)
        if skills_block
        else None
    )
    # Past replies are stored as dialogue plus the actions they took. With a
    # structured reply format, show them in the shape the model is asked to
    # produce -- including what was done -- so it neither drifts to plain text
    # nor learns that a reply promising work can leave "do" empty.
    history = [
        (
            {
                "role": m["role"],
                "content": json.dumps(
                    {"say": m["content"], "do": m.get("do", [])}
                ),
            }
            if reply_format and m["role"] == "assistant"
            else {"role": m["role"], "content": m["content"]}
        )
        for m in history
    ]
    try:
        turn = await state.capacity.acquire(COMPANION, f"turn_{time.time_ns()}")
    except DedicatedModeActive:
        if is_stop_request(text):
            state.capacity.cancel_dedicated()
            reply = message(language, "task.stopped")
            await _say(state, language, reply, provider="task", spoken=speak)
            return reply
        return await _still_working(state, language, spoken=speak)
    try:
        result = await state.router.handle(
            text,
            system_prompt=system_prompt,
            history=history,
            reply_format=reply_format,
            user_note="\n".join(
                note
                for note in (
                    repeat_note,
                    state.language.reply_reminder(language, text),
                )
                if note
            ),
        )
    finally:
        state.capacity.release(turn)
    # What the model actually returned, before it is parsed and cleaned for
    # speech -- kept (event + database) so the status page can show what the
    # cleanup changed.
    raw_text = result.text
    emit("reply.raw", {"text": raw_text, "provider": result.source})
    actions: list[SkillCall] = []
    forced_look = False
    if state.settings.skills.enabled and not result.source.startswith("tool:"):
        # The model answers {"say": ..., "do": [...]}: only "say" is dialogue.
        # A reply that isn't in that shape is treated whole as dialogue, with no actions.
        parsed = parse_reply(result.text)
        emit(
            "reply.parsed",
            {
                "structured": parsed.structured,
                "say": parsed.say,
                "actions": [
                    {"skill": a.skill, "args": a.args} for a in parsed.actions
                ],
                "raw": None if parsed.structured else result.text,
            },
        )
        result.text, actions = parsed.say, parsed.actions
        # A model that says "okay, changing" without the action is not left to forget it: a message
        # that is only a request to become an installed model (the user's own words, never the
        # model's) makes the change itself.
        # What it said instead (that it has no such model, for one: it is not told which are installed)
        # is replaced by the answer of the change itself.
        # Or one that sent the action but made its own request of it ("knight, palette #4A90D9/...") when
        # the user only asked for a rebuild or for a model: the request is the user's words, as it would
        # have been had the model not sent it. (The designer's request was declined for an imported look.)
        if state.evolution.is_direct_look_request(text):
            actions = [
                (
                    SkillCall("change_look", {"request": text})
                    if a.skill == "change_look"
                    and not state.evolution.is_direct_look_request(
                        str(a.args.get("request", ""))
                    )
                    else a
                )
                for a in actions
            ]
        # Same for a plain request to talk in (or stop pinning) a language.
        requested_language = detect_language_request(text)
        if requested_language is not None and not any(
            a.skill in ("set_language", "auto_language") for a in actions
        ):
            actions = [
                *actions,
                (
                    SkillCall("auto_language", {})
                    if requested_language == "auto"
                    else SkillCall("set_language", {"code": requested_language})
                ),
            ]
        # And for a transcript of a file the user named: their path is the one used.
        if audio_path := requested_path(text):
            actions = [
                SkillCall("transcribe_audio", {"path": audio_path}),
                *(a for a in actions if a.skill != "transcribe_audio"),
            ]
        if not any(a.skill == "change_look" for a in actions):
            if state.evolution.is_direct_look_request(text):
                actions = [
                    *actions,
                    SkillCall("change_look", {"request": text}),
                ]
                forced_look = True
            elif promised := state.evolution.promised_look_change(
                text, parsed.say
            ):
                # It said it is switching to a model the user named, and did not send the action:
                # its own words are kept, the change is the thing it left out.
                actions = [
                    *actions,
                    SkillCall("change_look", {"request": promised}),
                ]
    # The companion speaks this aloud: strip any Markdown/emoji the model used anyway.
    result.text = to_plain_speech(result.text, language) if result.text else ""
    if actions:
        ran = await state.skills.run_all(actions, state)
        refused = _task_not_started(ran)
        if refused:
            # the reply promised a task that did not start: say so instead
            result.text = message(language, "task.not_started", error=refused)
        if (
            forced_look
            and ran
            and ran[-1]["ok"]
            and isinstance(ran[-1]["result"], str)
        ):
            result.text = to_plain_speech(ran[-1]["result"], language)
    if not result.text:
        _start_after_reply(state, language)
        emit(
            "turn.reply",
            {
                "text": "",
                "provider": result.source,
                "escalated": result.escalated,
                "reason": result.reason,
            },
        )
        return f"utt_{int(time.time() * 1000)}"
    # Memory, the stored record and right-to-left layout use the dominant
    # language of a mixed reply (ADR 2.6.1).
    reply_language = dominant_language(
        _reply_spans(state, result.text, language), language
    )
    store.log_interaction(
        "assistant",
        result.text,
        provider=result.source,
        escalated=result.escalated,
        raw_text=raw_text,
        language=reply_language,
        actions=[{"skill": a.skill, "args": a.args} for a in actions],
    )
    emit(
        "turn.reply",
        {
            "text": result.text,
            "provider": result.source,
            "escalated": result.escalated,
            "reason": result.reason,
        },
    )

    utterance_id = f"utt_{int(time.time() * 1000)}"
    await state.hub.broadcast(
        "chat_response",
        {
            "utterance_id": utterance_id,
            "text": result.text,
            "provider": result.source,
            "escalated": result.escalated,
            "rationale": result.reason or "",
            "language": reply_language,
        },
    )
    try:
        if speak:
            await _speak(
                state,
                result.text,
                utterance_id=utterance_id,
                language=language,
            )
    finally:
        _start_after_reply(state, language)
    return utterance_id


# A transcript up to this long is read out; a longer one is only announced.
_MAX_SPOKEN_TRANSCRIPT = 400
# How much of a transcript goes into the conversation; the file has all of it.
_MAX_SHOWN_TRANSCRIPT = 1500


def _start_after_reply(state: AppState, language: str) -> None:
    """Starts the jobs this turn's skills queued, now that its reply is out."""
    jobs, state.after_reply = state.after_reply, []
    for _kind, name, audio in jobs:
        task = asyncio.create_task(
            _report_transcript(state, language, name, audio)
        )
        state.background_tasks.append(task)
        task.add_done_callback(state.background_tasks.remove)


async def _report_transcript(
    state: AppState, language: str, name: str, audio: Path | None
) -> None:
    """Transcribes `audio` and tells the user how it went."""
    spoken = None
    if audio is None:
        shown = message(language, "transcribe.missing", file=name)
    else:
        try:
            text, saved = await transcribe_file(
                state.streaming_stt.coordinator, audio
            )
        except Exception as exc:
            logger.exception("transcribing %s failed", audio)
            emit("transcribe.failed", {"file": audio.name, "error": str(exc)})
            shown = message(language, "transcribe.failed", file=audio.name)
        else:
            if not text:
                shown = message(language, "transcribe.empty", file=audio.name)
            else:
                emit(
                    "transcribe.done",
                    {"file": str(audio), "saved": saved and str(saved)},
                )
                summary = message(
                    language,
                    "transcribe.saved" if saved else "transcribe.unsaved",
                    file=audio.name,
                    saved=saved.name if saved else "",
                )
                excerpt = text
                if len(text) > _MAX_SHOWN_TRANSCRIPT:
                    excerpt = text[:_MAX_SHOWN_TRANSCRIPT].rstrip() + "…"
                shown = message(
                    language,
                    "transcribe.heading",
                    file=audio.name,
                    text=excerpt,
                )
                if len(text) > _MAX_SPOKEN_TRANSCRIPT:
                    spoken = summary
                if spoken or saved is None:
                    shown = f"{summary} {shown}"
    state.store.log_interaction(
        "assistant", shown, provider="transcribe", language=language
    )
    utterance_id = f"utt_{int(time.time() * 1000)}"
    await state.hub.broadcast(
        "chat_response",
        {
            "utterance_id": utterance_id,
            "text": shown,
            "provider": "transcribe",
            "escalated": False,
            "rationale": "",
            "language": language,
        },
    )
    await _speak(
        state,
        spoken or shown,
        utterance_id=utterance_id,
        language=language,
        notify=False,
    )


async def _handle_presence_update(
    state: AppState, window: WindowState | None, screens: list[ScreenInfo]
) -> None:
    avatar_size = (
        state.settings.presence.avatar_width_px,
        state.settings.presence.avatar_height_px,
    )
    if (
        window is not None
        and state.last_placement is not None
        and is_own_window(window, state.last_placement, avatar_size)
    ):
        # The sensing adapter reported the overlay's own window (e.g. while the
        # input bar has focus). Treating it as a user window would make the
        # avatar flee its own corner and flap between corners forever.
        return
    state.last_presence = (window, screens)
    await _broadcast_set_position(state, window, screens)


async def _broadcast_set_position(
    state: AppState, window: WindowState | None, screens: list[ScreenInfo]
) -> None:
    if not screens:
        logger.info("placement skipped: no screens reported")
        return
    avatar_size = (
        state.settings.presence.avatar_width_px,
        state.settings.presence.avatar_height_px,
    )
    placement = choose_position(
        window,
        screens,
        avatar_size,
        margin=state.settings.presence.margin_px,
        display_affinity=state.settings.presence.display_affinity,
    )
    logger.info(
        "placement computed: hidden=%s pos=(%s,%s) screen=%s -- %d screen(s) %s, window=%s",
        placement.hidden,
        placement.x,
        placement.y,
        placement.screen_name,
        len(screens),
        [(s.name, s.rect) for s in screens],
        (
            None
            if window is None
            else f"{window.screen_name!r} fullscreen={window.fullscreen} rect={window.rect}"
        ),
    )
    state.last_placement = placement
    emit(
        "presence.placement",
        {
            "x": placement.x,
            "y": placement.y,
            "screen": placement.screen_name,
            "hidden": placement.hidden,
            "window": (
                None
                if window is None
                else {
                    "w": window.rect.w,
                    "h": window.rect.h,
                    "fullscreen": window.fullscreen,
                    "screen": window.screen_name,
                }
            ),
        },
    )
    await state.hub.broadcast(
        "set_position",
        {
            "x": placement.x,
            "y": placement.y,
            "screen_name": placement.screen_name,
            "duration_ms": 900,  # same-screen slide; a monitor change is a cross-screen run in the overlay
            "hidden": placement.hidden,
        },
    )


async def _broadcast_hot_reload(state: AppState) -> None:
    manifest = load_manifest(state.settings.deploy_dir)
    manifest_payload = (
        project_manifest(manifest, include_look_spec_and_warnings=False)
        if manifest is not None
        else {"current_version": 0, "versions": []}
    )
    current_entry = manifest.current() if manifest is not None else None
    glb_url = (
        f"/assets/{current_entry.glb_filename}"
        if current_entry is not None
        else ""
    )
    await state.hub.broadcast(
        "hot_reload_asset", {"manifest": manifest_payload, "glb_url": glb_url}
    )


async def _handle_appearance_progress(state: AppState, payload: dict) -> None:
    """Pushes redesign progress to the overlay's status pill. A freshly
    published look is also hot-reloaded here -- nothing else broadcasts it
    outside the staged-reveal path. Autonomous (reflection-driven) redesigns
    stay invisible until they land: no pill for a change nobody asked for."""
    stage = payload["stage"]
    if stage == "done":
        await _broadcast_hot_reload(state)
        # What the active personality now wears is part of what is saved for it.
        await asyncio.to_thread(state.personalities.snapshot, "look")
    if payload["source"] == "autonomous" and stage != "done":
        return
    await state.hub.broadcast("appearance_progress", payload)


async def _handle_presence_transition(
    state: AppState, old_state: PresenceState, new_state: PresenceState
) -> None:
    returned = (
        old_state == PresenceState.AWAY and new_state == PresenceState.ACTIVE
    )
    # Pocket goes cold while the machine is away and its first request then
    # timed out (the greeting fell back to Piper). Warm it in parallel with the
    # transition work below; the greeting waits for it.
    warm_task = (
        asyncio.create_task(
            state.tts_pool.warm_up(
                state.settings.voice_cache_dir / "_warmup.wav"
            )
        )
        if returned
        and state.settings.presence.greet_on_return
        and state.tts_pool.has_remote
        else None
    )
    if (
        new_state == PresenceState.ACTIVE
        and state.settings.idle.require_user_away
    ):
        state.note_activity()
    had_staged = state.store.get_agent_state("staged_version") is not None
    await state.evolution.on_presence_transition(old_state, new_state)
    still_staged = state.store.get_agent_state("staged_version") is not None

    revealed = (
        had_staged and not still_staged and new_state == PresenceState.ACTIVE
    )
    if revealed:
        # A staged build was just revealed by the call above; reuse the
        # normal speech pipeline to deliver a verbal reveal greeting
        # rather than a separate one-off mechanism.
        await _broadcast_hot_reload(state)

    greeting = _return_greeting(state, revealed=revealed) if returned else None
    emit(
        "presence.transition",
        {
            "from": old_state.value,
            "to": new_state.value,
            "greeted": greeting is not None,
            "revealed": revealed,
        },
    )
    if greeting is None:
        return
    # The character writes its own greeting (the fixed line is the fallback), while the
    # overlay is awaited. A just-revealed look keeps its show-off line: that is news.
    writer = (
        None
        if revealed
        else asyncio.create_task(_write_return_greeting(state, greeting))
    )
    # A broadcast reaches only whoever is connected right now, and on a wake
    # from suspend the overlay can reconnect a moment after the brain notices
    # the return. Wait briefly; failing that, hold the greeting for the next
    # connection instead of speaking to nobody.
    connected = await _wait_for_overlay(state, _GREETING_CLIENT_WAIT_S)
    if writer is not None:
        greeting = await writer
    if not connected:
        state.pending_greeting = (greeting, time.time())
        logger.info(
            "no overlay connected after %.0fs; greeting held until one connects",
            _GREETING_CLIENT_WAIT_S,
        )
        return
    if warm_task is not None:
        await warm_task
    await _deliver_greeting(state, greeting)


# How long a return greeting waits for the overlay to (re)connect, and how long
# a held one stays worth saying once it does.
_GREETING_CLIENT_WAIT_S = 10.0
_GREETING_STALE_S = 300.0


async def _wait_for_overlay(state: AppState, timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while not state.hub.connected_client_ids:
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(0.25)
    return True


def _deliver_pending_greeting(state: AppState) -> asyncio.Task | None:
    pending, state.pending_greeting = state.pending_greeting, None
    if pending is None:
        return None
    greeting, created_at = pending
    if time.time() - created_at > _GREETING_STALE_S:
        return None

    async def _run() -> None:
        # Pocket may have gone cold again while the greeting was held.
        if state.tts_pool.has_remote:
            await state.tts_pool.warm_up(
                state.settings.voice_cache_dir / "_warmup.wav"
            )
        await _deliver_greeting(state, greeting)

    task = asyncio.create_task(_run())
    state.background_tasks.append(task)
    task.add_done_callback(
        lambda t: (
            state.background_tasks.remove(t)
            if t in state.background_tasks
            else None
        )
    )
    return task


async def _deliver_greeting(state: AppState, greeting: str) -> None:
    # Stamped on delivery, so a greeting nobody received does not use up the cooldown.
    state.store.set_agent_state("last_greeting_timestamp", str(time.time()))
    state.store.set_agent_state(
        "recent_greetings",
        json.dumps([*_recent_greetings(state), greeting][-_RECENT_GREETINGS:]),
    )
    # Same delivery as a model reply: stored in the conversation (so chat and
    # the model's history see it) and sent as chat_response before the voice.
    language = state.language.autonomous()
    state.store.log_interaction(
        "assistant",
        greeting,
        provider="presence",
        escalated=False,
        language=language,
    )
    utterance_id = f"utt_{int(time.time() * 1000)}"
    await state.hub.broadcast(
        "chat_response",
        {
            "utterance_id": utterance_id,
            "text": greeting,
            "provider": "presence",
            "escalated": False,
            "rationale": "",
            "language": language,
        },
    )
    await state.hub.broadcast(
        "play_gesture",
        {
            "name": "greet",
            "clip": "greet",
            "loop": False,
            "intensity": gesture_intensity(state),
        },
    )
    await _speak(state, greeting, utterance_id=utterance_id, language=language)


def _return_greeting(state: AppState, *, revealed: bool) -> str | None:
    """Text to greet the user with on returning from User_Away, or None when
    greeting is disabled or still inside the cooldown. A just-revealed look
    always gets its show-off line (it is news, not a pleasantry), but still
    counts toward the cooldown."""
    cfg = state.settings.presence
    if not cfg.greet_on_return:
        return None
    last_raw = state.store.get_agent_state("last_greeting_timestamp")
    if (
        not revealed
        and last_raw is not None
        and time.time() - float(last_raw) < cfg.greet_cooldown_s
    ):
        return None
    language = state.language.autonomous()
    if revealed:
        return message(language, "greet.reveal")
    hour = time.localtime().tm_hour
    part = "morning" if hour < 12 else "afternoon" if hour < 18 else "evening"
    key = random.choice(
        ["greet.return.welcome", "greet.return.hey", "greet.return.ready"]
    )
    return message(language, key, part=part)


# How many earlier return greetings the character is shown so it does not repeat them, and how
# long it may take to write one before the fixed line is used instead.
_RECENT_GREETINGS = 6
_GREETING_WRITE_TIMEOUT_S = 15.0
_MAX_GREETING_CHARS = 300


def _recent_greetings(state: AppState) -> list[str]:
    try:
        value = json.loads(
            state.store.get_agent_state("recent_greetings") or "[]"
        )
    except ValueError:
        return []
    return [g for g in value if isinstance(g, str)][-_RECENT_GREETINGS:]


def _standing_notes(store, turn: str = "") -> list[str]:
    """The pinned notes for one prompt: the few most relevant to the user's message (newest
    first among equals, and with no message simply the newest)."""
    return [
        n.note
        for n in rank_memory_notes(store.pinned_memory_notes(), turn)[
            :MAX_STANDING_IN_PROMPT
        ]
    ]


async def _model_greeting(state: AppState, instruction: str) -> str | None:
    """One short greeting written by the model with the character's own system prompt (its
    persona, traits, mood, look and memories), or None if it cannot be had. Never raises.
    """
    if state.local_pool.is_empty:
        return None
    try:
        system_prompt = build_system_prompt(
            agent_name=state.store.get_identity_name(),
            persona=state.store.get_persona(),
            standing_notes=_standing_notes(state.store),
            traits=state.store.get_traits(),
            mood=state.store.get_mood(),
            memory_notes=[
                n.note for n in state.personalities.memory_candidates(10)
            ],
            look_summary=state.evolution.look_context(),
            language=state.language.autonomous(),
        )
        with llm_purpose("greet"):
            _, raw = await asyncio.wait_for(
                state.local_pool.chat(
                    [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": instruction},
                    ],
                    max_tokens=120,
                ),
                _GREETING_WRITE_TIMEOUT_S,
            )
        text = to_plain_speech(raw).strip()
    except Exception:
        logger.warning("model-written greeting failed", exc_info=True)
        return None
    return text if text and len(text) <= _MAX_GREETING_CHARS else None


async def _write_return_greeting(state: AppState, fallback: str) -> str:
    """The greeting for the user coming back: written by the character, told the time of day
    and what it said the last few times so it does not repeat itself; `fallback` (the fixed
    line) if the model cannot."""
    hour = time.localtime().tm_hour
    part = "morning" if hour < 12 else "afternoon" if hour < 18 else "evening"
    earlier = _recent_greetings(state)
    instruction = (
        f"(The user has just come back to the computer. It is the {part}. Greet them in one "
        "short sentence, in character, in your own words.)"
    )
    if earlier:
        instruction += (
            " Do not repeat, or closely echo, anything you said on earlier returns: "
            + " | ".join(f'"{g}"' for g in earlier)
        )
    return await _model_greeting(state, instruction) or fallback


async def _greet_personality(state: AppState, profile) -> None:
    """The first words of a freshly loaded personality, in its own voice: written by the model
    with the prompt of the new character (built after the load committed, so the new traits,
    name and notes apply), or a plain line if the model is not available."""
    language = state.language.autonomous()
    greeting = await _model_greeting(
        state,
        "(You have just been loaded as this character. Greet the user in one short sentence, in character.)",
    )
    if greeting is None:
        greeting = message(
            language, "personality.loaded", name=state.store.get_identity_name()
        )
    await _deliver_greeting(state, greeting)
