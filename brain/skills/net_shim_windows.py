"""Makes a sandboxed Windows run's network broker (`network_windows.py`)
invisible to ordinary skill code (docs/ADR_WINDOWS_PORT.md, "phase 8,
network-access design"). A bare AppContainer process cannot open a socket of
its own at all (spike S3); this is the other half of the design that lets
code written against the real `socket` module keep working anyway, the way
it already does on Linux under `slirp4netns` -- no code using it needs to
know it is there.

Call `install()` once, as early as possible in the sandboxed process: in
production this happens on its own, with no code of the skill's own needing
to call it. `WindowsSandboxRunner` (`sandbox_windows.py`) writes a copy of
this module's own source -- not a path to it, since brain/skills/ is part of
the daemon's own code and never shown to a run -- as a `sitecustomize.py` in
the run's scratch folder, with `install()` appended, and puts that folder on
`PYTHONPATH`; Python's `site` module imports a `sitecustomize` it finds there
before a script's own top-level code runs, for any ordinarily-launched
interpreter (one started with `-I` ignores `PYTHONPATH` entirely and so never
sees it -- a real, documented limit of this approach, not a bug). Importing
this module directly is always safe too, on any platform: outside a
sandboxed run (no control-pipe handles in the environment) `install()` does
nothing and returns False.

**Scope.** This patches `socket.create_connection`, which `urllib`,
`http.client`, `requests` (through `urllib3`), `smtplib` and `ftplib` all call
to open an outgoing connection -- ordinary code using any of those keeps
working completely unmodified. Code that builds its own `socket.socket()`
and calls `.connect()` directly is **not** covered; this is a recorded scope
limit (docs/ADR_WINDOWS_PORT.md §2.5's own rule), not an oversight, and is
expected to be rare for a skill script. This also helps only Python code: a
skill whose script is not Python has no interception to go through at all.
"""

from __future__ import annotations

import json
import os
import socket
from typing import Any

_PIPE_IN_VAR = "DESKMATE_NET_PIPE_IN"
_PIPE_OUT_VAR = "DESKMATE_NET_PIPE_OUT"

_installed = False
_read: Any = None
_write: Any = None
_real_create_connection = socket.create_connection


class BrokerError(OSError):
    """The run's network broker refused or could not make this connection."""


def install() -> bool:
    """Patches `socket.create_connection` to go through the run's network
    broker. Returns whether it did -- False outside a sandboxed run, or if
    this has already run once in this process."""
    global _installed
    if (
        _installed
        or _PIPE_IN_VAR not in os.environ
        or _PIPE_OUT_VAR not in os.environ
    ):
        return False
    _installed = True
    socket.create_connection = _brokered_create_connection  # type: ignore[assignment]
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
            raise BrokerError("the run's network broker closed its connection")
        line += chunk
    return line


def _brokered_create_connection(
    address: tuple[str, int],
    timeout: object = socket._GLOBAL_DEFAULT_TIMEOUT,  # matching socket's own signature
    source_address: tuple[str, int] | None = None,
    *,
    all_errors: bool = False,
) -> socket.socket:
    if source_address is not None:
        # The broker picks its own outgoing address; honouring a specific one
        # would mean exposing that choice to it too, not done here.
        raise BrokerError("a specific source address cannot be requested here")
    host, port = address
    read, write = _channel()
    write.write((json.dumps({"host": host, "port": port}) + "\n").encode())
    response = json.loads(_read_line(read))
    if not response.get("ok"):
        raise BrokerError(
            response.get("error", "the run's network broker refused this")
        )
    sock = socket.socket(fileno=response["handle"])
    if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
        sock.settimeout(timeout)  # type: ignore[arg-type]
    return sock


def _uninstall_for_tests() -> None:
    """Test-only: undoes `install()` and forgets the cached channel, so each
    test starts clean. Never called from production code."""
    global _installed, _read, _write
    socket.create_connection = _real_create_connection  # type: ignore[assignment]
    _installed = False
    _read = _write = None
