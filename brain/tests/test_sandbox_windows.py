"""Tests for brain.skills.sandbox_windows: the Windows counterpart to
sandbox.py's Bubblewrap-based `SandboxRunner` (docs/ADR_WINDOWS_PORT.md §2.5,
"phase 8"). These launch a real AppContainer'd process under a real Job
Object, so -- like test_network_windows.py and test_windows_presence.py --
they need genuine Win32 APIs and are skipped everywhere but Windows.

Fixture paths are deliberately placed under this repo's own drive tree, not
under pytest's default `tmp_path` (which lives under `%LOCALAPPDATA%\\Temp`,
i.e. inside the home directory's `AppData` -- a place `check_grant` refuses
for an ordinary grant, by design: see sandbox.py's `_WINDOWS_APPDATA_NAME`).
"""

from __future__ import annotations

import asyncio
import ctypes
import shutil
import sys
import time
import uuid
from pathlib import Path

import pytest

pytestmark_win = pytest.mark.skipif(
    sys.platform != "win32", reason="needs real Win32 APIs"
)

_BASE_PYTHON = Path(getattr(sys, "_base_executable", sys.executable))
_PYTHON_ROOT = Path(sys.base_prefix)

_SCRATCH_ROOT = (
    Path(__file__).resolve().parent.parent.parent
    / "_test_scratch_sandbox_windows"
)


@pytest.fixture
def scratch_dir():
    root = _SCRATCH_ROOT / uuid.uuid4().hex
    root.mkdir(parents=True)
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


@pytestmark_win
@pytest.mark.asyncio
async def test_a_simple_command_runs_under_the_appcontainer_and_is_captured(
    tmp_path, scratch_dir
):
    from brain.skills.audit import AuditLog
    from brain.skills.sandbox import SandboxPolicy
    from brain.skills.sandbox_windows import WindowsSandboxRunner

    runner = WindowsSandboxRunner(2, audit=AuditLog(scratch_dir / "audit"))
    policy = SandboxPolicy(tool_roots=(_PYTHON_ROOT,))
    result = await runner.run(
        [str(_BASE_PYTHON), "-I", "-c", "print('hello-from-sandbox')"],
        policy,
        timeout_s=20,
    )
    assert result.returncode == 0
    assert "hello-from-sandbox" in result.stdout
    assert not result.timed_out


@pytestmark_win
@pytest.mark.asyncio
async def test_a_granted_file_is_readable_but_an_ungranted_one_is_refused(
    scratch_dir,
):
    from brain.skills.audit import AuditLog
    from brain.skills.sandbox import SandboxPolicy
    from brain.skills.sandbox_windows import WindowsSandboxRunner

    granted_dir = scratch_dir / "granted"
    granted_dir.mkdir()
    (granted_dir / "secret.txt").write_text("VISIBLE", encoding="utf-8")

    ungranted_dir = scratch_dir / "ungranted"
    ungranted_dir.mkdir()
    (ungranted_dir / "other.txt").write_text("HIDDEN", encoding="utf-8")

    runner = WindowsSandboxRunner(2, audit=AuditLog(scratch_dir / "audit"))
    policy = SandboxPolicy(read_paths=(granted_dir,))

    ok = await runner.run(
        ["cmd.exe", "/c", "type", str(granted_dir / "secret.txt")],
        policy,
        timeout_s=15,
    )
    assert ok.returncode == 0
    assert "VISIBLE" in ok.stdout

    refused = await runner.run(
        ["cmd.exe", "/c", "type", str(ungranted_dir / "other.txt")],
        policy,
        timeout_s=15,
    )
    assert refused.returncode != 0
    assert "HIDDEN" not in refused.stdout


@pytestmark_win
@pytest.mark.asyncio
async def test_a_timeout_terminates_the_whole_job_promptly(scratch_dir):
    from brain.skills.audit import AuditLog
    from brain.skills.sandbox import SandboxPolicy
    from brain.skills.sandbox_windows import WindowsSandboxRunner

    runner = WindowsSandboxRunner(2, audit=AuditLog(scratch_dir / "audit"))
    policy = SandboxPolicy(tool_roots=(_PYTHON_ROOT,))
    started = time.monotonic()
    result = await runner.run(
        [str(_BASE_PYTHON), "-I", "-c", "import time; time.sleep(30)"],
        policy,
        timeout_s=3,
    )
    elapsed = time.monotonic() - started
    assert result.timed_out
    assert (
        elapsed < 15
    ), "the job should have been killed well before its own 30s sleep finished"


