"""The network of a sandboxed run on Windows (docs/ADR_WINDOWS_PORT.md §2.5,
"phase 8, network-access design"; the counterpart to `IsolatedNetwork` in
brain/skills/network.py for a platform with no namespace or userspace network
stack of its own to hand a run).

A bare AppContainer process cannot open a socket at all, to anywhere,
including this machine (spike S3). What it *can* do is use a socket handle
someone else already connected and handed to it -- even one handed over after
it has already started, by duplicating the handle into its, by then, running
process (spikes S3d and S3e). So instead of giving the run a network, the
brain brokers each connection: the run asks for one over its inherited
control pipe (never a named one -- spike S3b found those denied outright),
this decides using the same destination policy the approval flow already
uses (`brain.skills.network_policy.on_local_network`), opens the real
connection itself, and duplicates the live socket into the run. From then on
the brain is out of the data path entirely; it is only ever in the loop at
connection setup, which is also everything it can audit (see
docs/ADR_WINDOWS_PORT.md, "Audit on Windows").

`net_shim_windows.py` is the other half: imported ahead of a skill's own code
inside the sandboxed process, it makes this invisible to ordinary code using
`socket`, `urllib` or `requests`.
"""

from __future__ import annotations

import asyncio
import ctypes
import ctypes.wintypes as wt
import json
import socket
import sys
import threading
from collections.abc import Callable
from typing import Any, Self

from brain.skills.network_policy import on_local_network

HANDLE_FLAG_INHERIT = 0x00000001
DUPLICATE_SAME_ACCESS = 0x00000002
CONNECT_TIMEOUT_S = 10.0
JOIN_TIMEOUT_S = 5.0
# A request or response line is a handful of short fields; nothing legitimate
# is ever close to this, so a run that sends more is misbehaving, not slow.
MAX_LINE = 8192


class NetworkError(RuntimeError):
    """The run's network broker could not be set up."""


class _SecurityAttributes(ctypes.Structure):
    _fields_ = [
        ("nLength", wt.DWORD),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", wt.BOOL),
    ]


_k32: Any = None  # loaded lazily: this module must still
# import cleanly on Linux, where `brain/skills/runtime.py` (Linux and
# Windows alike) can name it in a platform check without ever calling into it.


def _kernel32() -> Any:
    global _k32
    if _k32 is not None:
        return _k32
    if sys.platform != "win32":
        # Also what lets type checkers know that WinDLL exists below.
        raise NetworkError("the Windows network helpers only work on Windows")
    dll = ctypes.WinDLL("kernel32", use_last_error=True)
    dll.CreatePipe.argtypes = [
        ctypes.POINTER(wt.HANDLE), ctypes.POINTER(wt.HANDLE),
        ctypes.POINTER(_SecurityAttributes), wt.DWORD,
    ]  # fmt: skip
    dll.CreatePipe.restype = wt.BOOL
    dll.SetHandleInformation.argtypes = [wt.HANDLE, wt.DWORD, wt.DWORD]
    dll.SetHandleInformation.restype = wt.BOOL
    dll.CloseHandle.argtypes = [wt.HANDLE]
    dll.CloseHandle.restype = wt.BOOL
    dll.ReadFile.argtypes = [
        wt.HANDLE, ctypes.c_void_p, wt.DWORD,
        ctypes.POINTER(wt.DWORD), ctypes.c_void_p,
    ]  # fmt: skip
    dll.ReadFile.restype = wt.BOOL
    dll.WriteFile.argtypes = [
        wt.HANDLE, ctypes.c_void_p, wt.DWORD,
        ctypes.POINTER(wt.DWORD), ctypes.c_void_p,
    ]  # fmt: skip
    dll.WriteFile.restype = wt.BOOL
    dll.GetCurrentProcess.argtypes = []
    dll.GetCurrentProcess.restype = wt.HANDLE
    dll.DuplicateHandle.argtypes = [
        wt.HANDLE, wt.HANDLE, wt.HANDLE, ctypes.POINTER(wt.HANDLE),
        wt.DWORD, wt.BOOL, wt.DWORD,
    ]  # fmt: skip
    dll.DuplicateHandle.restype = wt.BOOL
    dll.CancelIoEx.argtypes = [wt.HANDLE, ctypes.c_void_p]
    dll.CancelIoEx.restype = wt.BOOL
    _k32 = dll
    return dll


