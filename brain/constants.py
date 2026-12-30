"""Constants shared across the project. Standard library only: the resource sidecar imports this."""

from __future__ import annotations

import os
from pathlib import Path

# Storage sizes in bytes. Binary (1024-based), so KILOBYTE is a KiB, MEGABYTE a MiB, and so on.
KILOBYTE = 1024
MEGABYTE = 1024 * KILOBYTE
GIGABYTE = 1024 * MEGABYTE
TERABYTE = 1024 * GIGABYTE


def deskmate_config_dir() -> Path:
    """Where config.toml, auth_token and status.env live: one resolver for
    the brain, the Admin app and the sidecar (docs/ADR_WINDOWS_PORT.md §2.6).
    `%LOCALAPPDATA%\\deskmate` on Windows -- what the overlay already asks Qt
    for (`GenericConfigLocation`) -- `$XDG_CONFIG_HOME/deskmate` elsewhere."""
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
        if not base:
            raise RuntimeError("%LOCALAPPDATA% is not set")
        return Path(base) / "deskmate"
    xdg_config_home = os.environ.get(
        "XDG_CONFIG_HOME", str(Path.home() / ".config")
    )
    return Path(xdg_config_home) / "deskmate"


def deskmate_log_dir() -> Path:
    """Where every process's rotating application log lives
    (docs/ADR_WINDOWS_PORT.md §2.8): `%LOCALAPPDATA%\\deskmate\\logs\\` on
    Windows, which has no journal a service manager fills in for it; kept
    the same on Linux too, as a plain file alongside whatever systemd's
    journal already captures from each unit's stdout."""
    return deskmate_config_dir() / "logs"
