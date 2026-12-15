"""Finds the Blender executable to run, when the configured value (almost
always still the default, bare `"blender"`) doesn't resolve via `PATH`.

This matters on Windows specifically: Blender's own installer does not add
itself to `PATH` (unlike most Linux distributions, where `blender` is just
there once installed), so `shutil.which("blender")` -- and therefore a bare
`asyncio.create_subprocess_exec("blender", ...)`, which does its own PATH
search the same way -- finds nothing even on a perfectly normal install.
Confirmed live on this dev machine: Blender 5.2 installed via its official
Windows installer, `shutil.which("blender")` is `None`, and
`asyncio.create_subprocess_exec("blender", "--version")` raises
`FileNotFoundError [WinError 2]`.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path


def find_blender(configured: str) -> str | None:
    """`configured` always wins if it resolves via `PATH`. The Windows
    fallback below only ever runs for the literal, unconfigured default,
    `"blender"` -- a user-supplied path, even a wrong one, is a deliberate
    override and is never second-guessed by silently substituting a
    different Blender install found elsewhere; it just fails exactly as it
    would have before this module existed. Returns None if nothing works,
    same convention as `shutil.which()`, so existing "blender is not on
    PATH" call sites need no new None-handling."""
    found = shutil.which(configured)
    if found is not None:
        return found
    if os.name != "nt" or configured.strip().lower() != "blender":
        return None
    return _find_on_windows()


def _find_on_windows() -> str | None:
    program_files = os.environ.get("ProgramFiles", r"C:\Program Files")
    base = Path(program_files) / "Blender Foundation"
    if not base.is_dir():
        return None
    # An upgrade that didn't clean up the old version can leave more than
    # one installed; "Blender 4.2", "Blender 5.2", ... sorts correctly as
    # plain text for any version this project targets, so the newest wins.
    candidates = sorted(base.glob("Blender */blender.exe"), reverse=True)
    return str(candidates[0]) if candidates else None
