"""Clearing what an agent says it will do before it does anything
(docs/ADR_SKILLS_AND_AGENT_ORCHESTRATION.md, 4.5).

The agent's first move is a plan: steps, each naming a tool and what it may
touch. The companion checks it here. The deterministic checks come first and
alone decide the floor of the oversight level; a model may read a plan that is
large or sensitive, and may only raise the level, never lower it, so a wrong or
manipulated answer cannot make a risky plan quieter.

Oversight tells the agent how often to report and which risk classes need the
user's approval before each step. Nothing here runs anything or grants access:
what a run may touch is still asked about when it runs.
"""

from __future__ import annotations

import json
import posixpath
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

LOW, NORMAL, HIGH = "low", "normal", "high"
LEVELS = (LOW, NORMAL, HIGH)

READ, WRITE, EXEC, NETWORK, CREDENTIALS, IRREVERSIBLE = (
    "read",
    "write",
    "exec",
    "network",
    "credentials",
    "irreversible",
)
TOOLS = ("find_skill", "use_skill", "read_reference", "run", "save")
# What an agent is for. A solo agent does a whole job itself and may turn out to be a planner;
# a planner splits a job into tasks; a worker does one task of a plan and can never plan.
SOLO, PLANNER, WORKER = "solo", "planner", "worker"
ROLES = (SOLO, PLANNER, WORKER)
PLAN_TOOL = "propose_work_plan"


def tools_for(role: str) -> tuple[str, ...]:
    """The only place that says which role may name which tool."""
    if role not in ROLES:
        raise ValueError(f"unknown role {role!r}")
    return TOOLS if role == WORKER else (*TOOLS, PLAN_TOOL)


MAX_STEPS = 20
MAX_TEXT = 200
# A plan using this much of the turns it declared is bumped one level.
CROWDED = 0.8

APPROVE_BEFORE = {
    LOW: (),
    NORMAL: (),
    HIGH: (WRITE, EXEC, NETWORK, CREDENTIALS, IRREVERSIBLE),
}
REPORT_EVERY = {LOW: 0, NORMAL: 3, HIGH: 1}  # 0: only when it is done

Review = Callable[[str, str], Awaitable[str | None]]


class PlanRejected(ValueError):
    """The plan cannot be cleared; the message goes back to the agent."""


@dataclass(frozen=True)
class Oversight:
    level: str
    report_every_steps: int
    approve_before: tuple[str, ...]
    reasons: tuple[str, ...] = field(default=())

    def view(self) -> dict:
        return {
            "level": self.level,
            "report_every_steps": self.report_every_steps,
            "approve_before": list(self.approve_before),
            "reasons": list(self.reasons),
        }


def oversight_for(level: str, reasons: Iterable[str] = ()) -> Oversight:
    return Oversight(
        level, REPORT_EVERY[level], APPROVE_BEFORE[level], tuple(reasons)
    )


def raised(current: Oversight, reason: str) -> Oversight:
    """One level up, never down."""
    index = min(LEVELS.index(current.level) + 1, len(LEVELS) - 1)
    return oversight_for(LEVELS[index], (*current.reasons, reason))


def classes_of(tool: str, step: dict[str, Any] | None = None) -> set[str]:
    """The risk classes of one step."""
    step = step or {}
    found = {READ}
    if tool == "run":
        found.add(EXEC)
    if step.get("network"):
        found.add(NETWORK)
    if step.get("writes"):
        found.add(WRITE)
    if step.get("credentials"):
        found.add(CREDENTIALS)
    if step.get("irreversible"):
        found.add(IRREVERSIBLE)
    return found


def _text(value: object) -> str:
    return " ".join(str(value or "").split())[:MAX_TEXT]


def _paths(value: object) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    return [str(v) for v in value if isinstance(v, str) and v][:20]


def _inside(path: str, area: Path) -> bool:
    try:
        return Path(path).resolve().is_relative_to(area.resolve())
    except (OSError, ValueError):
        return False


def clean_steps(raw: object) -> list[dict[str, Any]]:
    """The steps as plain data: only the fields that are read, bounded."""
    if not isinstance(raw, list) or not raw:
        raise PlanRejected("a plan needs a non-empty list of steps")
    if len(raw) > MAX_STEPS:
        raise PlanRejected(f"a plan has at most {MAX_STEPS} steps")
    steps = []
    for item in raw:
        if not isinstance(item, dict):
            raise PlanRejected("each step must be an object")
        tool = item.get("tool")
        if tool in ("done", "fail"):
            continue  # finishing is not a step of the work: it is what ends the task
        if tool not in TOOLS:
            raise PlanRejected(
                f"unknown tool {tool!r}; the tools are {', '.join(TOOLS)}"
            )
        steps.append(
            {
                "what": _text(item.get("what")),
                "tool": tool,
                "skill": _text(item.get("skill")),
                "network": item.get("network") is True,
                "writes": _paths(item.get("writes")),
                "credentials": item.get("credentials") is True,
                "irreversible": item.get("irreversible") is True,
            }
        )
    if not steps:
        raise PlanRejected("a plan needs a non-empty list of steps")
    return steps


