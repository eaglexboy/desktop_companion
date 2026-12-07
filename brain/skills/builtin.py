"""The skills that ship with the companion. Each wraps something the brain
already does; none can reach beyond that (no shell, and no files except an
audio file to transcribe and the transcript saved beside it)."""

from __future__ import annotations

from typing import Any

from brain.agents.request import current_request
from brain.language import language_name, mentions_gender
from brain.personality import pins
from brain.skills.registry import Param, Skill, SkillRegistry
from brain.skills.transcribe import resolve_audio

GESTURES = (
    "greet",
    "agree",
    "disagree",
    "celebrate",
    "shrug",
    "angry",
    "hip_thrust",
)


def gesture_intensity(state: Any) -> float:
    """How animated a gesture should be, 0 (subdued) to 1 (eager): 0.5 at its resting mood, more
    when the companion is happy and energetic, less when it is low or stressed. The overlay plays
    the matching variant of a clip (a smaller or a bigger greeting wave)."""
    try:
        mood = state.store.get_mood()
        lift = (
            0.6 * (mood.get("valence", 50.0) - 50.0)
            + 0.4 * (mood.get("energy", 50.0) - 50.0)
            - 0.3 * (mood.get("stress", 50.0) - 50.0)
        )
    except (
        Exception
    ):  # noqa: BLE001 - a cosmetic hint; any failure reading the mood means the resting value
        return 0.5
    return max(0.0, min(1.0, 0.5 + lift / 100.0))


async def _gesture(args: dict[str, Any], state: Any) -> str:
    name = args["name"]
    # `name` is what the overlay reads; `clip` is the documented protocol field.
    await state.hub.broadcast(
        "play_gesture",
        {
            "name": name,
            "clip": name,
            "loop": False,
            "intensity": gesture_intensity(state),
        },
    )
    return f"played {name}"


async def _remember(args: dict[str, Any], state: Any) -> str:
    # A note that changes a standing preference rewrites it instead of piling up beside it.
    return await pins.remember(
        state.store,
        state.local_pool,
        args["note"],
        always=args.get("always") == "yes",
    )


async def _change_look(args: dict[str, Any], state: Any) -> str:
    return await state.evolution.change_appearance(args["request"])


async def _revert_look(args: dict[str, Any], state: Any) -> str:
    version = str(args.get("version", "")).strip()
    return await state.evolution.revert_appearance(
        f"version {version}" if version.isdigit() else ""
    )


async def _unlock_look(_args: dict[str, Any], state: Any) -> str:
    return await state.evolution.unlock_appearance()


async def _set_language(args: dict[str, Any], state: Any) -> str:
    code = str(args["code"]).strip()
    try:
        tag = state.language.set_pin(code)
    except ValueError:
        return f"unknown language {code!r}"
    if tag is None:
        return "language set to auto: follow the user's language"
    return f"language pinned to {language_name(tag)} ({tag})"


async def _auto_language(_args: dict[str, Any], state: Any) -> str:
    state.language.set_pin(None)
    return "language set to auto: follow the user's language"


async def _get_language(_args: dict[str, Any], state: Any) -> str:
    pin = state.language.pin
    return (
        f"pinned to {language_name(pin)}"
        if pin
        else f"following the user's language, currently {language_name(state.language.autonomous())}"
    )


async def _set_user_gender(args: dict[str, Any], state: Any) -> str:
    # The user's words must at least be about it: a gender is never guessed.
    request = current_request()
    if request is None or not mentions_gender(request.text):
        return "not changed: the user did not say what their gender is"
    value = str(args["gender"]).strip().lower()
    try:
        state.language.set_user_gender(value)
    except ValueError:
        return f"unknown gender {value!r}"
    return f"the user is addressed as {value} from now on"


async def _load_personality(args: dict[str, Any], state: Any) -> str:
    _, text = state.personalities.start_load(str(args["name"]))
    return text


async def _list_personalities(_args: dict[str, Any], state: Any) -> str:
    return state.personalities.describe_for_chat()


async def _save_personality(_args: dict[str, Any], state: Any) -> str:
    import asyncio

    if state.personalities.active_id is None:
        return "I'm not a saved personality yet; ask me to create one first."
    ok = await asyncio.to_thread(state.personalities.snapshot, "tool")
    return "saved" if ok else "I couldn't save myself just now"


async def _create_personality(args: dict[str, Any], state: Any) -> str:
    import asyncio

    from brain.personality.profiles import ProfileError

    try:
        profile = await asyncio.to_thread(
            state.personalities.create_from_current, str(args["name"])
        )
    except ProfileError as exc:
        return str(exc)
    return f"saved myself as the personality {profile.display_name}"


async def _transcribe_audio(args: dict[str, Any], state: Any) -> str:
    name = args["path"]
    audio = resolve_audio(name)
    # Runs after this reply; a file that was not found is reported there too.
    state.after_reply.append(("transcribe", name, audio))
    return f"queued {audio.name}" if audio else f"no audio file {name!r}"


NOT_STARTED = "not started: "


async def _start_task(args: dict[str, Any], state: Any) -> str:
    from brain.agents.manager import TaskRefused
    from brain.agents.request import current_request

    try:
        task = state.tasks.start(args["goal"], request=current_request())
    except TaskRefused as exc:
        return f"{NOT_STARTED}{exc}"
    note = state.tasks.outlook(task)
    return f"started {task.task_id}" + (f" ({note})" if note else "")


def _plan_line(plan: dict) -> str:
    parts = ", ".join(f"{t['goal'][:50]} {t['status']}" for t in plan["tasks"])
    return (
        f"{plan['plan_id']} {plan['status']}: {plan['goal_description'][:80]} - "
        f"{plan['completed_tasks']} of {plan['total_tasks']} tasks done ({parts})"
    )


