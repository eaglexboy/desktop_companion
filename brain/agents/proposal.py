"""A planner's proposed work plan: checked, cleared as a whole, asked about once
if it is risky, and written to the task store (docs/ADR_SKILLS_AND_AGENT_ORCHESTRATION.md,
section 5.1). Nothing here runs a task: the plan runner starts them.

The checks are fixed rules; a model only ever *raises* the care taken (the reviewer).
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from brain.agents import dag
from brain.agents import plan as planning
from brain.agents.store import Task, TaskStore
from brain.config import AgentsConfig
from brain.messages import message, ui
from brain.skills.approval import Question

MAX_SUMMARY = 300


@dataclass(frozen=True)
class Cleared:
    summary: str
    specs: tuple[dag.TaskSpec, ...]  # dependencies first
    oversight: planning.Oversight
    chain_s: float  # the longest chain of dependent tasks, at their time limits


def _steps_of(raw_task: dict, spec: dag.TaskSpec) -> list[dict[str, Any]]:
    """What a task says it will do. A task that says nothing may still run
    commands, so it counts as one command: a plan is never below `normal`."""
    declared = raw_task.get("steps")
    if spec.track == "script":
        declared = None  # what it needs is what it declares, not what it says
    if declared:
        steps = planning.clean_steps(declared)
    else:
        steps = [
            {
                "what": spec.goal,
                "tool": "run",
                "skill": spec.skills[0] if spec.skills else "",
                "network": spec.network,
                "writes": list(spec.write),
                "credentials": False,
                "irreversible": False,
            }
        ]
    return steps


async def clear(
    raw: dict[str, Any],
    *,
    cfg: AgentsConfig,
    working_area: Path,
    is_available: Callable[[str], bool],
    review: planning.Review | None = None,
) -> Cleared:
    """The plan as ordered specs and its oversight, or PlanInvalid /
    PlanRejected with a reason the planner can act on."""
    summary = " ".join(str(raw.get("summary") or "").split())[:MAX_SUMMARY]
    if not summary:
        raise dag.PlanInvalid("the plan needs a `summary`")
    items = raw.get("tasks")
    specs = dag.parse(
        items,
        default_turns=cfg.max_turns,
        default_tokens=cfg.max_tokens,
        default_timeout_s=cfg.timeout_s,
        max_tasks=cfg.plan_max_tasks,
    )
    ordered = dag.validate(
        specs, ceiling=dag.ceiling_from(cfg), is_available=is_available
    )
    raw_by_id = {i["task_id"]: i for i in items or []}
    steps: list[dict[str, Any]] = []
    for spec in ordered:
        for step in _steps_of(raw_by_id[spec.task_id], spec):
            if step["skill"] and not is_available(step["skill"]):
                raise planning.PlanRejected(
                    f"{spec.task_id}: no skill {step['skill']!r} is available"
                )
            steps.append(step)
    oversight = planning.floor(
        steps,
        max_turns=sum(s.max_turns for s in ordered),
        working_area=working_area,
    )
    if review is not None and oversight.level != planning.HIGH:
        listing = "; ".join(f"{s.task_id}: {s.goal}" for s in ordered)
        try:
            verdict = await review(summary, listing)
        except (
            Exception
        ):  # noqa: BLE001 -- a flaky reviewer leaves the floor as it is
            verdict = None
        if verdict == "raise":
            oversight = planning.raised(
                oversight, "the reviewer asked for more care"
            )
    by_id = {s.task_id: s for s in ordered}
    return Cleared(
        summary,
        tuple(ordered),
        oversight,
        dag.longest_chain_s(by_id),
    )


def register(
    store: TaskStore, cleared: Cleared, parent: Task
) -> tuple[str, dict[str, str]]:
    """Writes the plan and its tasks (all pending) and returns the plan's id
    and the stored id of each of the planner's task names."""
    plan_id = f"plan_{secrets.token_hex(4)}"
    store.create_plan(
        plan_id,
        cleared.summary,
        len(cleared.specs),
        cleared.oversight.view(),
    )
    stored: dict[str, str] = {}
    for spec in cleared.specs:  # dependencies first, so their ids exist
        stored[spec.task_id] = f"task_{secrets.token_hex(4)}"
        store.create(
            stored[spec.task_id],
            spec.goal,
            max_turns=spec.max_turns,
            max_tokens=spec.max_tokens,
            timeout_s=spec.timeout_s,
            priority=parent.priority,
            skills=spec.skills,
            plan_id=plan_id,
            parent_task_id=parent.task_id,
            depends_on=tuple(stored[d] for d in spec.depends_on),
            track=spec.track,
            command=spec.command,
            access={
                "read": list(spec.read),
                "write": list(spec.write),
                "network": spec.network,
            },
        )
    return plan_id, stored


def graph(cleared: Cleared, stored: dict[str, str]) -> list[dict]:
    return [
        {
            "task_id": stored[s.task_id],
            "name": s.task_id,
            "track": s.track,
            "depends_on": [stored[d] for d in s.depends_on],
        }
        for s in cleared.specs
    ]


# The fixed words of an oversight reason (plan.py). The reason is stored and
# read by the model in English; only the question shows it in another language.
_REASONS = (
    "irreversible",
    "writes_outside",
    "acts",
    "most_turns",
    "reviewer",
)


def _shown_reason(reason: str) -> str:
    for name in _REASONS:
        english = message("en", f"ask.reason.{name}")
        if reason.endswith(english):  # a step's own words may come first
            return reason.removesuffix(english) + ui(f"ask.reason.{name}")
    return reason


class PlanProposer:
    """What `Dependencies.propose` is: the planner's `propose_work_plan` call."""

    def __init__(
        self,
        get_config: Callable[[], AgentsConfig],
        store: TaskStore,
        ask: Callable[[Question], Awaitable[Any]],
        is_available: Callable[[str], bool],
        review: planning.Review | None = None,
    ) -> None:
        self._cfg = get_config
        self._store = store
        self._ask = ask
        self._is_available = is_available
        self._review = review

    async def __call__(self, run: Any, action: dict[str, Any]) -> str:
        cleared = await clear(
            action,
            cfg=self._cfg(),
            working_area=run.working_area,
            is_available=self._is_available,
            review=self._review,
        )
        if cleared.oversight.level == planning.HIGH:
            answer = await self._ask(
                Question(
                    kind="task",
                    skill="",
                    title=ui("ask.plan.title"),
                    lines=(
                        ui("ask.plan.summary", summary=cleared.summary),
                        *(f"- {s.goal[:120]}" for s in cleared.specs[:8]),
                        *map(_shown_reason, cleared.oversight.reasons[:3]),
                    ),
                )
            )
            if not answer.allowed:
                raise planning.PlanRejected("the user declined the plan")
        plan_id, stored = register(self._store, cleared, run.task)
        run.hand_off(plan_id)
        return json.dumps(
            {
                "plan_id": plan_id,
                "status": "accepted",
                "oversight": cleared.oversight.level,
                "longest_chain_s": cleared.chain_s,
                "execution_graph": graph(cleared, stored),
            }
        )
