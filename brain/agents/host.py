"""What a helper is told about the computer it works on, so that it plans for
it. The system's name and processor only: nothing that says whose it is."""

from __future__ import annotations

import functools
import platform


@functools.cache
def computer() -> str:
    """For example "Linux (Ubuntu 26.04 LTS, x86_64)"."""
    system = platform.system() or "an unknown system"
    release = ""
    if system == "Linux":
        try:
            release = platform.freedesktop_os_release().get("PRETTY_NAME", "")
        except OSError:
            pass
    elif system == "Darwin":
        system, release = "macOS", platform.mac_ver()[0]
    elif system == "Windows":
        release = platform.release()
    details = ", ".join(d for d in (release, platform.machine()) if d)
    return f"{system} ({details})" if details else system
