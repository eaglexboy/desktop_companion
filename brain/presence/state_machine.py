"""The platform-neutral half of presence: three states folded from four
signals, with no I/O of any kind. Each platform source (linux_kde, windows)
feeds this the same `PresenceSignals` shape; this module has no idea where
they came from.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum


class PresenceState(StrEnum):
    ACTIVE = "User_Active"
    IDLE = "User_Idle"
    AWAY = "User_Away"


@dataclass(frozen=True)
class PresenceSignals:
    screensaver_active: bool
    locked_hint: bool
    idle_hint: bool
    seconds_since_activity: float


TransitionCallback = Callable[[PresenceState, PresenceState], Awaitable[None]]


class PresenceStateMachine:
    """Folds (screensaver_active, locked_hint, idle_hint,
    seconds_since_activity) into one of three states:

    * User_Away: screensaver active, session locked, or "display sleeping"
      -- the last of which has no separate signal of its own on Linux, so
      login1's own IdleHint (its documented meaning is session-controller-
      managed idle, typically tied to triggering a screen/suspend action) is
      used as that proxy rather than inventing a fourth input. On Windows
      there is no separate "display sleeping" signal either, so that source
      never sets idle_hint on its own and leans on locked_hint instead.
    * User_Idle: none of the above, but no window/pointer-change activity
      for > idle_after_s.
    * User_Active: otherwise.

    Pure and I/O-free so the full transition table is unit-testable without
    touching any platform API.
    """

    def __init__(
        self,
        idle_after_s: float,
        on_transition: TransitionCallback | None = None,
    ) -> None:
        self._idle_after_s = idle_after_s
        self._on_transition = on_transition
        self._state = PresenceState.ACTIVE

    @property
    def state(self) -> PresenceState:
        return self._state

    def _compute(self, signals: PresenceSignals) -> PresenceState:
        if (
            signals.screensaver_active
            or signals.locked_hint
            or signals.idle_hint
        ):
            return PresenceState.AWAY
        if signals.seconds_since_activity > self._idle_after_s:
            return PresenceState.IDLE
        return PresenceState.ACTIVE

    async def update(self, signals: PresenceSignals) -> PresenceState:
        new_state = self._compute(signals)
        if new_state != self._state:
            old_state = self._state
            self._state = new_state
            if self._on_transition is not None:
                await self._on_transition(old_state, new_state)
        return self._state
