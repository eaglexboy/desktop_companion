"""The Bubblewrap sandbox for skill scripts (docs/ADR_SKILLS_AND_AGENT_ORCHESTRATION.md, §4.2
"Sandboxing & Security Enforcement Mechanism").

A sandboxed command sees the system's programs read-only, an empty private /tmp,
a minimal /dev, and only the paths in its `SandboxPolicy`. It has no network
unless the policy allows it, none of the daemon's environment, and cannot see or
signal other processes. Without `bwrap` nothing runs: there is no unsandboxed
fallback.

The policy is what the user has *granted*. A skill's own `deskmate.*` metadata
is only a request and is never turned into a policy here. Commands reach it
through brain/skills/runtime.py, which asks the permission broker first.

Memory, CPU and process-count limits come from brain/skills/limits.py, and the
network of a run that was granted one from brain/skills/network.py: its own,
reaching the internet but not this machine, and the local network only if that
was granted too. The files a run touches and the programs it starts are
recorded by brain/skills/trace.py. The only system calls refused are the ones
that would get around that record (brain/skills/seccomp.py).
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import os
import shutil
import sys
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from brain.constants import MEGABYTE
from brain.process import MAX_OUTPUT_BYTES, ProcessResult, run_process
from brain.skills.audit import AuditLog
from brain.skills.limits import Job, ResourceGovernor
from brain.skills.network import IsolatedNetwork
from brain.skills.seccomp import build_filter
from brain.skills.trace import Tracer
from brain.skills.unseen import Misses

BWRAP_MISSING = (
    "Bubblewrap ('bwrap') is required for sandboxed skills. "
    "Install 'bubblewrap' via your system package manager."
)
TMP_BYTES = 256 * MEGABYTE
DEFAULT_TIMEOUT_S = 60.0

_HOME_IN_SANDBOX = "/tmp/home"
# A task's own folders (brain/agents/folders.py), at the same places in every one of its commands.
SANDBOX_SCRATCH = "/tmp/task"
SANDBOX_OUTPUTS = "/tmp/outputs"
SANDBOX_HOME = (
    "/home/companion"  # the companion's own folder, for what it does on its own
)
# Needed by `systemd-run` outside the sandbox; the session bus has no place inside.
_HIDDEN_ENV = ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "INVOCATION_ID")
_SYSTEM_LINKS = ("/bin", "/sbin", "/lib", "/lib32", "/lib64")
# The only parts of /etc ever visible. `alternatives` is symlinks that many
# commands in /usr/bin resolve through; the rest is name resolution and TLS.
_ETC_ALWAYS = ("/etc/alternatives",)
_ETC_NETWORK = (
    "/etc/nsswitch.conf",
    "/etc/ssl/certs",
)  # resolv.conf and hosts are the sandbox's own: see brain/skills/network.py
# Never grantable, nor anything inside them. /run holds the session D-Bus and
# other control sockets.
_FORBIDDEN_TREES = (
    "/bin",
    "/boot",
    "/dev",
    "/etc",
    "/lib",
    "/lib32",
    "/lib64",
    "/proc",
    "/root",
    "/run",
    "/sbin",
    "/sys",
    "/usr",
    "/var/run",
)


class SandboxPolicyError(PermissionError):
    """A grant the sandbox refuses to make."""


@dataclass(frozen=True)
class SandboxPolicy:
    read_paths: tuple[Path, ...] = ()
    write_paths: tuple[Path, ...] = ()
    allow_network: bool = False  # the internet
    allow_local_network: bool = (
        False  # other devices on it too; needs allow_network
    )
    env: Mapping[str, str] = field(
        default_factory=dict
    )  # added to the minimal environment
    # The paths were resolved when they were approved (brain/skills/permissions.py):
    # one that leads somewhere else by now is refused.
    resolved: bool = False
    # Programs the user allowed this run to use that live outside the system's folders (brain/skills/programs.py):
    # folders and files shown read-only at their own paths, the links to recreate there as `(target, where)`, and
    # the folders to search for commands after the system's own. Never set from a skill or a model.
    tool_roots: tuple[Path, ...] = ()
    tool_links: tuple[tuple[str, str], ...] = ()
    path_dirs: tuple[str, ...] = ()
    # The task's own folders, shown at SANDBOX_SCRATCH (read and write) and SANDBOX_OUTPUTS (read). Set by
    # the daemon for folders it made; they are not a grant of anything of the user's.
    scratch: Path | None = None
    outputs: Path | None = None
    # The companion's own folder (read and write) at SANDBOX_HOME, only for what it does on its own.
    home: Path | None = None


# Places in a home directory that hold keys, tokens and sessions. A program is never shown any of them, even
# one the user approved: it is not where programs are installed.
SECRET_PLACES = frozenset(
    {
        ".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker", ".config",
        ".password-store", ".mozilla", ".pki", ".netrc", ".git-credentials",
        ".claude", "keyrings",
        # Windows: Credential Manager's and DPAPI's own stores, wherever under
        # AppData they turn up (checked by name, at any depth -- see below).
        "Credentials", "Vault", "Crypto",
    }
)  # fmt: skip

# Windows-only: environment variables naming system trees never grantable, read
# or write, through the ordinary approval flow -- a skill still sees the
# system's programs, through the AppContainer's own default ACL grants
# (confirmed live, ADR spike S3), not through this. Read fresh each call: a
# test may need to point them elsewhere, and they do not change in a real run.
_WINDOWS_TREE_VARS = (
    "SystemRoot", "windir", "ProgramFiles", "ProgramFiles(x86)",
    "ProgramW6432", "ProgramData",
)  # fmt: skip
# AppData is where almost every per-user Windows program lives (ADR spike S3:
# a skill's own interpreter there needs an explicit grant to even load) --
# unlike a Linux dot-folder, it cannot be blanket-refused for a *program*
# grant without breaking that case, so it is blocked only for an ordinary one
# the same way a dot-folder is, and `SECRET_PLACES` above still catches the
# specific credential stores nested inside it either way.
_WINDOWS_APPDATA_NAME = "AppData"
# The one part of AppData that is not an app's own settings or secrets: the
# user's actual %TEMP%, which many real tools (and pytest's own `tmp_path`,
# found live breaking this exact rule) put under AppData\Local\Temp. Carved
# out of the AppData block above rather than widening it, since the rest of
# AppData is still exactly what that rule means to catch.
_WINDOWS_APPDATA_TEMP = ("AppData", "Local", "Temp")


def check_grant(
    path: str | Path,
    protected: Iterable[Path] = (),
    home: Path | None = None,
    *,
    program: bool = False,
) -> Path:
    """The real path to bind for a requested grant, or SandboxPolicyError.

    Refused: relative or missing paths; the filesystem root; system trees; the
    home directory itself, anything containing it, and its dot-files (keys,
    tokens, settings); and anything inside or containing a `protected` path
    (the daemon's own state and code). Symlinks are resolved first.
    """
    asked = Path(path).expanduser()
    if not asked.is_absolute():
        raise SandboxPolicyError(f"grant {str(path)!r} is not an absolute path")
    try:
        real = asked.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise SandboxPolicyError(f"grant {str(path)!r} does not exist") from exc

    def refuse(why: str) -> SandboxPolicyError:
        return SandboxPolicyError(f"grant {str(real)!r} is refused: {why}")

    if real == Path(real.anchor):
        raise refuse("it is the whole filesystem")
    for tree in _FORBIDDEN_TREES:
        if real.is_relative_to(tree):
            raise refuse(f"{tree} is a system location")
    if sys.platform == "win32":
        for var in _WINDOWS_TREE_VARS:
            value = os.environ.get(var)
            if value and real.is_relative_to(value):
                raise refuse(f"{value} is a system location")
    home = (home or Path.home()).resolve()
    if home.is_relative_to(real):
        raise refuse("it contains the whole home directory")
    if real.is_relative_to(home):
        inside = real.relative_to(home).parts
        if program:
            # Programs are often installed in a hidden folder (nvm, cargo, pipx) or,
            # on Windows, under AppData: allowed there, but never next to keys.
            if any(part in SECRET_PLACES for part in inside):
                raise refuse("it is where keys and settings are kept")
        elif inside[0].startswith(".") or (
            inside[0] == _WINDOWS_APPDATA_NAME
            and inside[: len(_WINDOWS_APPDATA_TEMP)] != _WINDOWS_APPDATA_TEMP
        ):
            raise refuse(
                "hidden files in the home directory hold keys and settings"
            )
    for guarded in (Path(p).resolve() for p in protected):
        if real.is_relative_to(guarded) or guarded.is_relative_to(real):
            raise refuse(f"it overlaps the protected path {guarded}")
    return real


def build_argv(
    command: Sequence[str],
    policy: SandboxPolicy,
    *,
    bwrap: str,
    skill_dir: Path | None = None,
    protected: Iterable[Path] = (),
    network_args: Sequence[str] = (),
    seccomp_fd: int | None = None,
) -> list[str]:
    """The full `bwrap` command line. `skill_dir` (the skill's own package) is
    mounted read-only and is the working directory; it may sit inside a
    protected path, which an ordinary grant may not."""
    protected = tuple(protected)
    if policy.allow_local_network and not policy.allow_network:
        raise SandboxPolicyError("local network access needs network access")
    if policy.allow_network != bool(network_args):
        raise SandboxPolicyError(
            "a run has network arguments exactly when it is granted a network"
        )
    argv = [
        bwrap,
        "--unshare-all",
        "--unshare-user",
        "--disable-userns",
        "--die-with-parent",
        "--new-session",  # no injecting keystrokes into a controlling terminal
    ]
    for name in _HIDDEN_ENV:
        argv += ["--unsetenv", name]
    argv += ["--ro-bind", "/usr", "/usr"]
    for link in _SYSTEM_LINKS:
        if os.path.islink(link):
            argv += ["--symlink", os.readlink(link), link]
        elif os.path.isdir(link):
            argv += ["--ro-bind", link, link]
    etc = _ETC_ALWAYS + (_ETC_NETWORK if policy.allow_network else ())
    for item in etc:
        argv += ["--ro-bind-try", item, item]
    argv += network_args
    argv += [
        "--proc", "/proc",
        "--dev", "/dev",
        "--size", str(TMP_BYTES),
        "--tmpfs", "/tmp",
        "--dir", _HOME_IN_SANDBOX,
    ]  # fmt: skip

    def granted(path: Path) -> Path:
        real = check_grant(path, protected)
        if policy.resolved and real != Path(path):
            raise SandboxPolicyError(
                f"grant {str(path)!r} no longer leads where it did when approved"
            )
        return real

    mounts: dict[Path, str] = {}
    for p in policy.read_paths:
        mounts[granted(p)] = "--ro-bind"
    for p in policy.write_paths:
        mounts[granted(p)] = "--bind"
    for p in policy.tool_roots:
        # shown, never changeable; a folder the run may also write stays writable
        mounts.setdefault(check_grant(p, protected, program=True), "--ro-bind")
    workdir = "/tmp"
    if skill_dir is not None:
        real = Path(skill_dir).resolve(strict=True)
        if any(
            w.is_relative_to(real) or real.is_relative_to(w)
            for w, m in mounts.items()
            if m == "--bind"
        ):
            raise SandboxPolicyError(
                f"a skill may not write to its own package {str(real)!r}"
            )
        mounts[real] = "--ro-bind"
        workdir = str(real)
    # Parents before children, so that the narrower grant is the one that applies.
    for path in sorted(mounts, key=lambda p: len(p.parts)):
        argv += [mounts[path], str(path), str(path)]
    for source, where, mode in (
        (policy.scratch, SANDBOX_SCRATCH, "--bind"),
        (policy.outputs, SANDBOX_OUTPUTS, "--ro-bind"),
        (policy.home, SANDBOX_HOME, "--bind"),
    ):
        if source is None:
            continue
        real = Path(source).resolve(strict=True)
        if not real.is_dir() or any(
            real.is_relative_to(g) or Path(g).resolve().is_relative_to(real)
            for g in protected
        ):
            raise SandboxPolicyError(f"task folder {str(real)!r} is refused")
        argv += [mode, str(real), where]
    for target, where in policy.tool_links:
        if not os.path.isabs(where) or "\0" in target + where:
            raise SandboxPolicyError(f"link {where!r} is refused")
        if any(Path(where).is_relative_to(t) for t in _FORBIDDEN_TREES):
            raise SandboxPolicyError(f"link {where!r} is in a system location")
        argv += ["--symlink", target, where]
    if seccomp_fd is not None:
        argv += ["--seccomp", str(seccomp_fd)]
    argv += ["--remount-ro", "/", "--chdir", workdir, "--", *command]
    return argv


def sandbox_env(
    extra: Mapping[str, str], path_dirs: Sequence[str] = ()
) -> dict[str, str]:
    """Built from nothing: the daemon's environment holds API keys. The system's
    commands come first, so an approved program cannot stand in for one of them.
    """
    for each in path_dirs:
        if not os.path.isabs(each) or ":" in each or "\n" in each:
            raise SandboxPolicyError(f"search folder {each!r} is refused")
    return {
        "PATH": ":".join(["/usr/bin", "/bin", *path_dirs]),
        "HOME": _HOME_IN_SANDBOX,
        "TMPDIR": "/tmp",
        "LANG": "C.UTF-8",
        **extra,
    }


def _filter_fd() -> int:
    """The system-call filter, readable once, for bwrap."""
    read, write = os.pipe()
    os.write(write, build_filter())  # far below the pipe's buffer
    os.close(write)
    return read


def full_trace(_skill: str | None) -> str:
    return "full"


def find_bwrap() -> str:
    found = shutil.which("bwrap")
    if found is None:
        raise RuntimeError(BWRAP_MISSING)
    return found


def sandbox_available() -> bool:
    """Whether a skill could run here at all (docs/ADR_WINDOWS_PORT.md §2.5).
    On Linux: `bwrap` installed. On Windows: always -- AppContainer and Job
    Objects (brain/skills/sandbox_windows.py) are part of every real install
    and need nothing extra, unlike `bwrap`. Checked fresh each time, like
    `find_bwrap()` always has been; nothing here caches it."""
    if sys.platform == "win32":
        return True
    return shutil.which("bwrap") is not None


class SandboxRunner:
    """Runs sandboxed commands, at most `max_workers` at a time
    (`[skills] max_script_workers`), all under the governor's shared limits.
    `trace_level(skill)` says how much of a run's file and program activity to
    record (`SkillsConfig.file_audit_for`); it is asked for every run, with None
    for a command that belongs to no skill.
    Waiting for a worker or for memory, and time spent paused at the memory
    cap, do not count against a command's time limit."""

    def __init__(
        self,
        max_workers: int,
        *,
        governor: ResourceGovernor,
        audit: AuditLog,
        protected: Iterable[Path] = (),
        trace_level: Callable[[str | None], str] = full_trace,
    ) -> None:
        self._trace_level = trace_level
        self._governor = governor
        self._audit = audit
        self._slots = asyncio.Semaphore(max_workers)
        self._protected = (*protected, audit.directory)
        self.protected = self._protected  # what no run is ever shown

    async def run(
        self,
        command: Sequence[str],
        policy: SandboxPolicy | None = None,
        *,
        skill_dir: Path | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        max_output_bytes: int = MAX_OUTPUT_BYTES,
    ) -> ProcessResult:
        """No policy means no grants at all. Raises RuntimeError without bwrap
        or the means to limit resources or to isolate a granted network, and SandboxPolicyError for a refused
        grant; a command that fails, times out or is stopped is reported in the
        result.
        """
        policy = policy or SandboxPolicy()
        label = skill_dir.name if skill_dir else Path(command[0]).name
        run_id = uuid.uuid4().hex
        level = self._trace_level(skill_dir.name if skill_dir else None)
        # Written before anything starts: a run that cannot be recorded does not happen.
        self._audit.write(
            "run.start",
            run_id,
            skill=label,
            skill_dir=str(skill_dir) if skill_dir else None,
            command=list(command),
            read_paths=[str(p) for p in policy.read_paths],
            write_paths=[str(p) for p in policy.write_paths],
            network=policy.allow_network,
            local_network=policy.allow_local_network,
            env_names=sorted(policy.env),  # names only: values may be secrets
            program_roots=[str(p) for p in policy.tool_roots],
            path_dirs=list(policy.path_dirs),
            timeout_s=timeout_s,
            file_audit=level,
        )
        try:
            result = await self._run(
                run_id,
                label,
                level,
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
            "run.end",
            run_id,
            returncode=result.returncode,
            timed_out=result.timed_out,
            stopped=result.stopped,
            duration_s=round(result.duration_s, 3),
            stdout_chars=len(result.stdout),
            stderr_chars=len(result.stderr),
            stdout_truncated=result.stdout_truncated,
            stderr_truncated=result.stderr_truncated,
        )
        return result

    async def _run(
        self,
        run_id: str,
        label: str,
        level: str,
        command: Sequence[str],
        policy: SandboxPolicy,
        skill_dir: Path | None,
        timeout_s: float,
        max_output_bytes: int,
    ) -> ProcessResult:
        bwrap = find_bwrap()

        misses = Misses()

        def record(event: str, fields: Mapping[str, object]) -> None:
            misses.note(event, fields)
            self._audit.write(event, run_id, **fields)

        async with self._slots, self._governor.job(label) as job:
            job.record = record
            network = (
                self._network(policy, record, job)
                if policy.allow_network
                else None
            )
            tracer = (
                None
                if level == "off"
                else Tracer(
                    level,
                    parent=self._audit.directory,
                    record=record,
                    failed=job.stop,
                )
            )
            async with (
                network or contextlib.nullcontext(),
                tracer or contextlib.nullcontext(),
            ):
                seccomp = _filter_fd()
                try:
                    argv = build_argv(
                        command,
                        policy,
                        bwrap=bwrap,
                        skill_dir=skill_dir,
                        protected=self._protected,
                        network_args=network.bwrap_args if network else (),
                        seccomp_fd=seccomp,
                    )
                    prefix, outer_env = job.wrap()
                    # bwrap passes its environment on, which keeps values off the command line.
                    result = await run_process(
                        [*prefix, *(tracer.argv if tracer else ()), *argv],
                        env={
                            **outer_env,
                            **sandbox_env(policy.env, policy.path_dirs),
                        },
                        timeout_s=timeout_s,
                        max_output_bytes=max_output_bytes,
                        paused=job.paused,
                        pass_fds=(
                            seccomp,
                            *(network.pass_fds if network else ()),
                        ),
                        after_start=network.attach if network else None,
                    )
                finally:
                    os.close(seccomp)
            # after the trace and the network are closed, which can still stop a run
            result = dataclasses.replace(result, stopped=job.stopped)
            if result.ok:
                return result
            hidden = await asyncio.to_thread(
                misses.hidden,
                [
                    *policy.read_paths,
                    *policy.write_paths,
                    *policy.tool_roots,
                    *([skill_dir] if skill_dir else []),
                    # the program's own links, also as they are named through a linked folder
                    *(Path(where) for _, where in policy.tool_links),
                    *(
                        Path(where).parent.resolve() / Path(where).name
                        for _, where in policy.tool_links
                    ),
                ],
            )
            if hidden:
                record("run.unseen", {"paths": list(hidden)})
            return dataclasses.replace(result, unseen=hidden)

    @staticmethod
    def _network(
        policy: SandboxPolicy,
        record: Callable[[str, Mapping[str, object]], None],
        job: Job,
    ) -> IsolatedNetwork:
        return IsolatedNetwork(
            allow_local=policy.allow_local_network,
            record=record,
            failed=job.stop,
        )
