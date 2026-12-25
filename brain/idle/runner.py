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
import time
from collections.abc import Callable
from dataclasses import dataclass

from brain.agents.manager import IdleJob, TaskManager, TaskRefused
from brain.agents.store import COMPLETED, Task
from brain.capacity import BACKGROUND
from brain.config import IdleConfig, Settings
from brain.idle.store import IdleStore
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
MIN_TOKENS = 3_000  # less than this left of a budget: not worth starting
MAX_GOAL = 1000  # what a task's goal may hold (brain/agents/manager.py)

GOAL = (
    "Nobody is using the computer and nobody is waiting for you: this time is yours. Do whatever you would "
    "like with the skills you can find, the way you would, being who you are. {self_line}"
    "Choose ONE thing, do it, and finish; a small thing is fine. If nothing appeals, finish at once and say "
    '"nothing". Work quietly and never try to talk to the user. Some access is refused while the user is away: '
    "if something is refused, do not look for a way around it, choose something else.{refused}{recent}"
)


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
    ) -> None:
        self._store = store
        self._settings = get_settings
        self._tasks = tasks
        self._signals = signals
        self._record = record
        self._clock = clock

    # --- the questions nobody is there to answer ----------------------------------------

    def gate(self, goal: str) -> Callable[[Question], Answer]:
        def answer(question: Question) -> Answer:
            if question.kind != "access" or not question.items:
                # a memory, plan or step question: only the user answers those
                return Answer(DENY, "idle")
            if ALWAYS_ALLOW not in question.choices:
                # a skill flagged and not reviewed gets no standing approval, so no wish either
                self._record(
                    "idle.refused", skill=question.skill, why="flagged"
                )
                return Answer(DENY, "idle")
            if self._store.approved(
                question.skill, question.items, question.version
            ):
                self._record(
                    "idle.allowed",
                    skill=question.skill,
                    items=list(question.items),
                )
                return Answer(ALLOW_ONCE, "idle_approved")
            self._store.wish(
                question.skill, question.items, question.version, goal
            )
            self._record(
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
            self._record("idle.stopped", tasks=stopped)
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

    async def tick(self) -> str:
        """One look: starts something if it may. What it did, in a word."""
        cfg, now = self._cfg(), self._clock()
        if not cfg.enabled or not self._settings().agents.enabled:
            return "off"
        if self.user_is_here():
            self.stop_for_user()
            return "user"
        if self._tasks.idle_tasks():
            return "busy"
        if not self._tasks.idle():
            return "busy"  # a job the user asked for is going
        last = self._store.last_run_at()
        if last is not None and now - last < cfg.cooldown_s:
            return "cooldown"
        if (
            cfg.max_runs_per_day
            and self._store.runs_since(now - 86_400) >= cfg.max_runs_per_day
        ):
            return "limit"
        chosen = self._backend(cfg)
        if chosen is None:
            return "budget"
        backend, kind, left = chosen
        goal = self._goal()
        run_id = self._store.start_run(kind, goal)
        try:
            task = self._tasks.start(
                goal,
                priority=BACKGROUND,
                idle=IdleJob(self.gate(goal), backend, self._finished),
                max_turns=cfg.max_turns,
                max_tokens=cfg.max_tokens
                if left is None
                else min(cfg.max_tokens, left),
                timeout_s=cfg.timeout_s,
            )
        except TaskRefused as exc:
            logger.info("nothing started on its own: %s", exc)
            return "refused"
        self._store.attach_task(run_id, task.task_id)
        self._record("idle.started", task=task.task_id, backend=backend)
        return "started"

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
        recent = [t for t in self._store.thoughts(3) if t["kind"] == "outcome"]
        past = ""
        if recent:
            past = (
                " What you did lately, so do not repeat it: "
                + "; ".join(_clip(t["text"], 80) for t in recent)
                + "."
            )
        persona = self._signals.persona()
        self_line = f"{_clip(persona, 200)} " if persona else ""
        goal = GOAL.format(self_line=self_line, refused=refused, recent=past)
        return goal[:MAX_GOAL]

    async def _finished(self, task: Task) -> None:
        if not self._cfg().monologue:
            return
        what = (
            task.summary
            if task.status == COMPLETED
            else f"{task.status}: {task.error}"
        )
        self._store.think("outcome", what or task.status)

    # --- the loop ---------------------------------------------------------------------------

    async def run(self) -> None:
        while True:
            await asyncio.sleep(self._cfg().check_interval_s)
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("idle check failed")
