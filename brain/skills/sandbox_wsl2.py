"""WSL2 execution for skills that need Linux (docs/ADR_WINDOWS_PORT.md §2.5,
"WSL2 for Linux skills, optional, phase 9").

**UNVERIFIED.** Written on a machine with no WSL2 install at all (`wsl
--status` fails outright, confirmed live before writing this) -- unlike
every other Windows-port module this session, none of this has been run
against a real WSL2 distribution. Before this is relied on, prove, on a
real WSL2 install with the Linux sandbox's own `bwrap` requirement installed
inside it, every one of phase 9's own "Done when" guarantees: a Linux skill
imports and runs there, under the Linux sandbox; it cannot see Windows
files, programs, or the Windows host; and without WSL2 (or without `bwrap`
inside it) it stays blocked. `needs_linux.wsl2_allowed()` is the user's own
permission switch (`[skills] wsl2_allowed`); `wsl2_status()` below is the
separate, real readiness check this module re-does, and enforces, on every
run -- turning the setting on does not skip it.

**Why this cannot just reuse `sandbox.py`'s `build_argv`/`check_grant` as
they stand.** Both run their own filesystem introspection -- `check_grant`'s
`Path.resolve(strict=True)`, and `build_argv`'s own `os.path.islink`/
`os.path.isdir` calls deciding how to show `/bin`, `/sbin`, `/lib*` -- against
*this* process's filesystem, which for a native Linux or Windows run is the
same filesystem the sandboxed command will see. For a WSL2 run it is not:
this code runs as an ordinary Windows process, with no direct view of the
distribution's own `/`. Windows can reach into a running distribution's files
through a UNC path (`\\\\wsl$\\<distro>\\...` or
`\\\\wsl.localhost\\<distro>\\...`), and a distribution can reach *out* to
Windows's own drives through `/mnt/c/...` (mounted by WSL itself, not
something this module sets up) -- but neither direction is exercised for an
ordinary grant here, so this module has its own, much smaller `_build_wsl_argv`
instead of calling `build_argv`, reusing only its plain-data constants
(`_FORBIDDEN_TREES`, `_SYSTEM_LINKS`, `_ETC_ALWAYS`,
`_ETC_NETWORK`, `_HOME_IN_SANDBOX`, `TMP_BYTES`) -- true facts about what a
sandboxed Linux command should see, not about this process's own filesystem.

**Decision for this first version: a WSL2 run's own grants
(`policy.read_paths`/`write_paths`/`tool_roots`) are plain Linux paths,
understood to already exist inside the target distribution -- never a
Windows path, and never translated from one.** A skill's own package
(`skill_dir`) is the one exception, since it necessarily lives under
`deploy_dir` on the Windows side: this copies it into the distribution's own
filesystem first (via the well-documented, stable `/mnt/<drive>/...` path
WSL mounts Windows drives at, used here only for that one, one-time,
trusted-side copy -- never inside the sandboxed command's own view), the
same reasoning `sandbox_windows.py`'s `_write_sitecustomize` already uses:
copy what is needed in, rather than bridge live access to the daemon's own
side. Nothing here checks that a Linux-side grant actually exists before
handing it to `bwrap`; a missing one surfaces as `bwrap`'s own bind error
instead -- a real gap (no "that path does not exist" message of its own),
accepted because filling it in means a live round-trip per grant, deferred
along with everything else in this module. `_build_wsl_argv` also assumes a
modern merged-`/usr` distribution (Ubuntu 23.04+, Debian 12+, WSL's own
current defaults): `/bin`, `/sbin`, `/lib`, `/lib32`, `/lib64` are shown as
symlinks into `/usr`, unconditionally, with no live check for a distribution
that still has them as real, separate directories (`build_argv`'s own
`os.path.islink`/`isdir` branch, which this cannot reuse, is what would
normally tell the two apart).

**Network.** `policy.allow_local_network` is always refused for a WSL2 run,
regardless of what is asked. Depending on the user's own WSL networking mode
(NAT vs. the newer "mirrored" mode), the distribution's "local network" can
be, or can include, the Windows host itself -- a materially different and
stronger risk than a LAN device on a native Linux install, and not something
this module can tell apart without a real install to test the two modes
against. General internet access (`policy.allow_network`, not local) only
ever adds `--share-net` (bwrap's own unmediated network namespace, not the
native Windows sandbox's own brokered-connection design -- WSL2's distro
already has a real userspace network stack of its own, the same reason
`sandbox.py`'s Linux path never needed brokering either).
"""

