"""Asking the user (docs/ADR_SKILLS_AND_AGENT_ORCHESTRATION.md, "Permission
Pre-Approval Flow").

A question is sent to the overlay, which shows it with buttons. The user answers
with a click, or by typing the answer into the companion's input bar; both come
back over the same authenticated socket. Nothing said aloud or written by a
model reaches `answer` or `answer_typed`.

A question waits for as long as it takes. It ends unanswered, which is a no,
only if what asked it is cancelled or the daemon stops; anything that goes wrong
is a no too. The time limit of the task that asked stops meanwhile
(brain/skills/work_clock.py).

An overlay that connects (or reconnects) while a question is open is sent it.
Every question and answer goes into the skill audit log; a question that cannot
be recorded is not asked.
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from brain.constants import MEGABYTE
from brain.idle import gate as idle_gate
from brain.language import is_rtl
from brain.locales import words
from brain.messages import interface_language, templates, ui
from brain.skills.limits import ExcessRequest
from brain.skills.work_clock import waiting_for_user

logger = logging.getLogger("deskmate.skills")

ALLOW_ONCE = "allow_once"
ALWAYS_ALLOW = "always_allow"
DENY = "deny"
DECISIONS = (ALLOW_ONCE, ALWAYS_ALLOW, DENY)

# A typed "yes" counts only once the question has been up this long: one typed
# just as it appeared was meant for something else. A "no" always counts.
TYPED_ARM_S = 1.0
MAX_PENDING = (
    20  # further questions are refused: a flood is not to be clicked through
)
MAX_LINE = 1000

REQUEST_EVENT = "agent_permission_request"
RESOLVED_EVENT = "agent_permission_resolved"


# The whole message, nothing less: "yes, and tell me a joke" is conversation.
# A no is looked for first: words that mean yes in one language and no in
# another must never allow anything.
_TYPED = {
    decision: frozenset(words("answers", decision))
    for decision in (DENY, ALLOW_ONCE, ALWAYS_ALLOW)
}


def read_answer(text: str) -> str | None:
    """The decision a message gives, or None when it is not simply an answer."""
    if "?" in text:
        return None
    plain = " ".join(re.sub(r"[.,!¡]", " ", text.casefold()).split())
    plain = plain.replace("\u2019", "'")
    return next((d for d, said in _TYPED.items() if plain in said), None)


@dataclass(frozen=True)
class Question:
    kind: str  # "access", "task", "memory" or "test"
    skill: str
    title: str
    lines: tuple[str, ...]  # exactly what a yes would allow
    choices: tuple[str, ...] = (ALLOW_ONCE, DENY)
    # What a yes to an "access" question allows, as (tool, target) pairs, and the version of the skill's
    # files it was asked about: structured, for an idle run, which records or checks them instead of asking.
    items: tuple[tuple[str, str], ...] = ()
    version: str = ""


@dataclass(frozen=True)
class Answer:
    decision: str
    how: str  # "clicked", "typed", "cancelled", "shutdown", "too_many"

    @property
    def allowed(self) -> bool:
        return self.decision != DENY


def printable(text: str) -> str:
    """One line, with nothing that could hide or rearrange what is shown (a
    file name may hold newlines or right-to-left overrides)."""
    shown = "".join(
        c if c.isprintable() else f"\\u{ord(c):04x}" for c in str(text)
    )
    if len(shown) <= MAX_LINE:
        return shown
    half = MAX_LINE // 2  # keep both ends: the end of a path says the most
    return f"{shown[:half]} ... {shown[-half:]}"


@dataclass
class _Pending:
    question: Question
    answered: asyncio.Future[tuple[str, str]]  # (decision, how)
    asked_at: float
    language: str  # of the question's own words, so its buttons match them


Send = Callable[[str, dict[str, Any]], Awaitable[None]]
Record = Callable[..., None]  # record(event, **fields)


class ApprovalDesk:
    """The questions waiting for the user. `send(type, payload)` delivers to
    every connected overlay."""

    def __init__(
        self, send: Send, record: Record, *, typed_arm_s: float = TYPED_ARM_S
    ) -> None:
        self._send = send
        self._record = record
        self._typed_arm = typed_arm_s
        self._pending: dict[str, _Pending] = {}
        self._closed = False

    def _payload(self, request_id: str, pending: _Pending) -> dict[str, Any]:
        q = pending.question
        return {
            "request_id": request_id,
            "kind": q.kind,
            "skill_id": printable(q.skill),
            "title": printable(q.title),
            "lines": [printable(line) for line in q.lines],
            "choices": list(q.choices),
            "labels": templates(pending.language, "overlay.prompt."),
            "rtl": is_rtl(pending.language),
        }

    def pending(self) -> list[dict[str, Any]]:
        """The open questions, for an overlay that has just connected."""
        return [self._payload(i, p) for i, p in self._pending.items()]

    async def ask(self, question: Question) -> Answer:
        if self._closed:
            return Answer(DENY, "shutdown")
        if (gate := idle_gate.current()) is not None:
            # An idle run: nobody is there, so nothing is shown and nothing waits.
            return gate(question)  # type: ignore[return-value]
        if len(self._pending) >= MAX_PENDING:
            self._record(
                "permission.refused",
                skill=question.skill,
                reason="too many questions are already waiting",
            )
            return Answer(DENY, "too_many")
        request_id = secrets.token_urlsafe(16)
        self._record(
            "permission.asked",
            request=request_id,
            kind=question.kind,
            skill=question.skill,
            title=question.title,
            lines=list(question.lines),
            choices=list(question.choices),
        )
        pending = _Pending(
            question,
            asyncio.get_running_loop().create_future(),
            time.monotonic(),
            interface_language(),
        )
        self._pending[request_id] = pending
        decision, how = DENY, "cancelled"
        try:
            with waiting_for_user():
                await self._deliver(
                    REQUEST_EVENT, self._payload(request_id, pending)
                )
                decision, how = await pending.answered
        finally:
            self._pending.pop(request_id, None)
            self._record(
                "permission.answered",
                request=request_id,
                skill=question.skill,
                decision=decision,
                how=how,
            )
            await asyncio.shield(
                self._deliver(
                    RESOLVED_EVENT,
                    {
                        "request_id": request_id,
                        "decision": decision,
                        "how": how,
                    },
                )
            )
        return Answer(decision, how)

    async def _deliver(self, event: str, payload: dict[str, Any]) -> None:
        try:
            await self._send(event, payload)
        except Exception:
            logger.exception("could not send %s to the overlay", event)

    def answer(
        self, request_id: str, decision: str, how: str = "clicked"
    ) -> bool:
        """The user's answer. False if there is no such open question or it did
        not offer that choice; the first answer is the one that counts."""
        pending = self._pending.get(request_id)
        if (
            pending is None
            or pending.answered.done()
            or (decision != DENY and decision not in pending.question.choices)
        ):
            logger.warning("ignoring an answer that fits no open question")
            return False
        pending.answered.set_result((decision, how))
        return True

    def answer_typed(self, text: str) -> str | None:
        """A message the user typed, as an answer to the question that has been
        waiting longest (the one on screen). "answered" if it was one,
        "not_offered" if it asked for a choice that question does not have, and
        None if the message is ordinary conversation."""
        decision = read_answer(text)
        oldest = next(
            ((i, p) for i, p in self._pending.items() if not p.answered.done()),
            None,
        )
        if decision is None or oldest is None:
            return None
        request_id, pending = oldest
        if (
            decision != DENY
            and time.monotonic() - pending.asked_at < self._typed_arm
        ):
            return None
        if decision != DENY and decision not in pending.question.choices:
            return "not_offered"
        self.answer(request_id, decision, "typed")
        return "answered"

    def close(self) -> None:
        """The daemon is stopping: every open question is a no."""
        self._closed = True
        for pending in self._pending.values():
            if not pending.answered.done():
                pending.answered.set_result((DENY, "shutdown"))

    async def approve_excess(self, request: ExcessRequest) -> bool:
        """The resource governor's question (brain/skills/limits.py)."""

        def mb(value: int) -> str:
            return f"{value / MEGABYTE:,.0f} MB"

        answer = await self.ask(
            Question(
                kind="memory",
                skill=request.label,
                title=ui("ask.memory.title", skill=request.label),
                lines=(
                    ui("ask.memory.using", used=mb(request.used_bytes)),
                    ui(
                        "ask.memory.raise",
                        cap=mb(request.cap_bytes),
                        new_cap=mb(request.new_cap_bytes),
                    ),
                    ui("ask.memory.deny"),
                ),
            )
        )
        return answer.allowed