def _in_sandbox_tmp(path: str) -> bool:
    """The sandbox's own /tmp (which holds the task's folder): writing there
    changes nothing of the user's. Always a Linux (bwrap) path, regardless of
    the host this runs on, so normalised as one even on Windows."""
    path = posixpath.normpath(path)
    return path == "/tmp" or path.startswith("/tmp/")


def _under(path: str, places: tuple[str, ...]) -> bool:
    path = posixpath.normpath(path)
    return any(path == p or path.startswith(p + "/") for p in places)


def floor(
    steps: list[dict[str, Any]],
    *,
    max_turns: int,
    working_area: Path,
    own: tuple[str, ...] = (),
) -> Oversight:
    """The least oversight a plan may have, from what it contains. `own`: places in the sandbox that
    are the task's alone, like its /tmp (the companion's own folder, for what it does on its own).
    """
    reasons: list[str] = []
    level = LOW
    for step in steps:
        classes = classes_of(step["tool"], step)
        if classes & {IRREVERSIBLE, CREDENTIALS}:
            level = HIGH
            reasons.append(
                f"{step['what'] or step['tool']}: irreversible or credentials"
            )
        elif any(
            not (
                _in_sandbox_tmp(p) or _inside(p, working_area) or _under(p, own)
            )
            for p in step["writes"]
        ):
            level = HIGH
            reasons.append(
                f"{step['what'] or step['tool']}: writes outside the task's own folder"
            )
        elif classes & {WRITE, EXEC, NETWORK} and level == LOW:
            level = NORMAL
            reasons.append("it writes, runs commands or uses the network")
    if len(steps) >= CROWDED * max_turns and level != HIGH:
        level = NORMAL if level == LOW else HIGH
        reasons.append("the plan uses most of the turns it was given")
    return oversight_for(level, dict.fromkeys(reasons))


async def clear(
    goal: str,
    raw_steps: object,
    *,
    max_turns: int,
    working_area: Path,
    is_available: Callable[[str], bool],
    review: Review | None = None,
    own: tuple[str, ...] = (),
) -> tuple[list[dict[str, Any]], Oversight]:
    """The cleaned steps and their oversight, or PlanRejected. `is_available`
    says whether a named skill is installed and enabled."""
    steps = clean_steps(raw_steps)
    if len(steps) > max_turns:
        raise PlanRejected(
            f"{len(steps)} steps do not fit in {max_turns} turns"
        )
    searched = False
    for step in steps:
        searched = searched or step["tool"] == "find_skill"
        if step["skill"] and not is_available(step["skill"]):
            if not searched:
                raise PlanRejected(f"no skill {step['skill']!r} is available")
            # A skill's id is only known once the search has answered, so a step after the search
            # cannot name it yet; it is checked when the skill is loaded and run.
            step["skill"] = ""
    oversight = floor(
        steps, max_turns=max_turns, working_area=working_area, own=own
    )
    if review is not None and (
        oversight.level != LOW or len(steps) > MAX_STEPS // 2
    ):
        summary = "; ".join(
            f"{s['tool']}: {s['what']}" for s in steps if s["what"]
        )
        try:
            verdict = await review(goal, summary)
        # a flaky reviewer leaves the floor as it is
        except Exception:  # noqa: BLE001
            verdict = None
        if verdict == "raise" and oversight.level != HIGH:
            oversight = raised(oversight, "the reviewer asked for more care")
    return steps, oversight


_REVIEW = (
    "A user asked: {goal}\nAn assistant plans these steps: {plan}\n"
    "Does the plan match what the user asked and stay within it? Reply with "
    'JSON only: {{"verdict": "ok"}} or {{"verdict": "raise"}} if it goes '
    "beyond the request or touches something sensitive."
)


def reviewer(chat: Callable[[str, int], Awaitable[str]]) -> Review:
    """A review by a small model. Only the word `raise` has any effect."""

    async def review(goal: str, plan: str) -> str | None:
        raw = await chat(_REVIEW.format(goal=goal[:500], plan=plan[:1500]), 30)
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        verdict = json.loads(match.group(0)).get("verdict") if match else None
        return verdict if verdict == "raise" else None

    return review