from __future__ import annotations

import asyncio
import dataclasses
import shlex
import time
import uuid
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path, PurePath, PurePosixPath

from brain.process import MAX_OUTPUT_BYTES, ProcessResult
from brain.skills.audit import AuditLog
from brain.skills.sandbox import _ETC_ALWAYS as ETC_ALWAYS
from brain.skills.sandbox import _ETC_NETWORK as ETC_NETWORK
from brain.skills.sandbox import _FORBIDDEN_TREES as FORBIDDEN_TREES
from brain.skills.sandbox import _HOME_IN_SANDBOX as HOME_IN_SANDBOX
from brain.skills.sandbox import _SYSTEM_LINKS as SYSTEM_LINKS
from brain.skills.sandbox import (
    DEFAULT_TIMEOUT_S,
    TMP_BYTES,
    SandboxPolicy,
    SandboxPolicyError,
)

# Matches programs.py's own LOGIN_PATH_TTL_S precedent: a real check spawns
# `wsl.exe`, slow enough that every run should not pay for it fresh.
STATUS_TTL_S = 600.0
EXEC_TIMEOUT_S = 20.0
# Never granted, on top of whatever a Linux-shaped `protected` already
# refuses: the bridge WSL itself sets up to the Windows host's own drives.
WSL_MOUNT_PREFIX = "/mnt"


class WSL2Error(RuntimeError):
    """A WSL2 run could not be set up, or WSL2 itself is not ready."""


@dataclasses.dataclass(frozen=True)
class WSL2Status:
    installed: bool
    bwrap: bool
    detail: str = ""

    @property
    def ready(self) -> bool:
        return self.installed and self.bwrap


_status_cache: dict[str, tuple[float, WSL2Status]] = {}


async def _wsl_exec(
    *args: str, distribution: str = "", timeout_s: float = EXEC_TIMEOUT_S
) -> tuple[int, str, str]:
    cmd = ["wsl.exe"]
    if distribution:
        cmd += ["--distribution", distribution]
    cmd += ["--", *args]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
    except OSError as exc:
        raise WSL2Error(f"wsl.exe could not be started: {exc}") from exc
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout_s)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise WSL2Error("wsl.exe did not respond in time") from None
    return proc.returncode or 0, _decode_wsl_bytes(out), _decode_wsl_bytes(err)


def _decode_wsl_bytes(data: bytes) -> str:
    """`wsl.exe` writes its own error text (not the distribution's stdout/
    stderr, which is plain UTF-8) in UTF-16LE when its output is piped
    rather than attached to a real console -- caught live, not from a
    header: an unknown distribution's error came back as `T\\x00h\\x00e...`,
    decoded as if it were UTF-8. A real UTF-16LE run of plain ASCII/Latin-1
    text has a `\\x00` at every odd byte and no `\\x00` at any even one;
    true UTF-8 text essentially never does, so this is safe to tell apart
    without a BOM, which `wsl.exe` does not send either way."""
    if (
        len(data) >= 2
        and len(data) % 2 == 0
        and all(b == 0 for b in data[1::2])
        and any(b != 0 for b in data[0::2])
    ):
        return data.decode("utf-16-le", errors="replace")
    return data.decode(errors="replace")


