"""Tests for brain.skills.net_shim_windows: the skill-side half of the
Windows network broker design (docs/ADR_WINDOWS_PORT.md, "phase 8,
network-access design"). The protocol and error-handling logic (everything
but the real pipe I/O) is pure Python and runs on any platform; the full
round trip -- a real broker, a real child process, and ordinary
`urllib.request.urlopen` code that never once mentions AppContainer, pipes or
brokers -- needs a real Win32 process and is Windows-only, the same way
test_windows_presence.py and test_network_windows.py are.
"""

from __future__ import annotations

import io
import json
import os
import socket
import subprocess
import sys
import textwrap

import pytest

from brain.skills import net_shim_windows as shim

pytestmark_win = pytest.mark.skipif(
    sys.platform != "win32", reason="needs real Win32 APIs"
)


@pytest.fixture(autouse=True)
def _clean_shim(monkeypatch):
    """Every test starts with the shim uninstalled and its own environment,
    whatever the process-wide `DESKMATE_NET_PIPE_*` state really is."""
    monkeypatch.delenv("DESKMATE_NET_PIPE_IN", raising=False)
    monkeypatch.delenv("DESKMATE_NET_PIPE_OUT", raising=False)
    yield
    shim._uninstall_for_tests()


def test_install_does_nothing_without_the_run_s_control_pipe():
    assert shim.install() is False
    assert socket.create_connection is shim._real_create_connection


def test_install_patches_create_connection_once_the_pipe_is_set(monkeypatch):
    monkeypatch.setenv("DESKMATE_NET_PIPE_IN", "7")
    monkeypatch.setenv("DESKMATE_NET_PIPE_OUT", "9")
    assert shim.install() is True
    assert socket.create_connection is shim._brokered_create_connection
    assert shim.install() is False  # already installed: a no-op the second time


def test_a_refusal_from_the_broker_becomes_a_clear_oserror(monkeypatch):
    monkeypatch.setenv("DESKMATE_NET_PIPE_IN", "7")
    monkeypatch.setenv("DESKMATE_NET_PIPE_OUT", "9")
    assert shim.install() is True
    written = io.BytesIO()
    response = json.dumps(
        {"ok": False, "error": "the local network was not granted"}
    )
    monkeypatch.setattr(
        shim,
        "_channel",
        lambda: (io.BytesIO(response.encode() + b"\n"), written),
    )
    with pytest.raises(shim.BrokerError, match="local network"):
        socket.create_connection(("printer.lan", 9100))


def test_a_source_address_is_refused_outright():
    with pytest.raises(shim.BrokerError, match="source address"):
        shim._brokered_create_connection(
            ("example.com", 80), source_address=("0.0.0.0", 0)
        )


def test_the_broker_closing_its_end_is_reported_clearly(monkeypatch):
    monkeypatch.setenv("DESKMATE_NET_PIPE_IN", "7")
    monkeypatch.setenv("DESKMATE_NET_PIPE_OUT", "9")
    assert shim.install() is True
    monkeypatch.setattr(
        shim, "_channel", lambda: (io.BytesIO(b""), io.BytesIO())
    )
    with pytest.raises(shim.BrokerError, match="closed"):
        socket.create_connection(("example.com", 80))


_SKILL_SCRIPT = textwrap.dedent("""
    # Ordinary skill code: no mention of AppContainer, pipes or brokers.
    import sys
    import urllib.request

    from brain.skills.net_shim_windows import install

    install()
    with urllib.request.urlopen(sys.argv[1], timeout=10) as response:
        print(response.read().decode())
    """)


@pytestmark_win
@pytest.mark.asyncio
async def test_unmodified_urllib_code_works_transparently_through_the_broker(
    tmp_path,
):
    if sys.platform != "win32":
        # The marker above skips it; this is also what tells type checkers the rest is Windows-only.
        pytest.skip("needs real Win32 APIs")
    import asyncio
    import ctypes

    from brain.skills.network_windows import WindowsNetworkBroker

    async def respond(reader, writer):
        await reader.read(4096)
        body = b"hello from the broker"
        writer.write(
            b"HTTP/1.0 200 OK\r\n"
            b"Content-Type: text/plain\r\n"
            b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
        )
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(respond, "127.0.0.1", 0)
    host, port = server.sockets[0].getsockname()[:2]

    broker = WindowsNetworkBroker(
        allow_local=False, record=lambda *a: None, failed=lambda *a: None
    )
    script = tmp_path / "skill.py"
    script.write_text(_SKILL_SCRIPT, encoding="utf-8")

    pipe_in, pipe_out = broker.control_handles
    env = {
        **os.environ,
        "DESKMATE_NET_PIPE_IN": str(pipe_in),
        "DESKMATE_NET_PIPE_OUT": str(pipe_out),
        "PYTHONPATH": r"D:\agent",
    }
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.lpAttributeList = {"handle_list": [pipe_in, pipe_out]}
    base_python = getattr(sys, "_base_executable", sys.executable)
    proc = subprocess.Popen(  # noqa: ASYNC220 -- a test helper process, started once
        [base_python, script, f"http://{host}:{port}/"],
        stdout=subprocess.PIPE,
        env=env,
        startupinfo=startupinfo,
        close_fds=True,
        text=True,
    )
    ctypes.windll.kernel32.CloseHandle(pipe_in)
    ctypes.windll.kernel32.CloseHandle(pipe_out)

    loop = asyncio.get_running_loop()
    try:
        async with broker:
            await broker.attach(proc._handle)
            line = await loop.run_in_executor(None, proc.stdout.readline)
            await loop.run_in_executor(None, proc.wait, 10)
        assert line.strip() == "hello from the broker"
        assert proc.returncode == 0
    finally:
        server.close()
        await server.wait_closed()
