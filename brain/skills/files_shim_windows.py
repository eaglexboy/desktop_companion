"""Makes a sandboxed Windows run's files broker (`files_windows.py`) invisible
to ordinary skill code (docs/ADR_WINDOWS_PORT.md §2.5, phase 8, spike S4). An
AppContainer process cannot list a directory's contents at all, even one it
was granted (spike S4); this is the other half of the design that lets code
calling `os.listdir` on a granted directory keep working anyway.

Call `install()` once, as early as possible in the sandboxed process. In
production this happens on its own: `WindowsSandboxRunner` writes this
module's own source into the run's `sitecustomize.py`, next to
`net_shim_windows.py`'s, with `install()` appended -- see that module's
docstring, which this mirrors exactly, for how and why. Importing this
module directly is always safe too, on any platform: outside a sandboxed run
(no control-pipe handles in the environment) `install()` does nothing and
returns False.

**Scope.** This patches `os.listdir`, the one call most code (and `glob`,
and plenty of hand-written loops) uses to see a directory's contents.
`os.scandir` and `pathlib.Path.iterdir()` -- which return richer entry
objects, not just names -- are **not** covered; this is a recorded scope
limit, the same kind `net_shim_windows.py` already has for a raw
`socket.socket()`, not an oversight.
"""

from __future__ import annotations

import json
import os
from typing import Any

_PIPE_IN_VAR = "DESKMATE_FILES_PIPE_IN"
_PIPE_OUT_VAR = "DESKMATE_FILES_PIPE_OUT"

_installed = False
_read: Any = None
_write: Any = None
_real_listdir = os.listdir


class BrokerError(OSError):
    """The run's files broker refused or could not serve this listing."""


def install() -> bool:
    """Patches `os.listdir` to go through the run's files broker. Returns
    whether it did -- False outside a sandboxed run, or if this has already
    run once in this process."""
    global _installed
    if (
        _installed
        or _PIPE_IN_VAR not in os.environ
        or _PIPE_OUT_VAR not in os.environ
    ):
        return False
    _installed = True
    os.listdir = _brokered_listdir  # type: ignore[assignment]
    return True


def _channel() -> tuple[Any, Any]:
    global _read, _write
    if _read is None:
        import msvcrt

        read_fd = msvcrt.open_osfhandle(
            int(os.environ[_PIPE_IN_VAR]), os.O_RDONLY
        )
        write_fd = msvcrt.open_osfhandle(
            int(os.environ[_PIPE_OUT_VAR]), os.O_WRONLY
        )
        _read = os.fdopen(read_fd, "rb", buffering=0)
        _write = os.fdopen(write_fd, "wb", buffering=0)
    return _read, _write


def _read_line(read: Any) -> bytes:
    line = b""
    while not line.endswith(b"\n"):
        chunk = read.read(1)
        if not chunk:
            raise BrokerError("the run's files broker closed its connection")
        line += chunk
    return line


def _brokered_listdir(path: Any = ".") -> list[str]:
    read, write = _channel()
    text = os.fspath(path) if path is not None else "."
    write.write((json.dumps({"path": text}) + "\n").encode())
    response = json.loads(_read_line(read))
    if not response.get("ok"):
        raise BrokerError(
            response.get("error", "the run's files broker refused this")
        )
    return response["entries"]


def _uninstall_for_tests() -> None:
    """Test-only: undoes `install()` and forgets the cached channel, so each
    test starts clean. Never called from production code."""
    global _installed, _read, _write
    os.listdir = _real_listdir  # type: ignore[assignment]
    _installed = False
    _read = _write = None
