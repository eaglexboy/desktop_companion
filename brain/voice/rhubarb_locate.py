"""Finds the Rhubarb Lip Sync executable to run, when the configured value
(almost always still the default, bare `"rhubarb"`) doesn't resolve via
`PATH`.

Unlike Blender (see `brain.appearance.blender_locate`), Rhubarb is *bundled*
with the Windows installer rather than detected on the user's system
(docs/ADR_WINDOWS_PORT.md "It carries its own Python runtime and packages,
the built overlay with its Qt libraries, Rhubarb and the speech server at a
fixed version."): `deploy/windows/build_installer.ps1` downloads a pinned
Rhubarb release and copies it to `tools\\rhubarb\\rhubarb.exe` under the
staging dir that becomes the installed app's own directory. Nothing on
Windows puts `rhubarb` on `PATH`, so `shutil.which("rhubarb")` is `None`
even once the installer has placed a working binary right next to the app.

This checks every location a working `rhubarb.exe` is predictably found:
`PATH`, next to the running interpreter when the installed app's own
bundled Python runs this (walking a few directories up, since the exact
nesting under the install root isn't fixed), and -- for developers running
from a source checkout -- the local build-staging output of
`build_installer.ps1`, in both its finished (`stage/`) and intermediate
(`build_cache/`) forms, in case only one of the two has been produced so
far."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_BUNDLE_RELATIVE = Path("tools") / "rhubarb" / "rhubarb.exe"


def find_rhubarb(configured: str) -> str | None:
    """`configured` always wins if it resolves via `PATH`. The fallback
    locations below only ever run for the literal, unconfigured default,
    `"rhubarb"` -- a user-supplied path, even a wrong one, is a deliberate
    override and is never second-guessed. Returns None if nothing works,
    same convention as `shutil.which()`."""
    found = shutil.which(configured)
    if found is not None:
        return found
    if os.name != "nt" or configured.strip().lower() != "rhubarb":
        return None
    return _find_on_windows()


def _find_on_windows() -> str | None:
    for candidate in _bundled_next_to_interpreter():
        if candidate.is_file():
            return str(candidate)

    staged = _REPO_ROOT / "deploy" / "windows" / "stage" / _BUNDLE_RELATIVE
    if staged.is_file():
        return str(staged)

    cache_dir = _REPO_ROOT / "deploy" / "windows" / "build_cache"
    # An interrupted or re-run build can leave more than one extracted
    # version in the cache; newest wins, same convention as
    # blender_locate._find_on_windows.
    for extracted in sorted(cache_dir.glob("rhubarb-*"), reverse=True):
        matches = sorted(extracted.glob("Rhubarb-Lip-Sync-*-Windows/rhubarb.exe"))
        if matches:
            return str(matches[0])
    return None


def _bundled_next_to_interpreter() -> list[Path]:
    """The installed app's own bundled Python runs this, somewhere under
    the install root that also holds `tools\\rhubarb\\rhubarb.exe` (both
    copied from the same `stage\\` tree); the exact nesting of the Python
    runtime under that root isn't fixed here, so a few ancestor directories
    of `sys.executable` are all tried."""
    here = Path(sys.executable).resolve().parent
    candidates = []
    for _ in range(5):
        candidates.append(here / _BUNDLE_RELATIVE)
        if here.parent == here:
            break
        here = here.parent
    return candidates
