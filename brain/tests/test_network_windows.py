"""Tests for brain.skills.network_windows: the Windows counterpart to Linux's
IsolatedNetwork (docs/ADR_WINDOWS_PORT.md, "phase 8, network-access design").
Pure-logic coverage of the shared destination policy lives in
test_skill_runtime.py; what is specific here -- real pipes, a real duplicated
socket handle, the wire protocol -- needs a real Win32 process and is skipped
everywhere but Windows, the same way test_windows_presence.py is.

The AppContainer-specific part of the design (an inherited or duplicated
handle bypasses the sandbox's own network block) was already proven directly,
with throwaway C probes, in spikes S3d and S3e (see the ADR); these tests use
a plain child process instead, since what they check -- the broker's own
protocol, policy and bookkeeping -- does not depend on which token the child
runs under.
"""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
import subprocess
import sys
import textwrap

import pytest

pytestmark_win = pytest.mark.skipif(
    sys.platform != "win32", reason="needs real Win32 APIs"
)

# subprocess.Popen on a venv's own python.exe launches a *second*, separate
# process (a real, observed behaviour, not a theory -- see the ADR's S3e
# entry), so DuplicateHandle must target this one instead.
_BASE_PYTHON = getattr(sys, "_base_executable", sys.executable)

_CHILD = textwrap.dedent("""
    import json
    import msvcrt
    import os
    import socket

    # Raw Win32 handle values, not CRT file descriptors: msvcrt bridges them.
    pipe_in = msvcrt.open_osfhandle(int(os.environ["DESKMATE_NET_PIPE_IN"]), os.O_RDONLY)
    pipe_out = msvcrt.open_osfhandle(int(os.environ["DESKMATE_NET_PIPE_OUT"]), os.O_WRONLY)
    read = os.fdopen(pipe_in, "rb", buffering=0)
    write = os.fdopen(pipe_out, "wb", buffering=0)

    def ask(request):
        write.write((json.dumps(request) + "\\n").encode())
        line = b""
        while not line.endswith(b"\\n"):
            chunk = read.read(1)
            if not chunk:
                break
            line += chunk
        return json.loads(line)

    while True:
        try:
            line = input()
        except EOFError:
            break
        response = ask(json.loads(line))
        if response.get("ok"):
            s = socket.socket(fileno=response["handle"])
            s.sendall(b"ping")
            response["echo"] = s.recv(100).decode()
            s.close()
        print(json.dumps(response), flush=True)
    """)