async def wsl2_status(
    distribution: str = "",
    *,
    clock: Callable[[], float] = time.monotonic,
    force: bool = False,
) -> WSL2Status:
    """Checks, without installing or changing anything: WSL2 itself present
    and working, and `bwrap` on the named (blank = default) distribution's
    own PATH. Cached for `STATUS_TTL_S`; `force=True` bypasses the cache."""
    now = clock()
    cached = _status_cache.get(distribution)
    if not force and cached is not None and now - cached[0] < STATUS_TTL_S:
        return cached[1]
    try:
        code, out, err = await _wsl_exec(
            "true", distribution=distribution, timeout_s=10.0
        )
    except WSL2Error as exc:
        status = WSL2Status(False, False, str(exc))
        _status_cache[distribution] = (now, status)
        return status
    if code != 0:
        status = WSL2Status(
            False, False, (err or out).strip() or "WSL2 is not set up"
        )
        _status_cache[distribution] = (now, status)
        return status
    code2, _out2, _err2 = await _wsl_exec(
        "sh", "-c", "command -v bwrap", distribution=distribution
    )
    status = WSL2Status(
        True,
        code2 == 0,
        (
            ""
            if code2 == 0
            else "bwrap is not installed in this WSL2 distribution"
        ),
    )
    _status_cache[distribution] = (now, status)
    return status


def _windows_path_to_mnt(path: PurePath) -> str:
    """`C:\\Users\\x\\y` -> `/mnt/c/Users/x/y`: the fixed, long-documented
    convention WSL itself mounts Windows drives under (not something this
    module sets up or can change) -- used only for the one-time copy of a
    skill's own package in, never for a run's own grants."""
    drive = path.drive.rstrip(":").lower()
    if not drive:
        raise SandboxPolicyError(
            f"{str(path)!r} has no drive letter to map into WSL"
        )
    rest = "/".join(path.parts[1:])
    return f"/mnt/{drive}/{rest}"


def _check_remote_grant(path: str, what: str) -> str:
    """String-only: nothing here can confirm the path actually exists inside
    the distribution (see the module docstring) -- only that it is shaped
    like a Linux path, and not one of the places that are never granted.
    Deliberately `PurePosixPath`, not the ambient `Path`: on Windows `Path`
    *is* `WindowsPath`, whose anchor/drive handling is wrong for a string
    that was never a Windows path to begin with."""
    real = PurePosixPath(path)
    if not path.startswith("/") or ".." in real.parts:
        raise SandboxPolicyError(
            f"{what} {path!r} must be a plain, absolute Linux path"
        )
    if real == PurePosixPath(WSL_MOUNT_PREFIX) or real.is_relative_to(
        WSL_MOUNT_PREFIX
    ):
        raise SandboxPolicyError(
            f"{what} {path!r} is refused: {WSL_MOUNT_PREFIX} reaches the Windows host"
        )
    for tree in FORBIDDEN_TREES:
        if real.is_relative_to(tree):
            raise SandboxPolicyError(
                f"{what} {path!r} is refused: {tree} is a system location"
            )
    return path


