"""The companion on its own (docs/ADR_IDLE_ACTIVITY.md).

While nobody is using it, and only if `[idle] enabled`, the companion starts one
ordinary agent task whose goal is "do whatever you would like". Everything the
agent runtime already does applies: only enabled skills are offered, the
sandbox and the permission checks run as always, and the inference governor
keeps the companion's own turns first. What is different:

  * Nobody is asked anything. A question that would go to the user goes to
    `IdleCompanion.gate`: access the user already allowed (or approved for idle
    use) passes, and anything else is refused and written to the wish list for
    the user to approve for next time. The model never approves anything.
  * Nothing is said or shown: no progress, no completion, no speech. Its own
    notes are kept privately (`IdleStore.thoughts`).
  * It stops the moment the user is back, and keeps to a token budget for
    cloud models (and, if set, for the local one).
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from brain.agents.manager import IdleJob, TaskManager, TaskRefused
from brain.agents.store import COMPLETED, Task
from brain.capacity import BACKGROUND
from brain.config import IdleConfig, Settings
from brain.events import emit
from brain.idle import wording
from brain.idle.home import CompanionHome, home_folder
from brain.idle.store import APPROVED, THINKING, IdleStore, Wish
from brain.idle.suggest import Suggester
from brain.skills.approval import (
    ALLOW_ONCE,
    ALWAYS_ALLOW,
    DENY,
    Answer,
    Question,
)
from brain.skills.permissions import describe

logger = logging.getLogger("deskmate.idle")

LOCAL = "local"
CLOUD = "cloud"
UNLIMITED_TOKENS = 1_000_000_000  # what "no cap" is handed to a task as
MIN_TOKENS = 3_000  # less than this left of a budget: not worth starting
MAX_GOAL = 6000  # what a task's goal may hold (brain/agents/manager.py)

GOAL = (
    "Nobody is using the computer and nobody is waiting for you: this time is yours. Do whatever you would "
    "like with the skills you can find, the way you would, being who you are. {self_line}"
    "Choose ONE thing, do it, and finish; a small thing is fine. If nothing appeals, finish at once and say "
    '"nothing". Work quietly and never try to talk to the user. Some access is refused while the user is away: '
    "if something is refused, do not look for a way around it, choose something else.{approved}{refused}{recent}"
)

# An outcome that blames a refusal says what was true then; the user may have approved it since.
STALE = re.compile(r"refus|denied|not allowed|no permission|declin", re.I)


@dataclass(frozen=True)
class Signals:
    """What the runner may know of the world, so it can be tested without it."""

    quiet_s: Callable[
        [], float
    ]  # since the user last did anything with the companion
    away: Callable[
        [], bool | None
    ]  # the desktop is idle or away; None if it cannot tell
    interacting: Callable[[], bool]
    persona: Callable[[], str]
    backend_for: Callable[
        [str], str
    ]  # "local"|"auto"|"cloud" -> where a request goes


@dataclass(frozen=True)
class Voice:
    """How it reaches the user, for the one question it may ask. Kept apart so
    the runner can be tested without a screen, a voice or a model."""

    say: Callable[[str], Awaitable[None]]  # shows and speaks a line
    ask: Callable[[Question], Awaitable[Answer]]  # the buttons on screen
    skill_enabled: Callable[[str], bool]
    address: Callable[[], str]  # ", Ann", ", sir" or ""
    fixed: Callable[[str, str], str]  # (address, skill name) -> the line
    question: Callable[
        [str, tuple[tuple[str, str], ...]], tuple[str, tuple[str, ...]]
    ]  # (skill id, access) -> on-screen title and lines
    word: Callable[[str, str], Awaitable[str | None]]  # (skill id, address)


def _clip(text: str, n: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 1] + "…"


class IdleCompanion:
    def __init__(
        self,
        store: IdleStore,
        get_settings: Callable[[], Settings],
        tasks: TaskManager,
        signals: Signals,
        record: Callable[..., None] = lambda event, **fields: None,
        clock: Callable[[], float] = time.time,
        voice: Voice | None = None,
        personality: Callable[[], str | None] = lambda: None,
    ) -> None:
        self._voice = voice
        self._personality = (
            personality  # the active personality's id: its own home folder
        )
        self.why = ""  # what the last look found, in words
        self._ask_skip = ""  # why the last look did not ask the user
        self._store = store
        self._settings = get_settings
        self._tasks = tasks
        self._signals = signals
        self._record = record
        self._clock = clock

    def home(self) -> CompanionHome:
        """The companion's own folder (brain/idle/home.py)."""
        settings = self._settings()
        return CompanionHome(
            home_folder(
                settings.storage.workspace_dir,
                settings.idle.home_dir,
                self._personality(),
            ),
            settings.idle.home_max_mb,
        )

    def _note(self, event: str, **fields: object) -> None:
        """Writes it in the audit log and tells the Admin app, which shows
        the section live while something is going on (brain/events.py)."""
        self._record(event, **fields)
        emit(event, fields)

    # --- the questions nobody is there to answer ----------------------------------------

    def gate(self, goal: str, run_id: int = 0) -> Callable[[Question], Answer]:
        def answer(question: Question) -> Answer:
            if question.kind != "access" or not question.items:
                # a memory, plan or step question: only the user answers those
                return Answer(DENY, "idle")
            flagged = ALWAYS_ALLOW not in question.choices
            if flagged:
                # a skill flagged and not reviewed gets no standing approval: it is listed, so the
                # user sees what it wanted, but cannot be approved until its files are reviewed
                self._store.wish(
                    question.skill,
                    question.items,
                    question.version,
                    goal,
                    flagged=True,
                    run_id=run_id,
                )
                self._note(
                    "idle.wished",
                    skill=question.skill,
                    items=[describe(*i) for i in question.items],
                    flagged=True,
                )
                return Answer(DENY, "idle")
            if self._store.approved(
                question.skill, question.items, question.version
            ):
                self._note(
                    "idle.allowed",
                    skill=question.skill,
                    items=list(question.items),
                )
                return Answer(ALLOW_ONCE, "idle_approved")
            self._store.wish(
                question.skill,
                question.items,
                question.version,
                goal,
                run_id=run_id,
            )
            self._note(
                "idle.wished",
                skill=question.skill,
                items=[describe(*i) for i in question.items],
            )
            return Answer(DENY, "idle")

        return answer

    # --- should it start something now -----------------------------------------------------

    def _cfg(self) -> IdleConfig:
        return self._settings().idle

    def user_is_here(self) -> bool:
        cfg = self._cfg()
        if (
            self._signals.interacting()
            or self._signals.quiet_s() < cfg.min_idle_s
        ):
            return True
        return bool(cfg.require_user_away and self._signals.away() is False)

    def stop_for_user(self) -> int:
        """The user is back: whatever it is doing on its own stops."""
        stopped = self._tasks.cancel_idle()
        if stopped:
            self._note("idle.stopped", tasks=stopped)
        return stopped

    def _backend(self, cfg: IdleConfig) -> tuple[str, str, int | None] | None:
        """(backend, kind, tokens left or None for no limit) for a new run, or
        None if its budget is spent."""
        tried = [cfg.backend]
        if cfg.backend == "auto":
            tried.append(
                "local"
            )  # a spent cloud budget falls back to the local model
        for choice in tried:
            backend = self._signals.backend_for(choice)
            kind = LOCAL if backend == LOCAL else CLOUD
            limit = (
                cfg.local_token_budget_per_day
                if kind == LOCAL
                else cfg.cloud_token_budget_per_day
            )
            if limit is None:
                return backend, kind, None
            left = limit - self._store.tokens_used(kind)
            if left >= MIN_TOKENS:
                return backend, kind, left
        return None

    def budget_view(self) -> dict:
        cfg = self._cfg()
        out = {}
        for kind, limit in (
            (LOCAL, cfg.local_token_budget_per_day),
            (CLOUD, cfg.cloud_token_budget_per_day),
        ):
            used = self._store.tokens_used(kind)
            out[kind] = {
                "used": used,
                "limit": limit,
                "left": None if limit is None else max(0, limit - used),
            }
        return out

    def _done(self, result: str, why: str = "") -> str:
        """The word a look ends with, and the reason for it (the brain's log)."""
        self.why = why
        return result

    async def tick(self) -> str:
        """One look: starts something if it may. What it did, in a word; `why`
        then says what held it back, in words."""
        cfg, now = self._cfg(), self._clock()
        self._ask_skip = ""
        if not cfg.enabled:
            return self._done("off", "[idle] enabled is false")
        if not self._settings().agents.enabled:
            return self._done("off", "[agents] enabled is false")
        quiet = self._signals.quiet_s()
        if self._signals.interacting():
            self.stop_for_user()
            return self._done("user", "interaction mode is on")
        if quiet < cfg.min_idle_s:
            self.stop_for_user()
            return self._done(
                "user",
                f"you used the companion {quiet:.0f} s ago; it waits {cfg.min_idle_s} s",
            )
        at_desktop = cfg.require_user_away and self._signals.away() is False
        if at_desktop:
            self.stop_for_user()
        if self._tasks.idle_tasks():
            return self._done("busy", "something it started is still going")
        if not self._tasks.idle():
            # a job the user asked for is going
            return self._done("busy", "a job you asked for is going")
        if await self.maybe_ask():
            return self._done("asked", "it asked you about a skill")
        if at_desktop:
            return self._done(
                "user",
                "the desktop is active and [idle] require_user_away is true"
                + (f"; not asking: {self._ask_skip}" if self._ask_skip else ""),
            )
        last = self._store.last_run_at()
        if last is not None and now - last < cfg.cooldown_s:
            return self._done(
                "cooldown",
                f"its last run was {now - last:.0f} s ago; cooldown is {cfg.cooldown_s} s",
            )
        if (
            cfg.max_runs_per_day
            and self._store.runs_since(now - 86_400) >= cfg.max_runs_per_day
        ):
            return self._done(
                "limit", f"{cfg.max_runs_per_day} runs already today"
            )
        chosen = self._backend(cfg)
        if chosen is None:
            return self._done("budget", "its token budget is spent")
        backend, kind, left = chosen
        goal = self._goal()
        run_id = self._store.start_run(kind, goal)
        try:
            task = self._tasks.start(
                goal,
                priority=BACKGROUND,
                idle=IdleJob(
                    self.gate(goal, run_id),
                    backend,
                    self._finished,
                    think=cfg.think,
                    think_limit=cfg.think_token_limit,
                    on_thought=self._thought,
                    on_prompt=self._store.keep_prompt,
                    home=self.home(),
                    suggester=(
                        Suggester(self._store, clock=time.time)
                        if cfg.suggest_skills
                        else None
                    ),
                ),
                max_turns=cfg.max_turns,
                max_tokens=min(
                    cfg.max_tokens or UNLIMITED_TOKENS,
                    UNLIMITED_TOKENS if left is None else left,
                ),
                timeout_s=cfg.timeout_s,
            )
        except TaskRefused as exc:
            logger.info("nothing started on its own: %s", exc)
            return self._done("refused", str(exc))
        self._store.attach_task(run_id, task.task_id)
        self._note("idle.started", task=task.task_id, backend=backend)
        return self._done("started", f"on the {backend} model")

    # --- the one thing it says aloud: asking for what it was refused ----------------------------

    def _to_ask(self, now: float) -> tuple[str, list[Wish]] | None:
        """The skill to ask about and its pending wishes, or None. A skill
        that is gone or disabled, or was declined lately, is left out."""
        cfg, voice = self._cfg(), self._voice
        assert voice is not None
        by_skill: dict[str, list[Wish]] = {}
        for wish in self._store.wishes("pending"):  # newest first
            if wish.flagged:
                continue  # it cannot be approved before its files are reviewed
            by_skill.setdefault(wish.skill_id, []).append(wish)
        for skill_id, group in by_skill.items():
            declined = self._store.last_ask_at(skill_id, "declined")
            if declined is not None and now - declined < cfg.ask_reask_s:
                continue
            if not voice.skill_enabled(skill_id):
                continue
            current = group[0].fingerprint  # what the newest was asked of
            return skill_id, [w for w in group if w.fingerprint == current]
        return None

    async def maybe_ask(self) -> bool:
        """Asks the user to approve a skill for idle use, if it was refused
        something, they are at the computer but not talking to it, and the
        limits allow. True if it asked."""
        cfg, voice, now = self._cfg(), self._voice, self._clock()
        if voice is None or not cfg.ask_user or cfg.ask_max_per_day == 0:
            self._ask_skip = "questions are off"
            return False
        if self._signals.away() is True:
            self._ask_skip = "you are away, so nobody could answer"
            return False
        asked_today = self._store.asks_since(now - 86_400)
        if asked_today >= cfg.ask_max_per_day:
            self._ask_skip = f"already asked {asked_today} times today"
            return False
        last = self._store.last_ask_at()
        if last is not None and now - last < cfg.ask_cooldown_s:
            self._ask_skip = f"it asked {now - last:.0f} s ago; the gap is {cfg.ask_cooldown_s} s"
            return False
        target = self._to_ask(now)
        if target is None:
            waiting = len(self._store.wishes("pending"))
            self._ask_skip = (
                "no wish is waiting"
                if not waiting
                else f"{waiting} wish(es) waiting, but their skill is off or was declined lately"
            )
            return False
        skill_id, wishes = target
        items = tuple((w.tool_name, w.target) for w in wishes)
        address = voice.address()
        line = await self._line(skill_id, address)
        title, lines = voice.question(skill_id, items)
        self._note("idle.asking", skill=skill_id)
        await voice.say(line)
        question = Question(
            "idle",
            skill_id,
            title,
            lines,
            (ALWAYS_ALLOW, DENY),
            items,
            wishes[0].fingerprint,
        )
        try:
            answer = await asyncio.wait_for(
                voice.ask(question), cfg.ask_timeout_s
            )
        except TimeoutError:
            answer = Answer(DENY, "unanswered")
        if answer.how == "shutdown":
            return True
        if answer.decision == ALWAYS_ALLOW:
            for wish in wishes:
                self._store.decide(wish.id, APPROVED)
            outcome = "approved"
        elif answer.how in ("unanswered", "cancelled"):
            outcome = "unanswered"
        else:
            outcome = "declined"
        self._store.note_ask(skill_id, outcome)
        self._note("idle.decided", skill=skill_id, decision=outcome, by="asked")
        if cfg.monologue:
            self._store.think("asked", f"asked about {skill_id}: {outcome}")
        return True

    async def _line(self, skill_id: str, address: str) -> str:
        """What it says: the local model's wording if that costs nothing and
        reads well, else the fixed line."""
        voice, cfg = self._voice, self._cfg()
        assert voice is not None
        name = wording.safe_name(skill_id) or skill_id
        fixed = voice.fixed(address, name)
        if (
            cfg.ask_wording != "model"
            or cfg.local_token_budget_per_day is not None
        ):
            return fixed
        try:
            said = await asyncio.wait_for(voice.word(skill_id, address), 30)
        except Exception as exc:  # noqa: BLE001 (it never stops the question)
            logger.info("the model could not word the question: %s", exc)
            return fixed
        return wording.accept(said, skill_id) or fixed

    def _goal(self) -> str:
        pending = [w for w in self._store.wishes("pending")][:3]
        refused = ""
        if pending:
            refused = (
                " Refused lately, so do not try again: "
                + "; ".join(
                    _clip(
                        f"{w.skill_id} ({describe(w.tool_name, w.target)})", 60
                    )
                    for w in pending
                )
                + "."
            )
        recent = [
            t
            for t in self._store.thoughts(6)
            if t["kind"] == "outcome" and not STALE.search(t["text"])
        ][:3]
        past = ""
        if recent:
            past = (
                " What you did lately, so do not repeat it: "
                + "; ".join(_clip(t["text"], 80) for t in recent)
                + "."
            )
        persona = self._signals.persona()
        self_line = f"{persona} " if persona else ""
        goal = GOAL.format(
            self_line=self_line,
            approved=self._approved_line(),
            refused=refused,
            recent=past,
        )
        return goal[:MAX_GOAL]

    def _approved_line(self) -> str:
        """What the user has already approved for its own time, so it does not believe an old refusal."""
        voice = self._voice
        by_skill: dict[str, list[str]] = {}
        for w in self._store.wishes("approved"):
            if voice is not None and not voice.skill_enabled(w.skill_id):
                continue
            what = _clip(describe(w.tool_name, w.target), 60)
            if what not in by_skill.setdefault(w.skill_id, []):
                by_skill[w.skill_id].append(what)
        if not by_skill:
            return ""
        listed = "; ".join(
            f"{skill} ({', '.join(items[:3])})"
            for skill, items in list(by_skill.items())[:6]
        )
        return (
            f" The user has approved this for your own time: {listed}. Use it freely; a note of yours saying "
            "it was refused is out of date."
        )

    def _thought(self, task_id: str, text: str) -> None:
        """What the model thought in one request of a run: kept with the run,
        and the Admin app is told so it can show it."""
        if self._cfg().monologue:
            self._store.think(THINKING, text, task_id=task_id)
        emit("idle.thought", {"task": task_id})

    async def _finished(self, task: Task) -> None:
        emit("idle.ended", {"task": task.task_id, "status": task.status})
        if not self._cfg().monologue:
            return
        what = (
            task.summary
            if task.status == COMPLETED
            else f"{task.status}: {task.error}"
        )
        self._store.think("outcome", what or task.status, task_id=task.task_id)

    # --- the loop ---------------------------------------------------------------------------

    async def run(self) -> None:
        shown: tuple[str, str] | None = None
        while True:
            await asyncio.sleep(self._cfg().check_interval_s)
            try:
                result = await self.tick()
                # one line when the answer changes, not one a minute
                if (result, self.why) != shown:
                    shown = (result, self.why)
                    logger.info("idle check: %s (%s)", result, self.why)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("idle check failed")