@pytestmark_win
@pytest.mark.asyncio
async def test_broker_hands_an_approved_connection_to_the_run(tmp_path):
    if sys.platform != "win32":
        # The marker skips it; this also tells type checkers the rest is Windows-only.
        pytest.skip("needs real Win32 APIs")
    from brain.skills.network_windows import WindowsNetworkBroker

    recorded: list[tuple[str, dict]] = []
    failures: list[str] = []
    broker = WindowsNetworkBroker(
        allow_local=False,
        record=lambda event, fields: recorded.append((event, fields)),
        failed=failures.append,
    )

    # A tiny local server stands in for "the outside host": the broker must
    # treat it like any other destination, since it does its own `connect()`.
    server = await asyncio.start_server(_echo, "127.0.0.1", 0)
    host, port = server.sockets[0].getsockname()[:2]

    child_script = tmp_path / "child.py"
    child_script.write_text(_CHILD, encoding="utf-8")

    pipe_in, pipe_out = broker.control_handles
    env = {
        **os.environ,
        "DESKMATE_NET_PIPE_IN": str(pipe_in),
        "DESKMATE_NET_PIPE_OUT": str(pipe_out),
    }
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.lpAttributeList = {"handle_list": [pipe_in, pipe_out]}
    proc = subprocess.Popen(  # noqa: ASYNC220 -- a test helper process, started once
        [_BASE_PYTHON, "-I", str(child_script)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        env=env,
        startupinfo=startupinfo,
        close_fds=True,
        text=True,
    )
    # These are now the child's own, separate handle-table entries (S3c); the
    # broker's copies must close so the pipe reflects only the child's end.
    ctypes.windll.kernel32.CloseHandle(pipe_in)
    ctypes.windll.kernel32.CloseHandle(pipe_out)

    loop = asyncio.get_running_loop()
    try:
        async with broker:
            await broker.attach(proc._handle)
            assert proc.stdin is not None and proc.stdout is not None
            # Blocking I/O, off the loop thread: the echo server above needs
            # this same loop free to accept the broker's own connection to it.
            await loop.run_in_executor(
                None,
                proc.stdin.write,
                json.dumps({"host": host, "port": port}) + "\n",
            )
            await loop.run_in_executor(None, proc.stdin.flush)
            line = await loop.run_in_executor(None, proc.stdout.readline)
            result = json.loads(line)
            assert result["ok"] is True
            assert result["echo"] == "pong"
            # The broker's own context must still wrap the run's full life:
            # closed before the run has, its background thread is left
            # blocked reading a handle `__aexit__` is about to close -- a
            # real hang, not just a slow test (see the ADR's S3e entry).
            await loop.run_in_executor(None, proc.stdin.close)
            await loop.run_in_executor(None, proc.wait, 10)
        assert proc.returncode == 0
    finally:
        server.close()
        await server.wait_closed()

    events = [e for e in recorded if e[0] == "net.connect"]
    assert len(events) == 1
    assert events[0][1]["via"] == "out"
    assert events[0][1]["dest"] == host
    assert events[0][1]["port"] == port
    assert not failures


async def _echo(reader, writer):
    data = await reader.read(100)
    assert data == b"ping"
    writer.write(b"pong")
    await writer.drain()
    writer.close()


@pytestmark_win
@pytest.mark.asyncio
async def test_closing_the_broker_before_the_run_has_exited_does_not_hang(
    tmp_path,
):
    """A run that is killed, or whose own teardown races ahead, can leave the
    broker's background thread blocked reading a handle `__aexit__` is about
    to close -- a real process-wide hang if nothing cancels that read first
    (found live building this module; see the ADR's S3e entry). This never
    tells the child to stop, so if the fix regresses, this test hangs rather
    than failing cleanly -- that is the point of it."""
    if sys.platform != "win32":
        # The marker skips it; this also tells type checkers the rest is Windows-only.
        pytest.skip("needs real Win32 APIs")
    from brain.skills.network_windows import (
        JOIN_TIMEOUT_S,
        WindowsNetworkBroker,
    )

    broker = WindowsNetworkBroker(
        allow_local=False, record=lambda *a: None, failed=lambda *a: None
    )
    child_script = tmp_path / "idle_child.py"
    child_script.write_text(
        textwrap.dedent("""
            import time

            # Its two inherited handles stay open for as long as it runs --
            # it never writes a request or exits -- so the broker's read
            # genuinely has nothing to see until it is killed.
            time.sleep(60)  # outlives the test; killed in its finally block
            """),
        encoding="utf-8",
    )
    pipe_in, pipe_out = broker.control_handles
    env = {
        **os.environ,
        "DESKMATE_NET_PIPE_IN": str(pipe_in),
        "DESKMATE_NET_PIPE_OUT": str(pipe_out),
    }
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.lpAttributeList = {"handle_list": [pipe_in, pipe_out]}
    proc = subprocess.Popen(  # noqa: ASYNC220 -- a test helper process, started once
        [_BASE_PYTHON, "-I", str(child_script)],
        env=env,
        startupinfo=startupinfo,
        close_fds=True,
    )
    ctypes.windll.kernel32.CloseHandle(pipe_in)
    ctypes.windll.kernel32.CloseHandle(pipe_out)

    async def enter_and_leave() -> None:
        async with broker:
            await broker.attach(
                proc._handle # pyright: ignore[reportAttributeAccessIssue] -- Windows-only attribute
            )
            await asyncio.sleep(0.2)  # let the broker thread block on its read
        # Reaching here is the assertion: __aexit__ returned on its own,
        # without the child's help -- wait_for below turns a regression into
        # a clean failure instead of a hung test run.

    try:
        await asyncio.wait_for(
            enter_and_leave(), timeout=JOIN_TIMEOUT_S * 2 + 5
        )
    finally:
        proc.kill()
        proc.wait(timeout=10)


@pytestmark_win
def test_broker_refuses_a_local_destination_without_the_grant():
    if sys.platform != "win32":
        # The marker skips it; this also tells type checkers the rest is Windows-only.
        pytest.skip("needs real Win32 APIs")
    from brain.skills.network_windows import WindowsNetworkBroker

    recorded: list[tuple[str, dict]] = []
    broker = WindowsNetworkBroker(
        allow_local=False,
        record=lambda event, fields: recorded.append((event, fields)),
        failed=lambda why: pytest.fail(f"broker reported failed(): {why}"),
    )
    pipe_in, pipe_out = broker.control_handles
    try:
        broker._process = (
            -1
        )  # never reached: refused before any connect/duplicate
        broker._handle(
            json.dumps({"host": "printer.lan", "port": 9100}).encode(),
            loop=_ImmediateLoop(),
        )
    finally:
        ctypes.windll.kernel32.CloseHandle(pipe_in)
        ctypes.windll.kernel32.CloseHandle(pipe_out)
        ctypes.windll.kernel32.CloseHandle(broker._write_to_child)
        ctypes.windll.kernel32.CloseHandle(broker._read_from_child)

    assert recorded == [
        ("net.connect", {"dest": "printer.lan", "port": 9100, "via": "blocked"})
    ]


class _ImmediateLoop:
    """A stand-in for the real event loop, for a test that never actually
    starts the broker's background thread: `call_soon_threadsafe` can just
    call directly, since there is no other thread to hand off from."""

    def call_soon_threadsafe(self, callback, *args):
        callback(*args)