def _build_wsl_argv(
    command: Sequence[str],
    policy: SandboxPolicy,
    *,
    skill_dir: str | None,
) -> list[str]:
    """`sandbox.py`'s `build_argv`, with its filesystem introspection
    replaced by the fixed, documented assumption this module's own docstring
    names (a modern merged-`/usr` layout) and `check_grant` replaced by
    `_check_remote_grant` -- see both docstrings for why neither original can
    be called as-is here."""
    argv = [
        "bwrap",
        "--unshare-all",
        "--unshare-user",
        "--disable-userns",
        "--die-with-parent",
        "--new-session",
        # Found live, not from reading the SDK: with no --clearenv, bwrap
        # inherits whatever `wsl.exe` itself got from this (Windows) process
        # plus whatever WSL's own interop feature injects into a freshly
        # started session -- a real run's plain `env` dump showed the
        # *Windows* PATH (every installed program's folder), hostname and
        # username this way, none of which sandbox.py's narrower
        # `_HIDDEN_ENV` (XDG_RUNTIME_DIR/DBUS_SESSION_BUS_ADDRESS/
        # INVOCATION_ID -- real Linux-daemon leakage, not this) was ever
        # meant to catch. Built from nothing instead, the same reasoning
        # sandbox.py's own `sandbox_env()` documents for the native
        # runners: the daemon's own environment holds API keys, and
        # `wsl.exe` otherwise inherits this process's whole environment
        # with nothing here to stop it.
        "--clearenv",
    ]
    argv += ["--ro-bind", "/usr", "/usr"]
    for link in SYSTEM_LINKS:
        argv += ["--symlink", f"/usr/{Path(link).name}", link]
    for item in ETC_ALWAYS + (ETC_NETWORK if policy.allow_network else ()):
        argv += ["--ro-bind-try", item, item]
    if policy.allow_network:
        argv += ["--share-net"]
    argv += [
        "--proc", "/proc",
        "--dev", "/dev",
        "--size", str(TMP_BYTES),
        "--tmpfs", "/tmp",
        "--dir", HOME_IN_SANDBOX,
    ]  # fmt: skip
    mounts: dict[str, str] = {}
    for p in policy.read_paths:
        mounts[_check_remote_grant(str(p), "grant")] = "--ro-bind"
    for p in policy.write_paths:
        mounts[_check_remote_grant(str(p), "grant")] = "--bind"
    for p in policy.tool_roots:
        mounts.setdefault(
            _check_remote_grant(str(p), "program grant"), "--ro-bind"
        )
    workdir = "/tmp"
    if skill_dir is not None:
        mounts[skill_dir] = "--ro-bind"
        workdir = skill_dir
    for path in sorted(mounts, key=lambda p: p.count("/")):
        argv += [mounts[path], path, path]
    for name in policy.path_dirs:
        _check_remote_grant(name, "search folder")
    # Mirrors sandbox.py's own sandbox_env(): PATH built from nothing but
    # the system's own commands and granted search folders (so an approved
    # program cannot stand in for one of them), plus whatever the skill
    # itself was explicitly given (policy.env) -- never anything `--clearenv`
    # above just removed.
    for name, value in {
        "PATH": ":".join(["/usr/bin", "/bin", *policy.path_dirs]),
        "HOME": HOME_IN_SANDBOX,
        "TMPDIR": "/tmp",
        "LANG": "C.UTF-8",
        **policy.env,
    }.items():
        argv += ["--setenv", name, value]
    argv += ["--remount-ro", "/", "--chdir", workdir, "--", *command]
    return argv


