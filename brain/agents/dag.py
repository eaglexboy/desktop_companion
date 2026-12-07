"""The shape of a plan of several tasks (docs/ADR_SKILLS_AND_AGENT_ORCHESTRATION.md,
section 5): checking it and saying what may start.

Pure functions over plain data, so it can be tested without a model. A plan is
a list of task specs, each with an id, a goal, what it depends on, a track and
its own budgets. The checks come before anything is stored or run: no cycles,
no unknown dependency, no duplicate id, at most `MAX_TASKS` tasks, and the
total budget within the plan's own ceiling. Nothing here can enable a skill or
grant access; a task still goes through the same agent loop and the same
questions as any other.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Protocol, TypeVar

MAX_TASKS = 8  # tasks in one plan (ADR section 5, invariant 2)
TRACKS = ("script", "tool", "agent")
_ID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
MAX_GOAL = 500
MAX_COMMAND_PARTS = 50


class PlanInvalid(ValueError):
    """The plan cannot be registered; the message goes back to the planner."""


@dataclass(frozen=True)
class TaskSpec:
    task_id: str
    goal: str
    track: str
    skills: tuple[str, ...]
    depends_on: tuple[str, ...]
    max_turns: int
    max_tokens: int
    timeout_s: float
    command: tuple[str, ...] = ()  # a `script` task: the one command, no model
    # what a script task's command needs (an agent asks for what it needs as it goes)
    read: tuple[str, ...] = ()
    write: tuple[str, ...] = ()
    network: bool = False


@dataclass(frozen=True)
class Ceiling:
    """What one plan may add up to."""

    max_turns: int
    max_tokens: int
    timeout_s: (
        float  # sum of the tasks' limits along the longest chain; 0 = no limit
    )


def ceiling_from(cfg) -> Ceiling:
    """The limits of `[agents]` for one plan."""
    return Ceiling(
        cfg.plan_max_turns, cfg.plan_max_tokens, cfg.plan_max_chain_s
    )


def parse(
    raw: object,
    *,
    default_turns: int,
    default_tokens: int,
    default_timeout_s: float,
    max_tasks: int = MAX_TASKS,
) -> list[TaskSpec]:
    """The planner's `tasks` list as specs, with defaults filled in. Anything
    that is not the expected shape is refused, never guessed at."""
    if not isinstance(raw, list) or not raw:
        raise PlanInvalid("tasks must be a non-empty list")
    if len(raw) > max_tasks:
        raise PlanInvalid(f"a plan has at most {max_tasks} tasks")
    specs = []
    for item in raw:
        if not isinstance(item, dict):
            raise PlanInvalid("each task must be an object")
        task_id = item.get("task_id")
        if not isinstance(task_id, str) or not _ID.match(task_id):
            raise PlanInvalid(f"bad task_id {task_id!r}")
        goal = " ".join(str(item.get("goal") or "").split())[:MAX_GOAL]
        if not goal:
            raise PlanInvalid(f"{task_id} has no goal")
        track = item.get("track", "agent")
        if track not in TRACKS:
            raise PlanInvalid(f"{task_id}: track must be one of {TRACKS}")
        command = _strings(item.get("command"))
        if track == "script":
            if not command or len(command) > MAX_COMMAND_PARTS:
                raise PlanInvalid(
                    f"{task_id}: a script task needs a `command` list of "
                    f"1 to {MAX_COMMAND_PARTS} words"
                )
            if len(_strings(item.get("skills"))) != 1:
                raise PlanInvalid(f"{task_id}: a script task names one skill")
        elif command:
            raise PlanInvalid(f"{task_id}: only a script task has a command")
        read, write = _strings(item.get("read")), _strings(item.get("write"))
        network = item.get("network") is True
        if track != "script" and (read or write or network):
            raise PlanInvalid(
                f"{task_id}: only a script task declares read, write or network"
            )
        specs.append(
            TaskSpec(
                task_id,
                goal,
                track,
                _strings(item.get("skills")),
                _strings(item.get("depends_on")),
                _number(item.get("max_turns"), default_turns, int),
                _number(item.get("max_tokens"), default_tokens, int),
                _number(item.get("timeout_s"), default_timeout_s, float),
                command,
                read,
                write,
                network,
            )
        )
    return specs


def _strings(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(
        isinstance(v, str) for v in value
    ):
        raise PlanInvalid("skills and depends_on must be lists of text")
    return tuple(dict.fromkeys(value))


def _number(value: object, default, kind):
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise PlanInvalid("budgets must be numbers")
    if value <= 0:
        raise PlanInvalid("budgets must be positive")
    return kind(value)


def validate(
    specs: Iterable[TaskSpec],
    *,
    ceiling: Ceiling,
    is_available: Callable[[str], bool] = lambda ref: True,
) -> list[TaskSpec]:
    """The specs in an order that respects the dependencies, or PlanInvalid."""
    specs = list(specs)
    by_id: dict[str, TaskSpec] = {}
    for spec in specs:
        if spec.task_id in by_id:
            raise PlanInvalid(f"duplicate task_id {spec.task_id!r}")
        by_id[spec.task_id] = spec
    for spec in specs:
        for dep in spec.depends_on:
            if dep == spec.task_id:
                raise PlanInvalid(f"{spec.task_id} depends on itself")
            if dep not in by_id:
                raise PlanInvalid(f"{spec.task_id} depends on unknown {dep!r}")
        for ref in spec.skills:
            if not is_available(ref):
                raise PlanInvalid(
                    f"{spec.task_id}: no skill {ref!r} is available"
                )
    order = _order(by_id)
    if sum(s.max_turns for s in specs) > ceiling.max_turns:
        raise PlanInvalid(
            f"the plan needs more than {ceiling.max_turns} turns in all"
        )
    if sum(s.max_tokens for s in specs) > ceiling.max_tokens:
        raise PlanInvalid(
            f"the plan needs more than {ceiling.max_tokens} tokens in all"
        )
    if ceiling.timeout_s and longest_chain_s(by_id) > ceiling.timeout_s:
        raise PlanInvalid(
            f"its longest chain of tasks may take more than {ceiling.timeout_s:g} s"
        )
    return [by_id[i] for i in order]


def _order(by_id: Mapping[str, TaskSpec]) -> list[str]:
    """Dependencies first; a cycle is refused (Kahn's algorithm, ties in the
    order the planner gave them, so equal plans give equal orders)."""
    waiting = {i: set(s.depends_on) for i, s in by_id.items()}
    order: list[str] = []
    while waiting:
        ready = [i for i, deps in waiting.items() if not deps]
        if not ready:
            raise PlanInvalid(
                "the tasks depend on each other in a circle: "
                + ", ".join(sorted(waiting))
            )
        for i in ready:
            order.append(i)
            del waiting[i]
        for deps in waiting.values():
            deps.difference_update(ready)
    return order


def longest_chain_s(by_id: Mapping[str, TaskSpec]) -> float:
    """The time the plan takes if every task could run as soon as it is ready."""
    finish: dict[str, float] = {}
    for task_id in _order(by_id):
        spec = by_id[task_id]
        start = max((finish[d] for d in spec.depends_on), default=0.0)
        finish[task_id] = start + spec.timeout_s
    return max(finish.values(), default=0.0)


class _Node(Protocol):
    """What scheduling needs of a task, as proposed (`TaskSpec`) or as stored."""

    @property
    def task_id(self) -> str: ...

    @property
    def depends_on(self) -> tuple[str, ...]: ...


N = TypeVar("N", bound=_Node)


def ready(specs: Iterable[N], status: Mapping[str, str]) -> list[N]:
    """The tasks that may start now: not started, every dependency completed."""
    return [
        s
        for s in specs
        if status.get(s.task_id, "pending") == "pending"
        and all(status.get(d) == "completed" for d in s.depends_on)
    ]


def blocked_by_failure(
    specs: Iterable[N], status: Mapping[str, str]
) -> list[N]:
    """Pending tasks that can never run because something they need failed or
    was cancelled, directly or through a chain."""
    specs = list(specs)
    dead = {i for i, s in status.items() if s in ("failed", "cancelled")}
    found: list[N] = []
    changed = True
    while changed:
        changed = False
        for spec in specs:
            if (
                spec.task_id not in dead
                and status.get(spec.task_id, "pending") == "pending"
                and any(d in dead for d in spec.depends_on)
            ):
                dead.add(spec.task_id)
                found.append(spec)
                changed = True
    return found