@pytestmark_win
@pytest.mark.asyncio
async def test_a_network_granted_run_reaches_the_broker_end_to_end(
    tmp_path, scratch_dir
):
    """Drives network_windows.py's `WindowsNetworkBroker` and net_shim_windows.py's
    wire protocol through the *real* production launcher for the first time --
    test_network_windows.py already covers the broker alone, with a plain child
    process standing in for the sandboxed one; this instead checks that
    `WindowsSandboxRunner` itself (a) wires the broker's control handles into the
    child's inherited handle list and (b) tells the child where to find them
    (`DESKMATE_NET_PIPE_IN`/`_OUT`), and that the `record()` callable it hands the
    broker (fixed this round -- see the ADR) survives a real `net.connect` event.
    """
    import textwrap

    from brain.skills.audit import AuditLog
    from brain.skills.sandbox import SandboxPolicy
    from brain.skills.sandbox_windows import WindowsSandboxRunner

    server = await asyncio.start_server(_echo, "127.0.0.1", 0)
    host, port = server.sockets[0].getsockname()[:2]
    try:
        child = scratch_dir / "child.py"
        child.write_text(
            textwrap.dedent(f"""
                import json, msvcrt, os, socket
                pin = msvcrt.open_osfhandle(int(os.environ["DESKMATE_NET_PIPE_IN"]), os.O_RDONLY)
                pout = msvcrt.open_osfhandle(int(os.environ["DESKMATE_NET_PIPE_OUT"]), os.O_WRONLY)
                read, write = os.fdopen(pin, "rb", buffering=0), os.fdopen(pout, "wb", buffering=0)
                write.write((json.dumps({{"host": {host!r}, "port": {port}}}) + "\\n").encode())
                line = b""
                while not line.endswith(b"\\n"):
                    line += read.read(1)
                response = json.loads(line)
                s = socket.socket(fileno=response["handle"])
                s.sendall(b"ping")
                print("GOT:" + s.recv(100).decode())
                """),
            encoding="utf-8",
        )
        # The audit log is written by this (unsandboxed) process, not the
        # child, so it does not need to sit outside AppData the way a real
        # grant does -- it just must not overlap `scratch_dir`, which is
        # granted below and would otherwise collide with `self._protected`.
        runner = WindowsSandboxRunner(2, audit=AuditLog(tmp_path / "audit"))
        policy = SandboxPolicy(
            tool_roots=(_PYTHON_ROOT,),
            read_paths=(scratch_dir,),
            allow_network=True,
            allow_local_network=True,
        )
        result = await runner.run(
            [str(_BASE_PYTHON), "-I", str(child)], policy, timeout_s=20
        )
        assert result.returncode == 0, result.stderr
        assert "GOT:pong" in result.stdout
    finally:
        server.close()
        await server.wait_closed()


async def _echo(reader, writer):
    data = await reader.read(100)
    assert data == b"ping"
    writer.write(b"pong")
    await writer.drain()
    writer.close()


@pytestmark_win
@pytest.mark.asyncio
async def test_sitecustomize_is_installed_automatically_for_ordinary_code(
    tmp_path, scratch_dir
):
    """Unlike the end-to-end test above, this child script never touches the
    control pipe or net_shim_windows.py itself -- it calls plain
    `socket.create_connection`, the way ordinary code (and `urllib`,
    `requests`, ...) does, relying entirely on the launcher's own
    `sitecustomize.py` (not on anything the test sets up) to have patched it
    before this script's first line ran. No `-I`: isolated mode ignores
    `PYTHONPATH`, and so would never see it -- the documented scope limit,
    not a bug, confirmed by leaving it off here on purpose."""
    import textwrap

    from brain.skills.audit import AuditLog
    from brain.skills.sandbox import SandboxPolicy
    from brain.skills.sandbox_windows import WindowsSandboxRunner

    server = await asyncio.start_server(_echo, "127.0.0.1", 0)
    host, port = server.sockets[0].getsockname()[:2]
    try:
        child = scratch_dir / "ordinary_child.py"
        child.write_text(
            textwrap.dedent(f"""
                import socket
                s = socket.create_connection(({host!r}, {port}))
                s.sendall(b"ping")
                print("GOT:" + s.recv(100).decode())
                """),
            encoding="utf-8",
        )
        runner = WindowsSandboxRunner(2, audit=AuditLog(tmp_path / "audit"))
        policy = SandboxPolicy(
            tool_roots=(_PYTHON_ROOT,),
            read_paths=(scratch_dir,),
            allow_network=True,
            allow_local_network=True,
        )
        result = await runner.run(
            [str(_BASE_PYTHON), str(child)], policy, timeout_s=20
        )
        assert result.returncode == 0, result.stderr
        assert "GOT:pong" in result.stdout
    finally:
        server.close()
        await server.wait_closed()