class WSL2SandboxRunner:
    """The WSL2 counterpart to sandbox.py's `SandboxRunner`: the same
    `.run()` contract, so `runtime.py` could use it wherever phase 9's own
    dispatch decides a skill needs it -- not wired in yet; see the module
    docstring for why a WSL2 run's grants cannot simply be whatever a native
    Windows run's are. `max_workers` caps concurrent runs, matching the other
    two runners; there is no shared resource governor here either, for the
    same reason `sandbox_windows.py` has none."""

    def __init__(
        self,
        max_workers: int,
        *,
        audit: AuditLog,
        protected: Iterable[str] = (),
        distribution: str = "",
    ) -> None:
        self._audit = audit
        self.protected = tuple(protected)
        self._distribution = distribution
        self._slots = asyncio.Semaphore(max_workers)

    async def run(
        self,
        command: Sequence[str],
        policy: SandboxPolicy | None = None,
        *,
        skill_dir: Path | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        max_output_bytes: int = MAX_OUTPUT_BYTES,
    ) -> ProcessResult:
        policy = policy or SandboxPolicy()
        label = skill_dir.name if skill_dir else Path(command[0]).name
        run_id = uuid.uuid4().hex
        self._audit.write(
            "run.start", run_id,
            skill=label, skill_dir=str(skill_dir) if skill_dir else None,
            command=list(command),
            read_paths=[str(p) for p in policy.read_paths],
            write_paths=[str(p) for p in policy.write_paths],
            network=policy.allow_network, local_network=False,
            env_names=sorted(policy.env),
            program_roots=[str(p) for p in policy.tool_roots],
            path_dirs=list(policy.path_dirs),
            timeout_s=timeout_s,
            platform="wsl2", distribution=self._distribution or "default",
        )  # fmt: skip
        try:
            async with self._slots:
                result = await self._run(
                    run_id,
                    command,
                    policy,
                    skill_dir,
                    timeout_s,
                    max_output_bytes,
                )
        except BaseException as exc:
            self._audit.write(
                "run.failed", run_id, error=type(exc).__name__, detail=str(exc)
            )
            raise
        self._audit.write(
            "run.end", run_id,
            returncode=result.returncode,
            timed_out=result.timed_out,
            stopped=result.stopped,
            duration_s=round(result.duration_s, 3),
            stdout_chars=len(result.stdout),
            stderr_chars=len(result.stderr),
            stdout_truncated=result.stdout_truncated,
            stderr_truncated=result.stderr_truncated,
        )  # fmt: skip
        return result

    async def _run(
        self,
        run_id: str,
        command: Sequence[str],
        policy: SandboxPolicy,
        skill_dir: Path | None,
        timeout_s: float,
        max_output_bytes: int,
    ) -> ProcessResult:
        status = await wsl2_status(self._distribution)
        if not status.ready:
            raise WSL2Error(f"WSL2 is not ready: {status.detail}")
        if policy.allow_local_network:
            raise SandboxPolicyError(
                "the local network is never granted to a WSL2 run"
            )
        for raw in (
            *policy.read_paths,
            *policy.write_paths,
            *policy.tool_roots,
        ):
            _check_remote_grant(str(raw), "grant")
        remote_skill_dir: str | None = None
        try:
            if skill_dir is not None:
                remote_skill_dir = await self._copy_in(Path(skill_dir), run_id)
            argv = _build_wsl_argv(command, policy, skill_dir=remote_skill_dir)
            started = time.monotonic()
            code, out, err, timed_out = await self._exec(
                argv, timeout_s, max_output_bytes
            )
            return ProcessResult(
                returncode=code, stdout=out, stderr=err, timed_out=timed_out,
                stdout_truncated=len(out) >= max_output_bytes,
                stderr_truncated=len(err) >= max_output_bytes,
                duration_s=time.monotonic() - started,
            )  # fmt: skip
        finally:
            if remote_skill_dir is not None:
                await self._remove_in(remote_skill_dir)

    async def _copy_in(self, skill_dir: Path, run_id: str) -> str:
        source = _windows_path_to_mnt(skill_dir.resolve(strict=True))
        dest = f"/tmp/deskmate-skill-{run_id}"
        code, out, err = await _wsl_exec(
            "sh",
            "-c",
            f"cp -r {shlex.quote(source)} {shlex.quote(dest)}",
            distribution=self._distribution,
        )
        if code != 0:
            raise WSL2Error(
                f"could not copy the skill into WSL2: {(err or out).strip()}"
            )
        return dest

    async def _remove_in(self, remote_dir: str) -> None:
        await _wsl_exec(
            "rm", "-rf", remote_dir, distribution=self._distribution
        )

    async def _exec(
        self, argv: Sequence[str], timeout_s: float, max_output_bytes: int
    ) -> tuple[int, str, str, bool]:
        cmd = ["wsl.exe"]
        if self._distribution:
            cmd += ["--distribution", self._distribution]
        cmd += ["--", *argv]
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        assert proc.stdout is not None and proc.stderr is not None
        # Reading concurrently with `wait()`, as its own tasks, rather than
        # `communicate()` wrapped in `wait_for`: cancelling `communicate()`
        # on a timeout discards whatever it had already buffered, with no
        # way to recover it afterward (it is not safe to call a second
        # time). These two tasks are unaffected by the process being killed
        # below -- they just see EOF once its pipes close, returning
        # whatever was written up to then.
        out_task = asyncio.create_task(proc.stdout.read())
        err_task = asyncio.create_task(proc.stderr.read())
        timed_out = False
        try:
            await asyncio.wait_for(proc.wait(), timeout_s)
        except TimeoutError:
            timed_out = True
            proc.kill()
            await proc.wait()
        out = await out_task
        err = await err_task
        return (
            proc.returncode or 0,
            out[:max_output_bytes].decode(errors="replace"),
            err[:max_output_bytes].decode(errors="replace"),
            timed_out,
        )
