"""Running a child process safely: a time limit, a cap on captured output, and
nothing left running when it times out or the caller is cancelled.

This is the plain runner. Anything that executes third-party code goes through
brain/skills/sandbox.py, which wraps it in Bubblewrap.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from brain.constants import KILOBYTE

MAX_OUTPUT_BYTES = 64 * KILOBYTE  # per stream
KILL_GRACE_S = 2.0
_DRAIN_S = 1.0
_CHUNK = 64 * KILOBYTE
_PAUSE_POLL_S = 0.1


@dataclass(frozen=True)
class ProcessResult:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool
    stdout_truncated: bool
    stderr_truncated: bool
    duration_s: float
    stopped: str = ""  # why something other than the time limit killed it
    # Files and folders of this computer that a failed sandboxed command looked for and was not shown.
    unseen: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out and not self.stopped


class _Capture:
    """Keeps the first `limit` bytes of a stream and reads the rest away, so a
    chatty child neither blocks on a full pipe nor fills our memory."""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._data = bytearray()
        self.truncated = False

    async def drain(self, stream: asyncio.StreamReader) -> None:
        while chunk := await stream.read(_CHUNK):
            room = self._limit - len(self._data)
            self._data += chunk[:room]
            self.truncated = self.truncated or len(chunk) > room

    @property
    def text(self) -> str:
        return self._data.decode(errors="replace")


def _signal_group(proc: asyncio.subprocess.Process, sig: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, sig)


async def _stop(proc: asyncio.subprocess.Process) -> None:
    """SIGTERM to the child's process group, then SIGKILL if it is still there."""
    _signal_group(proc, signal.SIGTERM)
    try:
        await asyncio.wait_for(proc.wait(), KILL_GRACE_S)
    except TimeoutError:
        pass
    finally:
        _signal_group(proc, signal.SIGKILL)
    await proc.wait()


async def _wait(
    proc: asyncio.subprocess.Process,
    timeout_s: float,
    paused: Callable[[], bool] | None,
) -> None:
    """Waits for the child; TimeoutError once it has had `timeout_s` of running
    time. Time spent while `paused()` is true does not count."""
    if paused is None:
        await asyncio.wait_for(proc.wait(), timeout_s)
        return
    used, last = 0.0, time.monotonic()
    while used < timeout_s:
        try:
            step = min(_PAUSE_POLL_S, timeout_s - used)
            await asyncio.wait_for(proc.wait(), step)
            return
        except TimeoutError:
            now = time.monotonic()
            if not paused():
                used += now - last
            last = now
    raise TimeoutError


async def run_process(
    argv: Sequence[str],
    *,
    env: Mapping[str, str],
    timeout_s: float,
    cwd: Path | None = None,
    max_output_bytes: int = MAX_OUTPUT_BYTES,
    paused: Callable[[], bool] | None = None,
    pass_fds: Sequence[int] = (),
    after_start: Callable[[], Awaitable[None]] | None = None,
) -> ProcessResult:
    """Runs `argv` (no shell) with exactly `env` and no stdin. A timeout is
    reported in the result; cancellation kills the child and propagates.

    `after_start` runs once the child exists, for setup it is waiting on; if that
    raises, the child is killed and the error propagates."""
    started = time.monotonic()
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=dict(env),
        cwd=cwd,
        start_new_session=True,  # its own process group, so we can kill all of it
        pass_fds=tuple(pass_fds),
    )
    assert proc.stdout is not None and proc.stderr is not None
    out, err = _Capture(max_output_bytes), _Capture(max_output_bytes)
    readers = [
        asyncio.create_task(out.drain(proc.stdout)),
        asyncio.create_task(err.drain(proc.stderr)),
    ]
    timed_out = False
    try:
        if after_start is not None:
            try:
                await after_start()
            except Exception:
                await _stop(proc)
                raise
        try:
            await _wait(proc, timeout_s, paused)
        except TimeoutError:
            timed_out = True
            await _stop(proc)
        # Anything the child left behind in its group goes too.
        _signal_group(proc, signal.SIGKILL)
        # A grandchild that made its own session can hold a pipe open; do not wait for it.
        await asyncio.wait(readers, timeout=_DRAIN_S)
    except asyncio.CancelledError:
        await asyncio.shield(_stop(proc))
        raise
    finally:
        for task in readers:
            task.cancel()
        await asyncio.gather(*readers, return_exceptions=True)
    assert proc.returncode is not None
    return ProcessResult(
        returncode=proc.returncode,
        stdout=out.text,
        stderr=err.text,
        timed_out=timed_out,
        stdout_truncated=out.truncated,
        stderr_truncated=err.truncated,
        duration_s=time.monotonic() - started,
    )
