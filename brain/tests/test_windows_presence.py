"""Tests for brain.presence.sources.windows: the pure coordinate-conversion
math (ADR_WINDOWS_PORT.md 2.4 explicitly asks for "unit tests, including two
monitors at different scales" -- ToQtCoordinate/to_qt_rect below are exactly
that, and need no DLL, so they run on every platform), plus live integration
tests against the real Win32 APIs, skipped everywhere but Windows (this
project's CI runs a windows-latest job specifically so these are not
skipped in practice -- see .github/workflows/tests.yml).
"""

from __future__ import annotations

import asyncio
import subprocess
import sys

import pytest

from brain.presence.placement import Rect
from brain.presence.sources.windows import to_qt_coordinate, to_qt_rect

pytestmark_win = pytest.mark.skipif(
    sys.platform != "win32", reason="needs real Win32 APIs"
)


# --- pure coordinate conversion: no DLL, runs on any platform ---------------


def test_to_qt_coordinate_at_100_percent_scale_is_unchanged():
    assert to_qt_coordinate(2500, 1920, 1.0) == 2500


def test_to_qt_coordinate_scales_the_offset_from_origin():
    # A monitor starting at physical x=1920, scaled 150%: a point 580px
    # into it lands 580/1.5 ~= 387 scaled px into it, origin unmoved.
    assert to_qt_coordinate(2500, 1920, 1.5) == 1920 + 387


def test_to_qt_rect_two_monitors_different_scales():
    # Primary: 100% scale, physical == scaled.
    primary_physical = Rect(0, 0, 2560, 1440)
    assert to_qt_rect(primary_physical, (0, 0), 1.0) == primary_physical

    # Secondary, placed to the right of the primary, physically
    # 2560x1440 but running at 150% scale: its own origin stays put, only
    # its extent (and any offset within it) shrinks.
    secondary_physical = Rect(2560, 0, 2560, 1440)
    scaled = to_qt_rect(secondary_physical, (2560, 0), 1.5)
    assert scaled == Rect(2560, 0, 1707, 960)

    # A window on the secondary monitor, 100px into it on each axis: the
    # offset from *that* monitor's own origin shrinks the same way.
    window_physical = Rect(2660, 100, 400, 300)
    scaled_window = to_qt_rect(window_physical, (2560, 0), 1.5)
    assert scaled_window == Rect(2560 + 67, 67, 267, 200)


# --- live Win32 integration: skipped everywhere but Windows ----------------


@pytestmark_win
def test_enumerate_monitors_finds_at_least_one_real_monitor():
    from brain.presence.sources.windows import WindowsDesktopSource

    src = WindowsDesktopSource(idle_after_s=600, on_update=lambda *a: None)
    monitors = src._enumerate_monitors()
    assert monitors
    for m in monitors:
        assert m.physical_rect.w > 0
        assert m.physical_rect.h > 0
        assert m.scale > 0


@pytestmark_win
def test_idle_seconds_is_a_sane_nonnegative_float():
    from brain.presence.sources.windows import WindowsDesktopSource

    src = WindowsDesktopSource(idle_after_s=600, on_update=lambda *a: None)
    assert src._idle_seconds() >= 0.0


@pytestmark_win
@pytest.mark.asyncio
async def test_run_delivers_an_update_on_real_foreground_change():
    from brain.presence.sources.windows import WindowsDesktopSource

    updates: list[tuple] = []

    async def on_update(window, screens):
        updates.append((window, screens))

    src = WindowsDesktopSource(idle_after_s=600, on_update=on_update)
    task = asyncio.create_task(src.run())
    try:
        await asyncio.sleep(1.0)
        assert len(updates) >= 1  # the initial poll at thread start

        # a test helper process, started once
        proc = subprocess.Popen(["notepad.exe"])  # noqa: ASYNC220
        try:
            await asyncio.sleep(1.5)  # foreground change + 100ms debounce
            assert len(updates) >= 2
            window, screens = updates[-1]
            assert screens  # at least the real monitor(s) this machine has
            assert window is not None
            assert window.rect.w > 0 and window.rect.h > 0
        finally:
            proc.terminate()
            await asyncio.sleep(0.5)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytestmark_win
@pytest.mark.asyncio
async def test_wtssession_change_lock_and_unlock_update_state():
    """Injects the exact message WM_WTSSESSION_CHANGE delivers on a real
    lock/unlock, rather than actually locking the session -- doing that for
    real would be disruptive on a remote/CI machine. This exercises the
    same _wndproc code path a real lock message would."""
    from brain.presence.sources.windows import (
        _WM_WTSSESSION_CHANGE,
        _WTS_SESSION_LOCK,
        _WTS_SESSION_UNLOCK,
        WindowsDesktopSource,
    )
    from brain.presence.state_machine import PresenceState

    src = WindowsDesktopSource(idle_after_s=600, on_update=lambda *a: None)
    task = asyncio.create_task(src.run())
    try:
        await asyncio.sleep(0.5)
        assert src.state == PresenceState.ACTIVE

        src._wndproc(
            src._message_hwnd, _WM_WTSSESSION_CHANGE, _WTS_SESSION_LOCK, 0
        )
        await asyncio.sleep(0.3)
        assert src._locked_hint is True
        assert src.state == PresenceState.AWAY

        src._wndproc(
            src._message_hwnd, _WM_WTSSESSION_CHANGE, _WTS_SESSION_UNLOCK, 0
        )
        await asyncio.sleep(0.3)
        assert src._locked_hint is False
        assert src.state != PresenceState.AWAY
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
