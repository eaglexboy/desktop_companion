"""Starting, watching and stopping agent tasks.

The manager owns the asyncio task of every running agent, records how each
ended, tells the overlay about progress, and lets the companion show that it is
busy (the same "thinking" state it shows when it is working out a reply). The
companion never waits on an agent: starting a task returns at once.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from pathlib import Path

from brain.agents import eta, report
from brain.agents import plan as planning
from brain.agents import store as tasks
from brain.agents.folders import TaskFolders, prune_outputs
from brain.agents.loop import AgentRun, Dependencies, TaskFailed, _clip
from brain.agents.request import UserRequest
from brain.agents.runner import (
    PlanRunner,
    agent_steps_in_longest_chain,
    results_for,
)
from brain.agents.store import Task, TaskStore
from brain.capacity import USER_TASK, InferenceCapacityGovernor
from brain.config import Settings
from brain.events import emit
from brain.idle import gate as idle_gate
from brain.idle.home import CompanionHome
from brain.idle.suggest import Suggester
from brain.llm_pool import Thinking, thinking
from brain.messages import ui
from brain.skills.approval import Question
from brain.skills.permissions import Access, TaskGrant
from brain.skills.sandbox import sandbox_available
from brain.skills.work_clock import WorkClock, counting

logger = logging.getLogger("deskmate.agents")

PROGRESS = "agent_task_progress"
COMPLETE = "agent_task_complete"
MAX_GOAL = 1000
MAX_IDLE_GOAL = 6000  # an idle goal carries the whole persona


def how_long(seconds: float) -> str:
    minutes = round(seconds / 60)
    if seconds < 90:
        return f"{round(seconds)} seconds"
    if minutes < 90:
        return f"{minutes} minutes"
    return f"{seconds / 3600:.1f} hours"


class TaskRefused(RuntimeError):
    """A task that cannot be started; the message says why."""


@dataclass(frozen=True)
class Finished:
    task: Task


Broadcast = Callable[[str, dict], Awaitable[None]]


@dataclass(frozen=True)
class IdleJob:
    """A task the companion started on its own (brain/idle/): it asks nobody and
    tells nobody. `gate` answers the questions a user would be asked, `backend`
    is where its model requests go, and `finished` hears how it ended."""

    gate: Callable[..., object]
    backend: str
    finished: Callable[[Task], Awaitable[None]] | None = None
    # For a run on the local model: let it think, up to `think_limit` tokens a request (None = no cap),
    # and hand what it thought, with the task's id, to `on_thought`.
    think: bool = False
    think_limit: int | None = None
    on_thought: Callable[[str, str], None] | None = None
    # Hears, with the task's id, all it was first sent (its instructions and first message).
    on_prompt: Callable[[str, str], None] | None = None
    # Its own folder for files it keeps, seen by its commands as /home/companion (brain/idle/home.py).
    home: CompanionHome | None = None
    # Looks the public skill hub up and leaves links to skills it would like the user to review.
    suggester: Suggester | None = None


@dataclass(frozen=True)
class _Start:
    """A task that has a row and is about to run, or waits for a place."""

    task: Task
    area: Path
    request: UserRequest | None = None
    grant: TaskGrant | None = (
        None  # a plan's tasks share the grant read once for the plan
    )
    language: str = ""  # the one the user asked in
    idle: IdleJob | None = None


class TaskManager:
    def __init__(
        self,
        store: TaskStore,
        get_settings: Callable[[], Settings],
        dependencies: Callable[[Broadcast], Dependencies],
        broadcast: Broadcast,
        *,
        backend: Callable[[], str],
        dialogue_active: Callable[[], bool] = lambda: False,
        on_finished: Callable[[Task], Awaitable[None]] | None = None,
        on_notice: Callable[[str, dict], Awaitable[None]] | None = None,
        grant_for: Callable[[UserRequest], Awaitable[TaskGrant]] | None = None,
        language: Callable[[], str] = lambda: "",
        available: Callable[[], bool] = sandbox_available,
    ) -> None:
        self._available = available
        self._language = language  # of the turn that is starting a task
        self._plan_language: dict[str, str] = {}  # plan id -> as asked
        self._store = store
        self._settings = get_settings
        self._deps = dependencies
        self._broadcast = broadcast
        self._backend = backend
        self._dialogue_active = dialogue_active
        self._on_finished = on_finished
        self._on_notice = on_notice  # (message key, values): said to the user
        self._reported: dict[str, int] = (
            {}
        )  # plan id -> tasks done at the last look
        self._grant_for = grant_for
        self._running: dict[str, asyncio.Task] = {}
        # waiting for a place: just the task and what it needs to start, no coroutine yet
        self._queue: deque[_Start] = deque()
        self._telling: set[asyncio.Task] = set()
        self._runners: dict[str, PlanRunner] = {}
        self._plan_tasks: dict[str, asyncio.Task] = {}  # plan id -> its driver
        self._plan_clocks: dict[str, WorkClock] = {}
        self._planner_of: dict[str, str] = {}  # planner task id -> plan id
        self._showing_busy = False
        self._idle_jobs: dict[str, IdleJob] = {}  # task id -> an idle task
        self._handed: InferenceCapacityGovernor | None = None

    # --- what is going on -------------------------------------------------------

    def running(self) -> list[Task]:
        found = (self._store.get(i) for i in list(self._running))
        return [t for t in found if t is not None]

    def get(self, task_id: str) -> Task | None:
        return self._store.get(task_id)

    def recent(self, limit: int = 20) -> list[Task]:
        return self._store.list(limit)

    def logs(self, task_id: str) -> list[dict]:
        return self._store.logs(task_id)

    def queued(self) -> list[Task]:
        return [entry.task for entry in self._queue]

    def expected_s(self) -> float | None:
        """How long a task usually takes here, if enough have finished to say."""
        return eta.typical_s(self._store.durations())

    def outlook(self, task: Task) -> str:
        """What the user should be told as a task starts: that it waits for a
        place, and that it will take a while if that is known and long."""
        notes = []
        ahead = [t.task_id for t in self.queued()]
        if task.task_id in ahead:
            notes.append(
                f"it waits for {ahead.index(task.task_id) + len(self._running)} "
                "other tasks to finish first"
            )
        typical = self.expected_s()
        limit = self._settings().agents.notify_over_s
        if typical is not None and limit and typical > limit:
            notes.append(
                f"tasks like it usually take about {how_long(typical)}; "
                "tell the user so they know to expect that"
            )
        return "; ".join(notes)

    def view(self, task: Task) -> dict:
        left = None
        if task.status == tasks.RUNNING and task.started_at is not None:
            left = eta.remaining_s(
                typical=self.expected_s(),
                elapsed_s=time.time() - task.started_at,
                turns_used=task.turns_used,
                max_turns=task.max_turns,
                timeout_s=task.timeout_s,
            )
        return task.view(eta_s=left)

    def plan_id_of(self, ident: str) -> str | None:
        """The plan an id names: a plan's own id, or its planner's task id."""
        if self._store.get_plan(ident) is not None:
            return ident
        return self._store.plan_started_by(ident)

    def plan_view(self, plan_id: str) -> dict | None:
        """A plan and its tasks, for the companion and the status page."""
        plan = self._store.get_plan(plan_id)
        if plan is None:
            return None
        members = self._store.plan_tasks(plan_id)
        total = plan["total_tasks"] or 1
        return {
            **plan,
            "planner_task": self._store.planner_of(plan_id),
            "percent": round(100 * plan["completed_tasks"] / total),
            "tasks": [self.view(t) for t in members],
        }

    def plans(self, limit: int = 20) -> list[dict]:
        return [
            v
            for v in (
                self.plan_view(p["plan_id"]) for p in self._store.plans(limit)
            )
            if v is not None
        ]

    def status(self) -> dict:
        """For the status page."""
        return {
            "enabled": self._settings().agents.enabled,
            "running": len(self._running),
            "queued": len(self._queue),
            "expected_s": self.expected_s(),
            "tasks": [self.view(t) for t in self.recent(20)],
        }

    # --- starting and stopping ---------------------------------------------------

    def start(
        self,
        goal: str,
        *,
        request: UserRequest | None = None,
        priority: int = USER_TASK,
        skills: tuple[str, ...] = (),
        idle: IdleJob | None = None,
        max_turns: int | None = None,
        max_tokens: int | None = None,
        timeout_s: float | None = None,
    ) -> Task:
        """Starts a task and returns at once. `request` is the user's own
        message: what it allows (folders, the network) is confirmed with them
        before the agent starts, and counts for this task only."""
        cfg = self._settings().agents
        goal = " ".join(goal.split())[: MAX_IDLE_GOAL if idle else MAX_GOAL]
        if not cfg.enabled:
            raise TaskRefused("tasks are turned off ([agents] enabled)")
        if not self._available():
            raise TaskRefused(
                "tasks cannot run on this computer yet (needs Linux and bwrap)"
            )
        if not goal:
            raise TaskRefused("a task needs a goal")
        full = len(self._running) >= cfg.max_running
        if full and len(self._queue) >= cfg.max_queued:
            raise TaskRefused(
                f"already working on {len(self._running)} tasks with "
                f"{len(self._queue)} waiting; wait for one to finish or "
                "cancel one"
            )
        task = self._store.create(
            f"task_{secrets.token_hex(4)}",
            goal,
            max_turns=max_turns or cfg.max_turns,
            max_tokens=max_tokens or cfg.max_tokens,
            timeout_s=timeout_s or cfg.timeout_s,
            priority=priority,
            skills=skills,
        )
        area = self._area(task)
        emit("agent.start", {"task": task.task_id, "goal": goal})
        if idle is not None:
            self._idle_jobs[task.task_id] = idle
        entry = _Start(
            task, area, request, language=self._language(), idle=idle
        )
        if full:
            self._queue.append(entry)
        else:
            self._launch(entry)
        return task

    def _own(self, tasks_: list[Task]) -> list[Task]:
        """Without the tasks the companion started on its own: the user has not
        asked for them and is not told about them."""
        return [t for t in tasks_ if t.task_id not in self._idle_jobs]

    def idle(self) -> bool:
        """No job the user asked for is running or waiting."""
        return not (
            self._own(self.running())
            or self._own(self.queued())
            or self._runners
        )

    def idle_tasks(self) -> list[str]:
        """The tasks the companion started on its own that are running or waiting."""
        return [
            i
            for i in self._idle_jobs
            if i in self._running
            or any(e.task.task_id == i for e in self._queue)
        ]

    def cancel_idle(self) -> int:
        """Stops what the companion is doing on its own (the user is back)."""
        stopped = [i for i in self.idle_tasks() if self.cancel(i)]
        return len(stopped)

    def jobs(self) -> int:
        """Jobs running or waiting, a plan and all its tasks being one: what
        the overlay's one "stop" would stop."""
        alone = self._own([e.task for e in self._queue])
        alone += self._own(
            [t for i in self._running if (t := self._store.get(i))]
        )
        return len(self._plan_tasks) + sum(not t.plan_id for t in alone)

    def progress_now(self) -> dict | None:
        """A progress report for an overlay that has just connected and so
        has heard of no job; None if there is none."""
        jobs = self.jobs()
        if not jobs:
            return None
        return {
            "task_id": "",
            "plan_id": None,
            "description": "",
            "percent": 0,
            "step": 0,
            "elapsed_s": 0.0,
            "jobs": jobs,
        }

    def repeat_note(self) -> str:
        """Put after the user's own message, where a small model weighs it
        most, while nothing is running: the line in the prompt alone left it
        answering a repeated request from the conversation. Not shown to the
        user, and not kept."""
        if not self.idle():
            return ""
        return (
            "[No background job is running now. If this asks for a job, even one done before, "
            "call start_task again.]"
        )

    def state_line(self) -> str:
        """What is going on right now, for the companion's prompt: an earlier
        reply in the conversation ("I sent a helper") says nothing about now."""
        busy = [t.goal for t in self._own(self.running())]
        busy += [t.goal for t in self._own(self.queued())]
        if not self.idle():
            names = (
                "; ".join(g[:80] for g in busy[:3]) or "a job split into steps"
            )
            return f"Background jobs going on right now: {names}."
        return (
            "No background job is running or waiting now. If the user asks for a job, even one done "
            "or promised earlier in this conversation, start it again with start_task: earlier results "
            "are not current."
        )

    def _area(self, task: Task) -> Path:
        return (
            Path(self._settings().storage.workspace_dir)
            / "agent_tasks"
            / task.task_id
        )

    def start_planned(self, task: Task, grant: TaskGrant | None) -> None:
        """Runs a task of a plan, which already has its row: now if there is a
        place, else when one frees up (a plan's few tasks are not counted
        against `max_queued`)."""
        language = self._plan_language.get(task.plan_id or "", "")
        entry = _Start(task, self._area(task), None, grant, language)
        if len(self._running) >= self._settings().agents.max_running:
            self._queue.append(entry)
        else:
            self._launch(entry)

    def _launch(self, entry: _Start) -> None:
        self._running[
            entry.task.task_id
        ] = asyncio.get_running_loop().create_task(
            self._run(entry), name=entry.task.task_id
        )

    def _pump(self) -> None:
        """Starts waiting tasks while there are places for them."""
        limit = self._settings().agents.max_running
        while self._queue and len(self._running) < limit:
            self._launch(self._queue.popleft())

    def cancel(self, task_id: str) -> bool:
        """Stops a running task: its model request is cut off, its commands are
        stopped and its slot is given back. A waiting task never starts.
        False if it is neither."""
        plan_id = self._planner_of.get(task_id)
        if plan_id is not None:
            return self.cancel_plan(plan_id)
        for entry in self._queue:
            if entry.task.task_id == task_id:
                self._queue.remove(entry)
                self._store.update(
                    task_id, status=tasks.CANCELLED, error="cancelled"
                )
                self._poke(entry.task)
                if self._idle_jobs.pop(task_id, None) is None:
                    self._tell_dropped(task_id)
                return True
        running = self._running.get(task_id)
        if running is None:
            return False
        running.cancel()
        return True

    def _tell_dropped(self, task_id: str) -> None:
        """A task that never ran has no run to report its end, and the
        overlay's count would go on including it."""
        told = asyncio.get_running_loop().create_task(
            self._announce_end(self._store.get(task_id), speak=False)
        )
        self._telling.add(told)
        told.add_done_callback(self._telling.discard)

    def cancel_plan(self, plan_id: str) -> bool:
        """Stops a whole plan: what runs is stopped, what has not started
        never will."""
        driver = self._plan_tasks.get(plan_id)
        if driver is None:
            return False
        driver.cancel()
        return True

    def cancel_all(self) -> int:
        plans = list(self._plan_tasks)
        for plan_id in plans:
            self.cancel_plan(plan_id)
        ids = [t.task_id for t in self.queued()] + list(self._running)
        for task_id in ids:
            self.cancel(task_id)
        return len(ids) + len(plans)

    def _poke(self, task: Task) -> None:
        """A task of a plan ended: its runner looks again."""
        runner = self._runners.get(task.plan_id or "")
        if runner is not None:
            runner.wake.set()

    def close(self) -> None:
        self._store.close()

    async def aclose(self) -> None:
        pending = [*self._running.values(), *self._plan_tasks.values()]
        self.cancel_all()
        pending += self._telling
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    # --- the companion shows it is busy ---------------------------------------------

    async def refresh_presence(self) -> None:
        """Busy while an agent has work and the companion is not itself in
        conversation (it would be talking, or listening, instead)."""
        busy = (
            bool(
                self._own(self.running())
                or self._own(self.queued())
                or self._plan_tasks
            )
            and not self._dialogue_active()
        )
        if busy == self._showing_busy:
            return
        self._showing_busy = busy
        status = "thinking" if busy else "idle"
        await self._broadcast(
            "status_update",
            {"status": status, "state": status, "source": "task"},
        )

    async def _report(self, event: str, payload: dict) -> None:
        """A running task's own messages, its progress with the job count."""
        if event == PROGRESS:
            payload = {**payload, "jobs": self.jobs()}
        await self._broadcast(event, payload)

    async def _silent(self, event: str, payload: dict) -> None:
        """An idle task's progress goes nowhere: nobody asked for it."""

    # --- one task ---------------------------------------------------------------------

    async def _run(self, start: _Start) -> None:
        task, area, request = start.task, start.area, start.request
        task_id = task.task_id
        quiet = start.idle
        if quiet is not None:
            idle_gate.install(quiet.gate)  # this task's own context only
            if quiet.think and quiet.backend == "local":
                keep = quiet.on_thought
                thinking.set(
                    Thinking(
                        quiet.think_limit,
                        (lambda text: keep(task_id, text)) if keep else None,
                    )
                )
        self._store.update(task_id, status=tasks.RUNNING)
        await self.refresh_presence()
        error = ""
        status = tasks.COMPLETED
        summary = ""
        grant = start.grant
        planned: AgentRun | None = None
        ended: report.Report | None = None
        try:
            # at once, so it can be stopped before its first step is done
            if quiet is None:
                await self._broadcast(
                    PROGRESS,
                    {
                        "task_id": task_id,
                        "plan_id": task.plan_id,
                        "description": "",
                        "percent": 0,
                        "step": 0,
                        "elapsed_s": 0.0,
                        "jobs": self.jobs(),
                    },
                )
            if grant is None and request is not None and self._grant_for:
                try:
                    grant = await self._grant_for(request)
                except PermissionError as exc:
                    raise TaskFailed(str(exc)) from exc
            deps = self._deps(self._report if quiet is None else self._silent)
            if quiet is not None:
                # no plans of its own: a plan's tasks would not be its own to stop or keep quiet
                deps = replace(deps, propose=None)
            if deps.capacity.needs_hand_over():
                handed = await self._hand_over(task, deps)
                if handed is None:
                    raise TaskFailed(
                        "there is no room for it beside the companion, and "
                        "you preferred not to dedicate the companion to it"
                    )
            clock = WorkClock(task.timeout_s)
            plan_clock = self._plan_clocks.get(task.plan_id or "")
            clocks = (clock, plan_clock) if plan_clock else (clock,)
            with counting(*clocks):
                async with clock.running():
                    if task.track == "script":
                        summary, full = await self._run_script(
                            task, deps, grant
                        )
                        summary += self._keep_result(task, area, full)
                    else:
                        run = AgentRun(
                            task,
                            deps,
                            backend=(
                                quiet.backend if quiet else self._backend()
                            ),
                            working_area=area,
                            grant=grant,
                            home=quiet.home if quiet else None,
                            suggester=quiet.suggester if quiet else None,
                            role=(
                                planning.WORKER
                                if task.plan_id
                                else planning.SOLO
                            ),
                            context=results_for(self._store, task),
                            language=start.language,
                        )
                        if quiet and quiet.on_prompt:
                            quiet.on_prompt(task_id, run.opening())
                        summary = await run.run()
                        summary += self._keep_result(task, area, run.result)
                        if not task.plan_id and not run.handed_off:
                            ended = report.build(
                                area,
                                kind=run.kind,
                                summary=run.told,
                                answer=run.answer,
                                name=run.name,
                                written=run.written,
                                since=self._store.get(task_id).started_at or 0,  # type: ignore[union-attr]
                            )
                        if run.handed_off:
                            planned = run
        except asyncio.CancelledError:
            status, error = tasks.CANCELLED, "cancelled"
        except TimeoutError:
            status, error = (
                tasks.FAILED,
                f"took longer than {task.timeout_s:g} s",
            )
        except TaskFailed as exc:
            status, error = tasks.FAILED, str(exc)
        except Exception as exc:
            logger.exception("task %s failed", task_id)
            status, error = (
                tasks.FAILED,
                f"internal error: {type(exc).__name__}",
            )
        finally:
            folders = TaskFolders(area)
            folders.remove_scratch()
            prune_outputs(area.parent)
            self._running.pop(task_id, None)
            self._give_back(task_id)
            self._pump()
            if quiet is not None:
                await self.refresh_presence()
        if planned is not None and planned.handed_off:
            # The plan, not this task, ends it now: the planner stays "running"
            # until the plan has finished, and its end is announced then.
            self._plan_language[planned.handed_off] = start.language
            self._begin_plan(planned.handed_off, task, grant)
            return
        self._store.update(
            task_id, status=status, summary=summary or None, error=error or None
        )
        finished = self._store.get(task_id)
        emit("agent.end", {"task": task_id, "status": status, "error": error})
        if finished is not None:
            self._poke(finished)
        if finished is not None:
            finished = replace(
                finished,
                report=ended if status == tasks.COMPLETED else None,
                language=start.language,
            )
        if quiet is not None:
            # never announced or spoken: the companion only keeps its own note of it
            self._idle_jobs.pop(task_id, None)
            if quiet.finished is not None and finished is not None:
                try:
                    await asyncio.shield(quiet.finished(finished))
                except Exception:
                    logger.exception("could not note the end of %s", task_id)
            return
        # Cleanup that must also happen for a cancelled task runs shielded.
        await asyncio.shield(
            self._announce_end(finished, speak=not task.plan_id)
        )

    def _keep_result(self, task: Task, area: Path, full: str) -> str:
        """A task of a plan whose result is longer than its summary writes it
        to a file in its own folder; the text to add to the summary, naming it.
        A later task reads the file only with its own permission."""
        saved = TaskFolders(area).outputs
        kept = (
            f" (the whole output of its commands is in {saved})"
            if task.plan_id and saved.is_dir() and any(saved.iterdir())
            else ""
        )
        if not task.plan_id or len(full.strip()) <= 600:
            return kept
        try:
            area.mkdir(parents=True, exist_ok=True)
            path = area / "result.txt"
            path.write_text(full, encoding="utf-8")
        except OSError:
            return ""
        return f" (all of it is in the file {path}){kept}"

    async def _run_script(
        self, task: Task, deps: Dependencies, grant: TaskGrant | None
    ) -> tuple[str, str]:
        """A fixed command in a skill's sandbox, with no model call: what to
        say about it, and all of what it printed."""
        if not task.skills or not task.command:
            raise TaskFailed("a script task needs a skill and a command")
        try:
            result = await deps.runtime.run(
                task.skills[0],
                list(task.command),
                Access(
                    network=task.access.get("network") is True,
                    read_paths=tuple(task.access.get("read") or ()),
                    write_paths=tuple(task.access.get("write") or ()),
                ),
                grant,
                timeout_s=task.timeout_s,
            )
        except PermissionError as exc:
            raise TaskFailed(str(exc)) from exc
        out = result.stdout if result.ok else result.stderr or result.stdout
        deps.store.log(
            task.task_id,
            1,
            "run",
            {"skill": task.skills[0], "command": list(task.command)},
            f"exit code {result.returncode}\n{_clip(out, 1500)}",
        )
        if not result.ok:
            raise TaskFailed(
                f"the command failed (exit code {result.returncode}): "
                f"{_clip(out, 200)}"
            )
        return _clip(result.stdout or "done", 600), result.stdout

    # --- plans ---------------------------------------------------------------------------

    def _begin_plan(
        self, plan_id: str, planner: Task, grant: TaskGrant | None
    ) -> None:
        runner = PlanRunner(
            plan_id,
            self._store,
            self.start_planned,
            self.cancel,
            lambda: self._plan_changed(plan_id, planner),
        )
        self._runners[plan_id] = runner
        self._plan_clocks[plan_id] = WorkClock(
            self._settings().agents.plan_timeout_s
        )
        self._planner_of[planner.task_id] = plan_id
        self._store.update_plan(plan_id, status="running")
        self._plan_tasks[plan_id] = asyncio.get_running_loop().create_task(
            self._drive_plan(runner, planner, grant), name=plan_id
        )
        emit("agent.plan_start", {"plan": plan_id, "task": planner.task_id})

    async def _notice(self, key: str, **values: object) -> None:
        if self._on_notice is None:
            return
        try:
            await self._on_notice(key, values)
        except Exception:
            logger.exception("could not tell the user %s", key)

    async def _plan_changed(self, plan_id: str, planner: Task) -> None:
        """A task of the plan moved: progress for the overlay and the status
        page, and a word to the user at each milestone the plan's oversight
        asks for (never for the last one: the end of the plan says it)."""
        self._store.update_plan(plan_id)
        plan = self._store.get_plan(plan_id)
        if plan is None:
            return
        done, total = plan["completed_tasks"], plan["total_tasks"]
        before = self._reported.get(plan_id, 0)
        self._reported[plan_id] = done
        if done == before and before:
            return
        started = planner.started_at or time.time()
        await self._broadcast(
            PROGRESS,
            {
                "task_id": planner.task_id,
                "plan_id": plan_id,
                "scope": "plan",
                "jobs": self.jobs(),
                "description": ui("task.plan_progress", done=done, total=total),
                "percent": min(99, round(100 * done / total)) if total else 0,
                "step": done,
                "elapsed_s": round(time.time() - started, 1),
            },
        )
        every = plan["oversight"].get("report_every_steps", 0)
        if every and before < done < total and done // every > before // every:
            latest = max(
                (
                    t
                    for t in self._store.plan_tasks(plan_id)
                    if t.status == tasks.COMPLETED
                ),
                key=lambda t: t.finished_at or 0,
            )
            await self._notice(
                "task.milestone",
                what=latest.goal[:80],
                done=done,
                total=total,
            )

    async def _drive_plan(
        self, runner: PlanRunner, planner: Task, grant: TaskGrant | None
    ) -> None:
        plan_id = runner.plan_id
        cancelled, error = False, ""
        limit = self._settings().agents.plan_timeout_s
        typical = self.expected_s()
        steps = agent_steps_in_longest_chain(runner.tasks())
        over = self._settings().agents.notify_over_s
        if typical is not None and over and typical * steps > over:
            await self._notice(
                "task.plan_eta", how_long=how_long(typical * steps)
            )
        try:
            async with self._plan_clocks[plan_id].running():
                await runner.drive(grant)
        except asyncio.CancelledError:
            cancelled = True
            stopped = runner.stop_rest("the plan was cancelled")
        except TimeoutError:
            error = f"the plan took longer than {limit:g} s"
            stopped = runner.stop_rest(error)
        except Exception as exc:
            logger.exception("plan %s failed", plan_id)
            error = f"internal error: {type(exc).__name__}"
            stopped = runner.stop_rest(error)
        else:
            stopped = []
        # let what was stopped wind down before the outcome is read
        ending = [self._running[t] for t in stopped if t in self._running]
        if ending:
            await asyncio.shield(
                asyncio.gather(*ending, return_exceptions=True)
            )
        status, summary, why = runner.outcome(cancelled=cancelled, error=error)
        self._store.update_plan(plan_id, status=status)
        self._store.update(
            planner.task_id,
            status=status,
            summary=summary or None,
            error=why or None,
        )
        self._runners.pop(plan_id, None)
        self._plan_clocks.pop(plan_id, None)
        self._reported.pop(plan_id, None)
        self._plan_tasks.pop(plan_id, None)
        self._planner_of.pop(planner.task_id, None)
        emit("agent.plan_end", {"plan": plan_id, "status": status})
        ended = self._store.get(planner.task_id)
        language = self._plan_language.pop(plan_id, "")
        if ended is not None:
            ended = replace(ended, language=language)
        await asyncio.shield(self._announce_end(ended, plan_id=plan_id))

    async def _hand_over(self, task: Task, deps: Dependencies):
        """Asks the user whether the companion may give itself over to this
        task (it cannot answer anyone meanwhile). None if they would rather not.
        """
        answer = await deps.ask(
            Question(
                kind="task",
                skill="",
                title=ui("ask.dedicate.title"),
                lines=(
                    ui("ask.step.task", goal=task.goal[:200]),
                    ui("ask.dedicate.busy"),
                    ui("ask.dedicate.stop"),
                ),
            )
        )
        if not answer.allowed:
            return None
        self._handed = deps.capacity

        def stop() -> None:
            self.cancel(task.task_id)

        return deps.capacity.enter_dedicated(task.task_id, stop)

    def _give_back(self, task_id: str) -> None:
        capacity = self._handed
        if capacity is not None and capacity.holds_dedicated(task_id):
            capacity.cancel_dedicated()

    async def _announce_end(
        self,
        task: Task | None,
        *,
        speak: bool = True,
        plan_id: str | None = None,
    ) -> None:
        if task is None:
            return
        try:
            await self._broadcast(
                COMPLETE,
                {
                    "task_id": task.task_id,
                    "plan_id": plan_id or task.plan_id,
                    "status": task.status,
                    "summary": task.summary,
                    "error": task.error,
                    "jobs": self.jobs(),  # still running or waiting
                },
            )
            await self.refresh_presence()
            if speak and self._on_finished is not None:
                await self._on_finished(task)
        except Exception:
            logger.exception("could not announce the end of %s", task.task_id)