def _last_error() -> int:
    """GetLastError of the calling thread (0 anywhere but Windows, where there is none)."""
    return ctypes.get_last_error() if sys.platform == "win32" else 0


def _check(ok: object, what: str) -> None:
    if not ok:
        raise NetworkError(f"{what} failed, GetLastError={_last_error()}")


def _inheritable_pipe() -> tuple[int, int]:
    """A fresh anonymous pipe, both ends inheritable. `CreatePipe`'s own
    default, with no security attributes, is *neither* end inheritable --
    easy to miss, and the cause of a real crash (not an access-denied) the
    hard way in spike S3e: a child started with such a handle as its stdin
    dies in its own CRT startup before it ever reads anything."""
    read, write = wt.HANDLE(), wt.HANDLE()
    sa = _SecurityAttributes(
        nLength=ctypes.sizeof(_SecurityAttributes),
        lpSecurityDescriptor=None,
        bInheritHandle=True,
    )
    _check(
        _kernel32().CreatePipe(
            ctypes.byref(read), ctypes.byref(write), ctypes.byref(sa), 0
        ),
        "CreatePipe",
    )
    if read.value is None or write.value is None:
        raise NetworkError("CreatePipe gave no handle")
    return read.value, write.value


def _narrow(handle: int) -> None:
    """This process keeps this end for itself: it must not also turn up,
    inherited a second time, in some unrelated later child."""
    _check(
        _kernel32().SetHandleInformation(handle, HANDLE_FLAG_INHERIT, 0),
        "SetHandleInformation",
    )


def _read_some(handle: int) -> bytes:
    buf = ctypes.create_string_buffer(4096)
    n = wt.DWORD()
    ok = _kernel32().ReadFile(handle, buf, len(buf), ctypes.byref(n), None)
    if not ok:
        return b""  # the far end closed its end: ordinary end of life
    return buf.raw[: n.value]


def _write_all(handle: int, data: bytes) -> None:
    written = wt.DWORD()
    _check(
        _kernel32().WriteFile(
            handle, data, len(data), ctypes.byref(written), None
        ),
        "WriteFile",
    )


