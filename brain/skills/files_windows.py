"""Directory listing for a sandboxed run on Windows (docs/ADR_WINDOWS_PORT.md
§2.5, phase 8, "spike S4"; the gap that spike identified, not something the
original design table called for).

An AppContainer process can open a file by its exact path under a granted
directory's ACL, but `FindFirstFile` (so `dir`, `os.listdir`, `os.scandir`,
`pathlib.Path.iterdir`) on that same directory fails outright regardless of
the grant -- confirmed live, twice, re-checked against the run's own specific
AppContainer SID and not just the broad "all application packages" groups
(spikes S3 and S4). There is no ACL fix for this: it is categorical, not a
permissions gap. So, the same way `network_windows.py` brokers a connection
the run cannot make for itself, this brokers a directory listing the run
cannot get for itself either: the run asks over its own inherited control
pipe for a path's entries, this lists it on the run's behalf (a plain,
unsandboxed `os.scandir`, since this code itself is not inside the
AppContainer) if and only if that path is one of the run's own granted paths
or inside one, and hands back just the names.

`files_shim_windows.py` is the other half: imported ahead of a skill's own
code inside the sandboxed process (alongside `net_shim_windows.py`, in the
same `sitecustomize.py`), it makes this invisible to code that calls
`os.listdir` -- the one function this covers; see that module's own
docstring for the scope limit."""

from __future__ import annotations

import asyncio
import ctypes
import ctypes.wintypes as wt
import json
import os
import sys
import threading
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, Self

HANDLE_FLAG_INHERIT = 0x00000001
JOIN_TIMEOUT_S = 5.0
# A request or response line is one path; nothing legitimate is ever close to
# this, so a run that sends more is misbehaving, not slow.
MAX_LINE = 1 << 16


class FilesError(RuntimeError):
    """The run's files broker could not be set up."""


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
        raise FilesError("the Windows file helpers only work on Windows")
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
    dll.CancelIoEx.argtypes = [wt.HANDLE, ctypes.c_void_p]
    dll.CancelIoEx.restype = wt.BOOL
    _k32 = dll
    return dll


def _last_error() -> int:
    """GetLastError of the calling thread (0 anywhere but Windows, where there is none)."""
    return ctypes.get_last_error() if sys.platform == "win32" else 0


def _check(ok: object, what: str) -> None:
    if not ok:
        raise FilesError(f"{what} failed, GetLastError={_last_error()}")


def _inheritable_pipe() -> tuple[int, int]:
    """Matches `network_windows.py`'s own helper exactly -- see its
    docstring for why `CreatePipe` needs explicit security attributes at all."""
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
        raise FilesError("CreatePipe gave no handle")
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


class WindowsFilesBroker:
    """One run's directory-listing broker. Give `control_handles` (two
    inheritable pipe ends) to the process launch as its own inherited
    handles, then `await attach()` once the run has started. Use as an async
    context manager: leaving it stops the broker. Unlike the network broker,
    nothing here is ever handed a copy of the run's own process handle -- a
    listing is just data handed back over the same pipe, never a handle that
    needs duplicating into the run.

    `granted` is every real, resolved path this run was actually given (read,
    write, program, its own skill folder, its scratch folder): a listing
    request is served only for that path or somewhere inside it, never
    anything else, regardless of what the run asks for -- this is the one
    thing standing between "the run can list what it was already granted"
    and "the run can list anything on the machine this process can reach."

    `record(event, fields)` receives what the audit log should keep; `failed(why)`
    is called if the broker can no longer serve the run, and must stop it.
    """

    def __init__(
        self,
        *,
        granted: Iterable[Path],
        record: Callable[[str, dict[str, Any]], None],
        failed: Callable[[str], None],
    ) -> None:
        self._granted = tuple(Path(p) for p in granted)
        self._record = record
        self._failed = failed
        child_in, self._write_to_child = _inheritable_pipe()
        self._read_from_child, child_out = _inheritable_pipe()
        _narrow(self._write_to_child)
        _narrow(self._read_from_child)
        self.control_handles = (child_in, child_out)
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
                # Matches network_windows.py's own `__aexit__` exactly, for
                # the exact same reason: a run killed rather than exited
                # leaves this thread's `ReadFile` still pending on this
                # handle, and closing it under that pending call can hang
                # the whole process.
                k32.CancelIoEx(self._read_from_child, None)
                await asyncio.get_running_loop().run_in_executor(
                    None, self._thread.join, JOIN_TIMEOUT_S
                )
        k32.CloseHandle(self._read_from_child)

    async def attach(self) -> None:
        """Starts serving the run's listing requests."""
        loop = asyncio.get_running_loop()
        self._thread = threading.Thread(
            target=self._serve,
            args=(loop,),
            daemon=True,
            name="windows-files-broker",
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
                self._failed, f"its files broker failed ({exc})"
            )

    def _handle(self, line: bytes, loop: asyncio.AbstractEventLoop) -> None:
        try:
            request = json.loads(line)
            path = request["path"]
            if not isinstance(path, str):
                raise TypeError("path is required")
        except (ValueError, KeyError, TypeError):
            self._respond({"ok": False, "error": "malformed request"})
            return
        try:
            real = Path(path).resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            loop.call_soon_threadsafe(
                self._record,
                "files.list",
                {"path": path, "via": "refused", "error": str(exc)},
            )
            self._respond({"ok": False, "error": str(exc)})
            return
        if not any(real == g or real.is_relative_to(g) for g in self._granted):
            loop.call_soon_threadsafe(
                self._record,
                "files.list",
                {"path": str(real), "via": "blocked"},
            )
            self._respond({"ok": False, "error": "that path was not granted"})
            return
        try:
            entries = sorted(e.name for e in os.scandir(real))
        except OSError as exc:
            loop.call_soon_threadsafe(
                self._record,
                "files.list",
                {"path": str(real), "via": "refused", "error": str(exc)},
            )
            self._respond({"ok": False, "error": str(exc)})
            return
        loop.call_soon_threadsafe(
            self._record,
            "files.list",
            {"path": str(real), "via": "out", "count": len(entries)},
        )
        self._respond({"ok": True, "entries": entries})

    def _respond(self, message: dict[str, Any]) -> None:
        _write_all(
            self._write_to_child,
            (json.dumps(message, separators=(",", ":")) + "\n").encode(),
        )
