"""The question gate of an idle run.

While the companion works on its own nobody is there to answer a question, so
the approval desk (brain/skills/approval.py) asks this gate instead of the user.
The gate is a context variable set for the one task that is an idle run: it is
seen by everything that task starts, and by nothing else.
"""

from __future__ import annotations

import contextvars
from collections.abc import Callable

# Takes the Question, returns an Answer. Typed loosely: approval.py imports this module.
Gate = Callable[..., object]

_gate: contextvars.ContextVar[Gate | None] = contextvars.ContextVar(
    "idle_gate", default=None
)


def current() -> Gate | None:
    return _gate.get()


def install(gate: Gate | None) -> contextvars.Token:
    return _gate.set(gate)