class WindowsNetworkBroker:
    """One run's network broker. Give `control_handles` (two inheritable pipe
    ends) to the process launch as its own inherited handles -- the run's
    stdin/stdout if those are otherwise free, or two further ones if its own
    script needs them -- then `await attach(process_handle)` with the real
    Win32 handle of the now-started run. Use as an async context manager:
    leaving it stops the broker.

    `record(event, fields)` receives what the audit log should keep; `failed(why)`
    is called if the broker can no longer serve the run, and must stop it.
    """

    def __init__(
        self,
        *,
        allow_local: bool = False,
        record: Callable[[str, dict[str, Any]], None],
        failed: Callable[[str], None],
    ) -> None:
        self._allow_local = allow_local
        self._record = record
        self._failed = failed
        child_in, self._write_to_child = _inheritable_pipe()
        self._read_from_child, child_out = _inheritable_pipe()
        _narrow(self._write_to_child)
        _narrow(self._read_from_child)
        self.control_handles = (child_in, child_out)
        self._process: int | None = None
        self._thread: threading.Thread | None = None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        k32 = _kernel32()
        k32.CloseHandle(self._write_to_child)  # the run's read sees end of file
        if self._thread is not None:
            await asyncio.get_running_loop().run_in_executor(
                None, self._thread.join, JOIN_TIMEOUT_S
            )
            if self._thread.is_alive():
                # The run was torn down without ever closing its end (it was
                # killed, say, rather than exiting on its own): the broker
                # thread's ReadFile is then still pending on this exact
                # handle, and closing it under that pending call can hang the
                # whole process, not just this one -- the same failure found
                # the hard way with ConnectNamedPipe earlier in this project's
                # Windows-port work. Cancel it first.
                k32.CancelIoEx(self._read_from_child, None)
                await asyncio.get_running_loop().run_in_executor(
                    None, self._thread.join, JOIN_TIMEOUT_S
                )
        k32.CloseHandle(self._read_from_child)

    async def attach(self, process_handle: int) -> None:
        """Starts serving the run's connection requests. `process_handle` is
        the run's own process, kept open by the caller for at least as long
        as this object is in use; closing *this* object's own copies of
        `control_handles` is the caller's job too, once the run has started
        and holds its own (a handle inherited at `CreateProcessW` time is a
        separate entry in each process's table, S3c)."""
        self._process = process_handle
        loop = asyncio.get_running_loop()
        self._thread = threading.Thread(
            target=self._serve,
            args=(loop,),
            daemon=True,
            name="windows-net-broker",
        )
        self._thread.start()

    def _serve(self, loop: asyncio.AbstractEventLoop) -> None:
        buf = b""
        try:
            while True:
                chunk = _read_some(self._read_from_child)
                if not chunk:
                    return  # the run closed its end: ordinary end of life
                buf += chunk
                if len(buf) > MAX_LINE and b"\n" not in buf:
                    loop.call_soon_threadsafe(
                        self._failed, "sent a request too long to be real"
                    )
                    return
                while (nl := buf.find(b"\n")) != -1:
                    line, buf = buf[:nl], buf[nl + 1 :]
                    self._handle(line, loop)
        except OSError as exc:
            loop.call_soon_threadsafe(
                self._failed, f"its network broker failed ({exc})"
            )

    def _handle(self, line: bytes, loop: asyncio.AbstractEventLoop) -> None:
        try:
            request = json.loads(line)
            host, port = request["host"], request["port"]
            if not isinstance(host, str) or not isinstance(port, int):
                raise TypeError("host and port are required")
        except (ValueError, KeyError, TypeError):
            self._respond({"ok": False, "error": "malformed request"})
            return
        local = on_local_network(host)
        if local and not self._allow_local:
            loop.call_soon_threadsafe(
                self._record,
                "net.connect",
                {"dest": host, "port": port, "via": "blocked"},
            )
            self._respond(
                {"ok": False, "error": "the local network was not granted"}
            )
            return
        try:
            sock = socket.create_connection(
                (host, port), timeout=CONNECT_TIMEOUT_S
            )
            sock.settimeout(
                None
            )  # a plain blocking OS socket once handed over (S3d)
        except OSError as exc:
            loop.call_soon_threadsafe(
                self._record,
                "net.connect",
                {
                    "dest": host,
                    "port": port,
                    "via": "refused",
                    "error": str(exc),
                },
            )
            self._respond({"ok": False, "error": str(exc)})
            return
        source_port = sock.getsockname()[1]
        k32 = _kernel32()
        target = wt.HANDLE()
        ok = k32.DuplicateHandle(
            k32.GetCurrentProcess(), sock.fileno(), self._process,
            ctypes.byref(target), 0, False, DUPLICATE_SAME_ACCESS,
        )  # fmt: skip
        sock.close()  # the duplicate in the run keeps the connection alive
        if not ok:
            loop.call_soon_threadsafe(
                self._failed, "a connection could not be handed to it"
            )
            self._respond({"ok": False, "error": "internal error"})
            return
        loop.call_soon_threadsafe(
            self._record,
            "net.connect",
            {
                "dest": host, "port": port, "via": "out",
                "proto": "tcp", "source_port": source_port,
            },
        )  # fmt: skip
        self._respond({"ok": True, "handle": target.value})

    def _respond(self, message: dict[str, Any]) -> None:
        _write_all(
            self._write_to_child,
            (json.dumps(message, separators=(",", ":")) + "\n").encode(),
        )
