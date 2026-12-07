"""What a failed sandboxed command looked for and could not see.

The audit trace (brain/skills/trace.py) records every file a command tried to
open or look at. The ones it was refused or told do not exist, but that *are*
there on this computer, are what the sandbox hid from it: the useful part of
"why did that fail". Files that are missing everywhere are noise (programs probe
for many), as are the places the sandbox provides itself.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path

_ERRORS = ("ENOENT", "EACCES", "EPERM")
_EVENTS = ("file.open", "file.lookup")
# The sandbox has its own of these, or all of them; programs probe /etc and /run, which are never grantable.
_OWN = (
    "/proc", "/sys", "/dev", "/tmp", "/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64",
    "/etc", "/run",
)  # fmt: skip
MAX_SEEN = 500  # distinct misses kept per run
MAX_REPORTED = 8


class Misses:
    """Collects a run's refused and not-found accesses as the trace records them."""

    def __init__(self) -> None:
        self._paths: dict[str, None] = {}

    def note(self, event: str, fields: Mapping[str, object]) -> None:
        path = fields.get("path")
        if (
            event in _EVENTS
            and fields.get("error") in _ERRORS
            and isinstance(path, str)
            and len(self._paths) < MAX_SEEN
        ):
            self._paths.setdefault(path)

    def hidden(self, shown: Iterable[Path]) -> tuple[str, ...]:
        """The misses that exist here and are not under anything the run was
        `shown`: at most a few, a folder standing for what is inside it."""
        shown = [Path(p) for p in shown]
        found: list[Path] = []
        for text in sorted(self._paths, key=lambda p: (p.count("/"), p)):
            path = Path(text)
            if not path.is_absolute() or ".." in path.parts:
                continue
            if any(path.is_relative_to(o) for o in _OWN):
                continue
            if any(path.is_relative_to(s) for s in shown):
                continue
            if any(path.is_relative_to(f) for f in found):
                continue
            try:
                if not path.exists():
                    continue
            except OSError:
                continue
            found.append(path)
            if len(found) == MAX_REPORTED:
                break
        return tuple(str(p) for p in found)
