"""Tests for brain.presence.state_machine: the pure PresenceStateMachine's
full transition table. No I/O of any kind, so these run on every platform
unconditionally -- see test_linux_kde_source.py and test_windows_presence.py
for the platform-specific sources that feed it.
"""

from __future__ import annotations

import pytest

from brain.presence.state_machine import (
    PresenceSignals,
    PresenceState,
    PresenceStateMachine,
)


def _signals(
    *, screensaver=False, locked=False, idle_hint=False, seconds=0.0
) -> PresenceSignals:
    return PresenceSignals(
        screensaver_active=screensaver,
        locked_hint=locked,
        idle_hint=idle_hint,
        seconds_since_activity=seconds,
    )


@pytest.mark.asyncio
async def test_starts_active():
    machine = PresenceStateMachine(idle_after_s=600)
    assert machine.state == PresenceState.ACTIVE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "signals,expected",
    [
        (_signals(), PresenceState.ACTIVE),
        (_signals(seconds=599), PresenceState.ACTIVE),
        (_signals(seconds=601), PresenceState.IDLE),
        (_signals(screensaver=True), PresenceState.AWAY),
        (_signals(locked=True), PresenceState.AWAY),
        (_signals(idle_hint=True), PresenceState.AWAY),
        # Away takes priority over a simultaneous idle-timeout condition.
        (_signals(screensaver=True, seconds=9999), PresenceState.AWAY),
        (_signals(locked=True, screensaver=True), PresenceState.AWAY),
    ],
)
async def test_full_transition_table(signals, expected):
    machine = PresenceStateMachine(idle_after_s=600)
    assert await machine.update(signals) == expected


@pytest.mark.asyncio
async def test_on_transition_fires_only_on_actual_state_change():
    transitions = []

    async def on_transition(old, new):
        transitions.append((old, new))

    machine = PresenceStateMachine(
        idle_after_s=600, on_transition=on_transition
    )
    await machine.update(_signals())  # still Active, no transition
    assert transitions == []

    await machine.update(_signals(locked=True))  # Active -> Away
    assert transitions == [(PresenceState.ACTIVE, PresenceState.AWAY)]

    await machine.update(_signals(locked=True))  # still Away, no transition
    assert transitions == [(PresenceState.ACTIVE, PresenceState.AWAY)]

    await machine.update(_signals())  # Away -> Active
    assert transitions == [
        (PresenceState.ACTIVE, PresenceState.AWAY),
        (PresenceState.AWAY, PresenceState.ACTIVE),
    ]


@pytest.mark.asyncio
async def test_idle_to_away_and_back_to_idle_not_active():
    """Going Idle -> Away -> (signal clears) should land back on whatever
    the idle-timeout condition alone implies (Idle), not jump straight to
    Active just because the Away-specific signal cleared."""
    machine = PresenceStateMachine(idle_after_s=600)
    await machine.update(_signals(seconds=601))
    assert machine.state == PresenceState.IDLE
    await machine.update(_signals(locked=True, seconds=601))
    assert machine.state == PresenceState.AWAY
    await machine.update(_signals(seconds=601))
    assert machine.state == PresenceState.IDLE
