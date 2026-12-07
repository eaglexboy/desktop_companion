"""The user's own words for the turn being handled, for what only they may
grant. A task is started by the companion's model, but what the user allowed
along with the request ("you can read my Documents folder") comes from their
message, never from anything the model wrote. The pipeline sets this at the
start of a turn; a skill handler may read it.
"""

from __future__ import annotations

import contextvars
from dataclasses import dataclass


@dataclass(frozen=True)
class UserRequest:
    text: str
    spoken: bool  # said aloud rather than typed


_current: contextvars.ContextVar[UserRequest | None] = contextvars.ContextVar(
    "user_request", default=None
)


def set_request(text: str, *, spoken: bool) -> None:
    _current.set(UserRequest(text, spoken))


def current_request() -> UserRequest | None:
    return _current.get()