async def _task_status(args: dict[str, Any], state: Any) -> str:
    if args.get("task"):
        plan_id = state.tasks.plan_id_of(args["task"])
        if plan_id is not None:
            return _plan_line(state.tasks.plan_view(plan_id))
        task = state.tasks.get(args["task"])
        if task is None:
            return f"no task {args['task']!r}"
        shown = [task]
    else:
        shown = state.tasks.recent(5)
    if not shown:
        return "no tasks yet"
    return "; ".join(
        f"{t.task_id} {t.status}: {t.goal[:80]}"
        + (f" -> {t.summary[:120]}" if t.summary else "")
        + (f" ({t.error[:120]})" if t.error else "")
        for t in shown
    )


async def _cancel_task(args: dict[str, Any], state: Any) -> str:
    if args.get("task"):
        ident = args["task"]
        plan_id = state.tasks.plan_id_of(ident)
        done = (
            state.tasks.cancel_plan(plan_id)
            if plan_id is not None
            else state.tasks.cancel(ident)
        )
        stopped = [plan_id or ident] if done else []
    else:
        running = [t.task_id for t in state.tasks.running()]
        state.tasks.cancel_all()
        stopped = running
    return (
        f"cancelled {', '.join(stopped)}" if stopped else "nothing was running"
    )


# How the companion hands a job to a helper that uses the user's installed skills, and keeps track of it.
# They stay available whenever an installed skill is enabled, whatever `[skills] disabled` lists.
DELEGATION = frozenset({"start_task", "task_status", "cancel_task"})


def register_builtin(registry: SkillRegistry) -> None:
    registry.register(
        Skill(
            "start_task",
            "hand a job that needs several steps (using the user's installed skills, running programs, "
            "reading files) to a helper that works on it in the background while you keep talking; "
            "say briefly that you are on it. Only when the user asks for such a job",
            _start_task,
            (
                Param(
                    "goal",
                    "what the user wants done, in their words",
                    max_chars=1000,
                ),
            ),
        )
    )
    registry.register(
        Skill(
            "task_status",
            "check how the background jobs are going, one job or the latest few",
            _task_status,
            (
                Param(
                    "task", "a job id; leave out for the latest", required=False
                ),
            ),
        )
    )
    registry.register(
        Skill(
            "cancel_task",
            "stop a background job, or all of them, when the user says to stop",
            _cancel_task,
            (Param("task", "a job id; leave out to stop all", required=False),),
        )
    )
    registry.register(
        Skill(
            "gesture",
            "do a quick body reaction on screen",
            _gesture,
            (Param("name", "which reaction", enum=GESTURES),),
        )
    )
    registry.register(
        Skill(
            "remember",
            "keep a short note about the user for later conversations. If the user says to ALWAYS "
            "remember something (a standing preference), set always to yes; if they change a "
            "preference you were told to always remember, call this again with the new fact",
            _remember,
            (
                Param("note", "one short fact worth remembering"),
                Param(
                    "always",
                    "yes if the user asked you to always remember it",
                    enum=("yes", "no"),
                    required=False,
                ),
            ),
        )
    )
    registry.register(
        Skill(
            "change_look",
            "redesign your own appearance (takes a minute to build); say what you want to look like. "
            "Declined while you wear an imported model you were asked to keep",
            _change_look,
            (Param("request", "the look the user asked for"),),
        )
    )
    registry.register(
        Skill(
            "revert_look",
            "go back to your previous appearance, or to a numbered look from the status page's Looks tab",
            _revert_look,
            (
                Param(
                    "version",
                    "the look number to go back to; leave out for the previous look",
                    required=False,
                ),
            ),
        )
    )
    registry.register(
        Skill(
            "unlock_look",
            "free yourself to change your look again; use when the user says you may change your look "
            "(you keep an imported model until they do)",
            _unlock_look,
        )
    )
    registry.register(
        Skill(
            "set_language",
            "talk to the user in one language from now on (a language code like es, es-mx, de), "
            'or "auto" to follow whichever language they use; use only when they ask',
            _set_language,
            (Param("code", "language code, or auto"),),
        )
    )
    registry.register(
        Skill(
            "get_language",
            "check which language you are talking in",
            _get_language,
        )
    )
    registry.register(
        Skill(
            "auto_language",
            "stop talking in a fixed language and follow whichever language the user writes in "
            "again; use when they ask you to go back to automatic or to detect their language",
            _auto_language,
        )
    )
    registry.register(
        Skill(
            "set_user_gender",
            "remember the user's own gender (feminine, masculine or neutral) for languages that "
            "need it; use only when the user tells you theirs, never from a name or a guess",
            _set_user_gender,
            (Param("gender", "feminine, masculine or neutral"),),
        )
    )
    registry.register(
        Skill(
            "load_personality",
            "become a saved personality (its look, character, memories and voice); use only when "
            "the user asks to load or switch to one by name. Takes a short while",
            _load_personality,
            (Param("name", "the personality's name"),),
        )
    )
    registry.register(
        Skill(
            "list_personalities",
            "say which personalities are saved and which one you are",
            _list_personalities,
        )
    )
    registry.register(
        Skill(
            "save_personality",
            "save what you have become into the personality you are now",
            _save_personality,
        )
    )
    registry.register(
        Skill(
            "create_personality",
            "save yourself as a new personality under a name, when the user asks you to",
            _create_personality,
            (Param("name", "the name to save it under"),),
        )
    )
    registry.register(
        Skill(
            "transcribe_audio",
            "write down what is said in an audio file on this computer; use when the user asks for "
            "a transcript and gives the file's path. The result follows after your reply, so do not "
            "guess what the audio says",
            _transcribe_audio,
            (Param("path", "the file's full path, copied exactly"),),
        )
    )
