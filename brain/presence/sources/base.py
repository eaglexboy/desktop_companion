"""The interface every presence source implements, whatever platform API it
wraps. `brain.main` picks the one concrete class for the platform it is
running on; nothing else in the daemon imports a platform-specific source
module -- it depends on this Protocol instead (see ADR_WINDOWS_PORT.md 2.2:
platform code behind a small interface, one file per platform)."""

from __future__ import annotations

from typing import Protocol

from brain.presence.state_machine import PresenceState


class PresenceSource(Protocol):
    """Awaiting `run()` runs the source until its task is cancelled, pushing
    `WindowState`/`ScreenInfo` updates to the `on_update` callback it was
    constructed with and tracking `PresenceState` via `.state`, exactly like
    both concrete sources (`sources.linux_kde.LinuxKdeDesktopSource`,
    `sources.windows.WindowsDesktopSource`) already do."""

    @property
    def state(self) -> PresenceState: ...

    async def run(self) -> None: ...