@pytestmark_win
@pytest.mark.asyncio
async def test_os_listdir_is_brokered_for_a_granted_directory_but_not_others(
    tmp_path, scratch_dir
):
    """`dir`/`FindFirstFile` fails inside an AppContainer even on a granted
    directory (spike S4); `os.listdir` must not -- it goes through
    `files_shim_windows.py`'s own patch instead, installed the same
    automatic way as the network shim above. No network grant here at all:
    this broker serves every run, not just a network-granted one."""
    import textwrap

    from brain.skills.audit import AuditLog
    from brain.skills.sandbox import SandboxPolicy
    from brain.skills.sandbox_windows import WindowsSandboxRunner

    granted_dir = scratch_dir / "listable"
    granted_dir.mkdir()
    (granted_dir / "a.txt").write_text("", encoding="utf-8")
    (granted_dir / "b.txt").write_text("", encoding="utf-8")

    ungranted_dir = scratch_dir / "not_listable"
    ungranted_dir.mkdir()
    (ungranted_dir / "secret.txt").write_text("", encoding="utf-8")

    # The script itself must live somewhere the run can read: inside the one
    # granted directory, not `scratch_dir` (which is never granted here --
    # granting it would make `ungranted_dir`, its own child, granted too).
    child = granted_dir / "lister.py"
    child.write_text(
        textwrap.dedent(f"""
            import os
            print("ENTRIES:" + ",".join(sorted(os.listdir({str(granted_dir)!r}))))
            try:
                os.listdir({str(ungranted_dir)!r})
                print("UNGRANTED: did not raise")
            except OSError as exc:
                print("UNGRANTED: refused: " + str(exc))
            """),
        encoding="utf-8",
    )
    runner = WindowsSandboxRunner(2, audit=AuditLog(tmp_path / "audit"))
    policy = SandboxPolicy(
        tool_roots=(_PYTHON_ROOT,), read_paths=(granted_dir,)
    )
    result = await runner.run(
        [str(_BASE_PYTHON), str(child)], policy, timeout_s=20
    )
    assert result.returncode == 0, result.stderr
    assert "ENTRIES:a.txt,b.txt,lister.py" in result.stdout
    assert "UNGRANTED: refused:" in result.stdout


@pytestmark_win
@pytest.mark.asyncio
async def test_a_run_leaves_no_acl_grant_or_appcontainer_profile_behind(
    monkeypatch, scratch_dir
):
    from brain.skills import sandbox_windows
    from brain.skills.audit import AuditLog
    from brain.skills.sandbox import SandboxPolicy
    from brain.skills.sandbox_windows import WindowsSandboxRunner

    fixed = uuid.UUID(int=0xDEADBEEF)
    monkeypatch.setattr(sandbox_windows.uuid, "uuid4", lambda: fixed)
    profile = f"deskmateskill{fixed.hex}"

    granted_dir = scratch_dir / "granted"
    granted_dir.mkdir()
    (granted_dir / "f.txt").write_text("x", encoding="utf-8")

    runner = WindowsSandboxRunner(2, audit=AuditLog(scratch_dir / "audit"))
    policy = SandboxPolicy(read_paths=(granted_dir,))
    result = await runner.run(
        ["cmd.exe", "/c", "type", str(granted_dir / "f.txt")],
        policy,
        timeout_s=15,
    )
    assert result.returncode == 0

    userenv = sandbox_windows._userenv_dll()
    sid = ctypes.c_void_p()
    hr = userenv.CreateAppContainerProfile(
        profile, "cleanup check", "cleanup check", None, 0, ctypes.byref(sid)
    )
    try:
        # 0 means it created a *fresh* profile: the run's own one was really
        # deleted. HRESULT_FROM_WIN32(ERROR_ALREADY_EXISTS) would mean it leaked.
        assert (
            hr == 0
        ), f"the run's AppContainer profile was not cleaned up (hresult={hr:#x})"
        sid_text = sandbox_windows._sid_string(sid)
    finally:
        userenv.DeleteAppContainerProfile(profile)

    proc = await asyncio.create_subprocess_exec(
        "icacls.exe", str(granted_dir),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )  # fmt: skip
    out, _ = await proc.communicate()
    assert sid_text not in out.decode(errors="replace")
