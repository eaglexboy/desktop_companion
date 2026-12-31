"""The Windows counterpart to brain/skills/sandbox.py's Bubblewrap sandbox
(docs/ADR_WINDOWS_PORT.md §2.5, "phase 8"): AppContainer for isolation, a Job
Object for limits and lifetime, and `WindowsNetworkBroker` (network_windows.py)
for the network a bare AppContainer cannot have on its own.

Built on spikes S3-S5 in the ADR's journal, each already run live on this
machine before any of this was written:

  * A capability-less AppContainer process can open a file by its exact path
    under an ordinary NTFS grant, but cannot list a directory's contents even
    with the same grant (S3, re-confirmed with the per-container SID in S4) --
    so a granted directory here is usable for files the skill already knows
    the name of, not for browsing. A files-enumeration broker, mirroring the
    network one, is identified as needed but not yet built (S4).
  * `JOB_OBJECT_LIMIT_PROCESS_MEMORY` fails the allocation that would exceed
    it, rather than killing the process outright (S5) -- the static cap here
    behaves that way, not as a hard kill.
  * `JOB_OBJECT_LIMIT_ACTIVE_PROCESS` and kill-on-close both work exactly as
    documented, with no administrator rights (S3, S5).
  * Launching a program outside the system's own folders needs an explicit
    read+execute grant on its own install location before an AppContainer
    token can even load it (`STATUS_DLL_NOT_FOUND` otherwise, S3) -- a real
    install step's job, not this per-run launcher's; not done here.

What this deliberately does not match from the Linux sandbox, each a recorded
decision, not an oversight:

  * No live, reactive, multi-run-sharing resource governor (brain/skills/limits.py's
    `ResourceGovernor`): that whole design is shaped around cgroups and
    `systemd-run`, which have no Windows equivalent, and reproducing its
    adaptive throttle-then-ask-the-user flow with Job Objects (suspending via
    an undocumented API, watching for notification-limit messages on a
    completion port) is real, separate work. Limits here are static, sized
    once per run from the system as it is when the run starts.
  * No file/program execution tracing (brain/skills/trace.py is `strace`-based,
    Linux only) -- the audit log here only has what Job Objects and the
    launch itself can report, matching §2.5's "Audit on Windows" note.
  * `policy.scratch`/`policy.outputs` are not remapped to the fixed internal
    paths Linux uses (`/tmp/task`, `/tmp/outputs`): instead their real paths
    are ACL-granted like any other write/read path and given to the run
    through `DESKMATE_TASK_SCRATCH`/`DESKMATE_TASK_OUTPUTS` -- a Windows
    directory junction could reproduce Linux's fixed-path behaviour without
    administrator rights, but that was not spiked, so it is not assumed here.
  * `policy.tool_links` (a program recreated at a different path than where it
    lives) is not implemented: a real Windows symbolic link needs
    `SeCreateSymbolicLinkPrivilege` or Developer Mode, neither assumed by this
    port's "no administrator rights, no extra setup" rule, and an unprivileged
    NTFS junction was not tried.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import ctypes.wintypes as wt
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from brain.constants import MEGABYTE
from brain.process import MAX_OUTPUT_BYTES, ProcessResult
from brain.skills.audit import AuditLog
from brain.skills.files_windows import WindowsFilesBroker
from brain.skills.limits import MEMORY_SHARE
from brain.skills.network_windows import WindowsNetworkBroker
from brain.skills.sandbox import SandboxPolicy, SandboxPolicyError, check_grant

DEFAULT_TIMEOUT_S = 60.0
TMP_BYTES = 256 * MEGABYTE  # matches sandbox.py's Linux tmpfs size: the same
# budget, watched by polling instead of enforced for free by the filesystem.
TMP_WATCH_S = 2.0
CONNECT_HANDLE_COUNT = 2  # the network broker's control pipe, when granted

CPU_RESERVE_SHARE = 8  # one core in this many is never given to a run
ACTIVE_PROCESS_LIMIT = 16  # generous for one skill command and its own helpers
JOIN_TIMEOUT_S = 5.0

# --- flags and constants, read from this machine's own SDK headers, not memory ----------

HANDLE_FLAG_INHERIT = 0x00000001
CREATE_SUSPENDED = 0x00000004
CREATE_NO_WINDOW = 0x08000000
CREATE_UNICODE_ENVIRONMENT = 0x00000400
EXTENDED_STARTUPINFO_PRESENT = 0x00080000
STARTF_USESTDHANDLES = 0x00000100
PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002
PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x00020009
WAIT_TIMEOUT = 0x00000102
WAIT_OBJECT_0 = 0x00000000
INFINITE = 0xFFFFFFFF

JobObjectExtendedLimitInformation = 9
JobObjectBasicUIRestrictions = 4
JobObjectCpuRateControlInformation = 15

JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
# winnt.h's own JOB_OBJECT_UILIMIT_ALL is 0x3FF (adding IME 0x100 and
# INJECTION 0x200 to the original 8 flags below), but on a real Windows 10
# box (verified live: an isolated SetInformationJobObject call for each bit)
# either of those two newer bits alone makes the call fail with
# ERROR_INVALID_PARAMETER -- not just unsupported-and-ignored, the whole call
# fails. The original 8 flags all set together still work, so this uses only
# those, not the header's own constant.
JOB_OBJECT_UILIMIT_ALL = 0x000000FF
JOB_OBJECT_CPU_RATE_CONTROL_ENABLE = 0x1
JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP = 0x4


class SandboxError(RuntimeError):
    """A run could not be set up or torn down safely."""


class _SecurityAttributes(ctypes.Structure):
    _fields_ = [
        ("nLength", wt.DWORD),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", wt.BOOL),
    ]


class _SidAndAttributes(ctypes.Structure):
    _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wt.DWORD)]


class _SecurityCapabilities(ctypes.Structure):
    _fields_ = [
        ("AppContainerSid", ctypes.c_void_p),
        ("Capabilities", ctypes.POINTER(_SidAndAttributes)),
        ("CapabilityCount", wt.DWORD),
        ("Reserved", wt.DWORD),
    ]


class _StartupInfoW(ctypes.Structure):
    _fields_ = [
        ("cb", wt.DWORD), ("lpReserved", wt.LPWSTR), ("lpDesktop", wt.LPWSTR),
        ("lpTitle", wt.LPWSTR), ("dwX", wt.DWORD), ("dwY", wt.DWORD),
        ("dwXSize", wt.DWORD), ("dwYSize", wt.DWORD), ("dwXCountChars", wt.DWORD),
        ("dwYCountChars", wt.DWORD), ("dwFillAttribute", wt.DWORD), ("dwFlags", wt.DWORD),
        ("wShowWindow", wt.WORD), ("cbReserved2", wt.WORD), ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", wt.HANDLE), ("hStdOutput", wt.HANDLE), ("hStdError", wt.HANDLE),
    ]  # fmt: skip


class _StartupInfoExW(ctypes.Structure):
    _fields_ = [
        ("StartupInfo", _StartupInfoW),
        ("lpAttributeList", ctypes.c_void_p),
    ]


class _ProcessInformation(ctypes.Structure):
    _fields_ = [
        ("hProcess", wt.HANDLE), ("hThread", wt.HANDLE),
        ("dwProcessId", wt.DWORD), ("dwThreadId", wt.DWORD),
    ]  # fmt: skip


class _IoCounters(ctypes.Structure):
    _fields_ = [(n, ctypes.c_uint64) for n in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
        "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
    )]  # fmt: skip


class _JobObjectBasicLimitInformation(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wt.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wt.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wt.DWORD),
        ("SchedulingClass", wt.DWORD),
    ]


class _JobObjectExtendedLimitInformation(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JobObjectBasicLimitInformation),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _JobObjectBasicUiRestrictions(ctypes.Structure):
    _fields_ = [("UIRestrictionsClass", wt.DWORD)]


class _CpuRateUnion(ctypes.Union):
    _fields_ = [("CpuRate", wt.DWORD), ("Weight", wt.DWORD)]


class _JobObjectCpuRateControlInformation(ctypes.Structure):
    _fields_ = [("ControlFlags", wt.DWORD), ("u", _CpuRateUnion)]


class _MemoryStatusEx(ctypes.Structure):
    _fields_ = [
        ("dwLength", wt.DWORD),
        ("dwMemoryLoad", wt.DWORD),
        ("ullTotalPhys", ctypes.c_uint64),
        ("ullAvailPhys", ctypes.c_uint64),
        ("ullTotalPageFile", ctypes.c_uint64),
        ("ullAvailPageFile", ctypes.c_uint64),
        ("ullTotalVirtual", ctypes.c_uint64),
        ("ullAvailVirtual", ctypes.c_uint64),
        ("ullAvailExtendedVirtual", ctypes.c_uint64),
    ]


_k32: Any = None
_userenv: Any = None
_advapi32: Any = None


def _load_dll(name: str) -> Any:
    if sys.platform != "win32":
        # Also what lets type checkers know that WinDLL exists below.
        raise SandboxError("the Windows sandbox only works on Windows")
    return ctypes.WinDLL(name, use_last_error=True)


def _kernel32() -> Any:
    global _k32
    if _k32 is not None:
        return _k32
    dll = _load_dll("kernel32")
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
        wt.HANDLE, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p,
    ]  # fmt: skip
    dll.ReadFile.restype = wt.BOOL
    dll.CancelIoEx.argtypes = [wt.HANDLE, ctypes.c_void_p]
    dll.CancelIoEx.restype = wt.BOOL
    dll.CreateProcessW.argtypes = [
        wt.LPCWSTR, wt.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, wt.BOOL,
        wt.DWORD, ctypes.c_void_p, wt.LPCWSTR, ctypes.c_void_p, ctypes.c_void_p,
    ]  # fmt: skip
    dll.CreateProcessW.restype = wt.BOOL
    dll.InitializeProcThreadAttributeList.argtypes = [
        ctypes.c_void_p, wt.DWORD, wt.DWORD, ctypes.POINTER(ctypes.c_size_t),
    ]  # fmt: skip
    dll.InitializeProcThreadAttributeList.restype = wt.BOOL
    dll.UpdateProcThreadAttribute.argtypes = [
        ctypes.c_void_p, wt.DWORD, ctypes.c_size_t, ctypes.c_void_p,
        ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p,
    ]  # fmt: skip
    dll.UpdateProcThreadAttribute.restype = wt.BOOL
    dll.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
    dll.DeleteProcThreadAttributeList.restype = None
    dll.CreateJobObjectW.argtypes = [ctypes.c_void_p, wt.LPCWSTR]
    dll.CreateJobObjectW.restype = wt.HANDLE
    dll.SetInformationJobObject.argtypes = [
        wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD,
    ]  # fmt: skip
    dll.SetInformationJobObject.restype = wt.BOOL
    dll.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
    dll.AssignProcessToJobObject.restype = wt.BOOL
    dll.TerminateJobObject.argtypes = [wt.HANDLE, wt.UINT]
    dll.TerminateJobObject.restype = wt.BOOL
    dll.ResumeThread.argtypes = [wt.HANDLE]
    dll.ResumeThread.restype = wt.DWORD
    dll.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
    dll.WaitForSingleObject.restype = wt.DWORD
    dll.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
    dll.GetExitCodeProcess.restype = wt.BOOL
    dll.TerminateProcess.argtypes = [wt.HANDLE, wt.UINT]
    dll.TerminateProcess.restype = wt.BOOL
    dll.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(_MemoryStatusEx)]
    dll.GlobalMemoryStatusEx.restype = wt.BOOL
    dll.LocalFree.argtypes = [ctypes.c_void_p]
    dll.LocalFree.restype = ctypes.c_void_p
    _k32 = dll
    return dll


def _userenv_dll() -> Any:
    global _userenv
    if _userenv is not None:
        return _userenv
    dll = _load_dll("userenv")
    dll.CreateAppContainerProfile.argtypes = [
        wt.LPCWSTR, wt.LPCWSTR, wt.LPCWSTR, ctypes.c_void_p, wt.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
    ]  # fmt: skip
    dll.CreateAppContainerProfile.restype = ctypes.c_long
    dll.DeriveAppContainerSidFromAppContainerName.argtypes = [
        wt.LPCWSTR, ctypes.POINTER(ctypes.c_void_p),
    ]  # fmt: skip
    dll.DeriveAppContainerSidFromAppContainerName.restype = ctypes.c_long
    dll.DeleteAppContainerProfile.argtypes = [wt.LPCWSTR]
    dll.DeleteAppContainerProfile.restype = ctypes.c_long
    _userenv = dll
    return dll


def _advapi32_dll() -> Any:
    global _advapi32
    if _advapi32 is not None:
        return _advapi32
    dll = _load_dll("advapi32")
    dll.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
    ]  # fmt: skip
    dll.ConvertSidToStringSidW.restype = wt.BOOL
    dll.FreeSid.argtypes = [ctypes.c_void_p]
    dll.FreeSid.restype = ctypes.c_void_p
    _advapi32 = dll
    return dll


def _last_error() -> int:
    """GetLastError of the calling thread (0 anywhere but Windows, where there is none)."""
    return ctypes.get_last_error() if sys.platform == "win32" else 0


def _check(ok: object, what: str) -> None:
    if not ok:
        raise SandboxError(f"{what} failed, GetLastError={_last_error()}")


def _sid_string(sid: ctypes.c_void_p) -> str:
    advapi = _advapi32_dll()
    out = ctypes.c_void_p()
    _check(
        advapi.ConvertSidToStringSidW(sid, ctypes.byref(out)),
        "ConvertSidToStringSidW",
    )
    try:
        return ctypes.wstring_at(out)
    finally:
        _kernel32().LocalFree(out)


def _memory_status() -> _MemoryStatusEx:
    status = _MemoryStatusEx(dwLength=ctypes.sizeof(_MemoryStatusEx))
    _check(
        _kernel32().GlobalMemoryStatusEx(ctypes.byref(status)),
        "GlobalMemoryStatusEx",
    )
    return status


def _env_block(env: Mapping[str, str]) -> ctypes.Array:
    """A `CREATE_UNICODE_ENVIRONMENT`-style block: each `NAME=value\\0`, in
    order, ending with one more `\\0`. Windows does not require sorting
    despite some documentation folklore; this still sorts, for a stable,
    diffable audit record of `env_names`."""
    text = "".join(f"{k}={v}\0" for k, v in sorted(env.items())) + "\0"
    return ctypes.create_unicode_buffer(text)


async def _icacls(*args: str) -> None:
    proc = await asyncio.create_subprocess_exec(
        "icacls.exe", *args,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )  # fmt: skip
    out, err = await proc.communicate()
    if proc.returncode != 0:
        raise SandboxError(
            f"icacls {' '.join(args)} failed: {(err or out).decode(errors='replace').strip()}"
        )


async def _grant(path: Path, sid: str, *, write: bool) -> None:
    mode = "(OI)(CI)M" if write else "(OI)(CI)RX"
    await _icacls(str(path), "/grant", f"*{sid}:{mode}")


async def _revoke(path: Path, sid: str) -> None:
    with contextlib.suppress(SandboxError):
        await _icacls(str(path), "/remove", f"*{sid}")


class _Capture:
    """The Windows counterpart to brain/process.py's `_Capture`: reads an
    inheritable pipe end on a background thread (`ReadFile` has no asyncio-
    native way to wait on it), keeping the first `limit` bytes."""

    def __init__(self, handle: int, limit: int) -> None:
        self._handle = handle
        self._limit = limit
        self._data = bytearray()
        self.truncated = False
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def join(self, timeout_s: float) -> bool:
        self._thread.join(timeout_s)
        return not self._thread.is_alive()

    def _run(self) -> None:
        k32 = _kernel32()
        buf = ctypes.create_string_buffer(65536)
        got = wt.DWORD()
        while k32.ReadFile(
            self._handle, buf, len(buf), ctypes.byref(got), None
        ):
            if not got.value:
                break
            chunk = buf.raw[: got.value]
            room = self._limit - len(self._data)
            self._data += chunk[:room]
            self.truncated = self.truncated or len(chunk) > room

    @property
    def text(self) -> str:
        return self._data.decode(errors="replace")


class WindowsSandboxRunner:
    """The Windows counterpart to sandbox.py's `SandboxRunner`: same `.run()`
    contract, so `brain/skills/runtime.py` can use either without knowing
    which. `max_workers` caps how many runs this process launches at a time;
    there is no shared, reactive resource pool here the way Linux's
    `ResourceGovernor` is (see the module docstring) -- each run's Job Object
    limits are sized once, from the system as it is when that run starts."""

    def __init__(
        self,
        max_workers: int,
        *,
        audit: AuditLog,
        protected: Iterable[Path] = (),
    ) -> None:
        self._audit = audit
        self._protected = (*protected, audit.directory)
        self.protected = self._protected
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
            skill=label,
            skill_dir=str(skill_dir) if skill_dir else None,
            command=list(command),
            read_paths=[str(p) for p in policy.read_paths],
            write_paths=[str(p) for p in policy.write_paths],
            network=policy.allow_network,
            local_network=policy.allow_local_network,
            env_names=sorted(policy.env),
            program_roots=[str(p) for p in policy.tool_roots],
            path_dirs=list(policy.path_dirs),
            timeout_s=timeout_s,
            platform="windows",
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
        def record(
            event: str, fields: Mapping[str, object] | None = None
        ) -> None:
            self._audit.write(event, run_id, **(fields or {}))

        profile = f"deskmateskill{run_id}"
        userenv = _userenv_dll()
        sid = ctypes.c_void_p()
        hr = userenv.CreateAppContainerProfile(
            profile, "Deskmate skill run", "A deskmate skill run", None, 0, ctypes.byref(sid)
        )  # fmt: skip
        if hr != 0:
            raise SandboxError(
                f"CreateAppContainerProfile failed, hresult={hr:#x}"
            )
        sid_text = _sid_string(sid)
        scratch = Path(tempfile.mkdtemp(prefix="deskmate-skill-"))
        granted: list[Path] = []
        try:
            await self._grant_all(policy, skill_dir, scratch, sid_text, granted)
            return await self._launch(
                run_id, command, policy, skill_dir, scratch, sid, timeout_s,
                max_output_bytes, record, granted,
            )  # fmt: skip
        finally:
            for path in granted:
                await _revoke(path, sid_text)
            shutil.rmtree(scratch, ignore_errors=True)
            userenv.DeleteAppContainerProfile(profile)

    async def _grant_all(
        self,
        policy: SandboxPolicy,
        skill_dir: Path | None,
        scratch: Path,
        sid_text: str,
        granted: list[Path],
    ) -> None:
        async def grant(path: Path, *, write: bool) -> None:
            await _grant(path, sid_text, write=write)
            granted.append(path)

        for raw in policy.read_paths:
            await grant(check_grant(raw, self._protected), write=False)
        for raw in policy.write_paths:
            await grant(check_grant(raw, self._protected), write=True)
        for raw in policy.tool_roots:
            await grant(
                check_grant(raw, self._protected, program=True), write=False
            )
        if skill_dir is not None:
            await grant(Path(skill_dir).resolve(strict=True), write=False)
        await grant(scratch, write=True)
        for source, write in (
            (policy.scratch, True),
            (policy.outputs, False),
            (policy.home, True),
        ):
            if source is not None:
                await grant(Path(source).resolve(strict=True), write=write)

    async def _launch(
        self,
        run_id: str,
        command: Sequence[str],
        policy: SandboxPolicy,
        skill_dir: Path | None,
        scratch: Path,
        sid: ctypes.c_void_p,
        timeout_s: float,
        max_output_bytes: int,
        record: Callable[..., None],
        granted: Sequence[Path],
    ) -> ProcessResult:
        k32 = _kernel32()
        env = _build_env(policy, scratch, skill_dir)
        exe = shutil.which(command[0], path=env["PATH"])
        if exe is None:
            raise SandboxPolicyError(
                f"{command[0]!r} is not on this run's PATH"
            )
        cmdline = subprocess.list2cmdline([exe, *command[1:]])

        out_r, out_w = _pipe_pair()
        err_r, err_w = _pipe_pair()
        broker = (
            WindowsNetworkBroker(
                allow_local=policy.allow_local_network, record=record,
                failed=lambda why: record("run.stopped", {"reason": why}),
            )
            if policy.allow_network
            else None
        )  # fmt: skip
        # Unlike the network broker, this one serves every run: a granted
        # path is useless for `os.listdir` without it (spike S4), with or
        # without a network grant.
        files_broker = WindowsFilesBroker(
            granted=granted, record=record,
            failed=lambda why: record("run.stopped", {"reason": why}),
        )  # fmt: skip
        if broker is not None:
            # What net_shim_windows.py's `install()` reads to find its own
            # inherited ends of the control pipe -- the same two names
            # test_network_windows.py's child scripts use. Handle *values*
            # stay numerically identical in the child (Windows handle
            # inheritance, unlike a Unix fd renumbering), so the parent's own
            # values are exactly what the child needs.
            env["DESKMATE_NET_PIPE_IN"] = str(broker.control_handles[0])
            env["DESKMATE_NET_PIPE_OUT"] = str(broker.control_handles[1])
        env["DESKMATE_FILES_PIPE_IN"] = str(files_broker.control_handles[0])
        env["DESKMATE_FILES_PIPE_OUT"] = str(files_broker.control_handles[1])
        _write_sitecustomize(scratch, with_net=broker is not None)
        # Added *after* `_build_env`, not inside it, so a skill's own
        # `policy.env["PYTHONPATH"]` (merged into `env` last, in
        # `_build_env`) is extended rather than silently overridden.
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = (
            f"{scratch};{existing}" if existing else str(scratch)
        )
        job = k32.CreateJobObjectW(None, None)
        _check(job, "CreateJobObjectW")
        pi = None
        try:
            _set_job_limits(job)
            extra_handles = (
                *(broker.control_handles if broker else ()),
                *files_broker.control_handles,
            )
            pi = _create_suspended(
                cmdline, sid, env, out_w, err_w, extra_handles
            )
            k32.CloseHandle(out_w)
            k32.CloseHandle(err_w)
            _check(
                k32.AssignProcessToJobObject(job, pi.hProcess),
                "AssignProcessToJobObject",
            )
            if broker is not None:
                await broker.__aenter__()
                await broker.attach(pi.hProcess)
                k32.CloseHandle(broker.control_handles[0])
                k32.CloseHandle(broker.control_handles[1])
            await files_broker.__aenter__()
            await files_broker.attach()
            k32.CloseHandle(files_broker.control_handles[0])
            k32.CloseHandle(files_broker.control_handles[1])
            out, err = _Capture(out_r, max_output_bytes), _Capture(
                err_r, max_output_bytes
            )
            out.start()
            err.start()
            k32.ResumeThread(pi.hThread)
            started = time.monotonic()
            stop_watch = asyncio.Event()
            watcher = asyncio.create_task(
                _watch_scratch(scratch, job, stop_watch, record)
            )
            timed_out = False
            try:
                await asyncio.wait_for(
                    asyncio.get_running_loop().run_in_executor(
                        None, k32.WaitForSingleObject, pi.hProcess, INFINITE
                    ),
                    timeout_s,
                )
            except TimeoutError:
                timed_out = True
                k32.TerminateJobObject(job, 1)
            finally:
                stop_watch.set()
                await watcher
            code = wt.DWORD()
            k32.GetExitCodeProcess(pi.hProcess, ctypes.byref(code))
            await asyncio.get_running_loop().run_in_executor(
                None, out.join, TMP_WATCH_S
            )
            await asyncio.get_running_loop().run_in_executor(
                None, err.join, TMP_WATCH_S
            )
            return ProcessResult(
                returncode=code.value,
                stdout=out.text,
                stderr=err.text,
                timed_out=timed_out,
                stdout_truncated=out.truncated,
                stderr_truncated=err.truncated,
                duration_s=time.monotonic() - started,
                stopped=watcher.result() or "",
            )
        finally:
            if broker is not None:
                await broker.__aexit__(None, None, None)
            await files_broker.__aexit__(None, None, None)
            if pi is not None:
                k32.CloseHandle(pi.hThread)
                k32.CloseHandle(pi.hProcess)
            k32.CloseHandle(job)
            k32.CloseHandle(out_r)
            k32.CloseHandle(err_r)


def _pipe_pair() -> tuple[int, int]:
    """An inheritable anonymous pipe; the write end is for the child, the read
    end for us. `CreatePipe`'s own default (no security attributes) makes
    *neither* end inheritable (easy to miss -- see network_windows.py, S3e)."""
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
    _check(
        _kernel32().SetHandleInformation(read.value, HANDLE_FLAG_INHERIT, 0),
        "SetHandleInformation",
    )
    if read.value is None or write.value is None:
        raise SandboxError("CreatePipe gave no handle")
    return read.value, write.value


def _create_suspended(
    cmdline: str,
    sid: ctypes.c_void_p,
    env: Mapping[str, str],
    stdout_h: int,
    stderr_h: int,
    extra_handles: Sequence[int],
) -> _ProcessInformation:
    k32 = _kernel32()
    cap_list = (_SidAndAttributes * 0)()
    seccap = _SecurityCapabilities(
        AppContainerSid=sid,
        Capabilities=ctypes.cast(cap_list, ctypes.POINTER(_SidAndAttributes)),
        CapabilityCount=0,
    )
    handles = (wt.HANDLE * (2 + len(extra_handles)))(
        stdout_h, stderr_h, *extra_handles
    )

    attr_count = 2
    size = ctypes.c_size_t(0)
    k32.InitializeProcThreadAttributeList(
        None, attr_count, 0, ctypes.byref(size)
    )
    attr_buf = ctypes.create_string_buffer(size.value)
    attr_list = ctypes.cast(attr_buf, ctypes.c_void_p)
    _check(
        k32.InitializeProcThreadAttributeList(
            attr_list, attr_count, 0, ctypes.byref(size)
        ),
        "InitializeProcThreadAttributeList",
    )
    try:
        _check(
            k32.UpdateProcThreadAttribute(
                attr_list, 0, PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES,
                ctypes.byref(seccap), ctypes.sizeof(seccap), None, None,
            ),
            "UpdateProcThreadAttribute(SECURITY_CAPABILITIES)",
        )  # fmt: skip
        _check(
            k32.UpdateProcThreadAttribute(
                attr_list, 0, PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                handles, ctypes.sizeof(handles), None, None,
            ),
            "UpdateProcThreadAttribute(HANDLE_LIST)",
        )  # fmt: skip
        si = _StartupInfoExW()
        si.StartupInfo.cb = ctypes.sizeof(si)
        si.StartupInfo.dwFlags = STARTF_USESTDHANDLES
        si.StartupInfo.hStdOutput = stdout_h
        si.StartupInfo.hStdError = stderr_h
        si.lpAttributeList = attr_list
        pi = _ProcessInformation()
        buf = ctypes.create_unicode_buffer(cmdline)
        flags = (
            CREATE_SUSPENDED | EXTENDED_STARTUPINFO_PRESENT
            | CREATE_NO_WINDOW | CREATE_UNICODE_ENVIRONMENT
        )  # fmt: skip
        ok = k32.CreateProcessW(
            None, buf, None, None, True, flags,
            _env_block(env), None, ctypes.byref(si), ctypes.byref(pi),
        )  # fmt: skip
        _check(ok, "CreateProcessW")
        return pi
    finally:
        k32.DeleteProcThreadAttributeList(attr_list)


def _set_job_limits(job: wt.HANDLE) -> None:
    k32 = _kernel32()
    status = _memory_status()
    cap = max(MEGABYTE, int(status.ullAvailPhys * MEMORY_SHARE))
    info = _JobObjectExtendedLimitInformation()
    info.BasicLimitInformation.LimitFlags = (
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        | JOB_OBJECT_LIMIT_ACTIVE_PROCESS
        | JOB_OBJECT_LIMIT_PROCESS_MEMORY
    )  # fmt: skip
    info.BasicLimitInformation.ActiveProcessLimit = ACTIVE_PROCESS_LIMIT
    info.ProcessMemoryLimit = cap
    _check(
        k32.SetInformationJobObject(
            job, JobObjectExtendedLimitInformation, ctypes.byref(info), ctypes.sizeof(info)
        ),
        "SetInformationJobObject(Extended)",
    )  # fmt: skip
    cpus = os.cpu_count() or 1
    reserved = max(1, cpus // CPU_RESERVE_SHARE)
    cpu = _JobObjectCpuRateControlInformation()
    cpu.ControlFlags = (
        JOB_OBJECT_CPU_RATE_CONTROL_ENABLE
        | JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP
    )
    cpu.u.CpuRate = max(1, int(10000 * (cpus - reserved) / cpus))
    _check(
        k32.SetInformationJobObject(
            job, JobObjectCpuRateControlInformation, ctypes.byref(cpu), ctypes.sizeof(cpu)
        ),
        "SetInformationJobObject(CpuRateControl)",
    )  # fmt: skip
    ui = _JobObjectBasicUiRestrictions(
        UIRestrictionsClass=JOB_OBJECT_UILIMIT_ALL
    )
    _check(
        k32.SetInformationJobObject(
            job, JobObjectBasicUIRestrictions, ctypes.byref(ui), ctypes.sizeof(ui)
        ),
        "SetInformationJobObject(BasicUIRestrictions)",
    )  # fmt: skip


async def _watch_scratch(
    scratch: Path,
    job: wt.HANDLE,
    stop: asyncio.Event,
    record: Callable[..., None],
) -> str:
    """Windows has no unprivileged hard cap on an ordinary folder's size, the
    way Linux's tmpfs `--size` gives sandbox.py for free; this polls instead,
    for the same budget (`TMP_BYTES`)."""
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), TMP_WATCH_S)
        except TimeoutError:
            pass
        size = await asyncio.get_running_loop().run_in_executor(
            None, _tree_size, scratch
        )
        if size > TMP_BYTES:
            reason = "its own temporary files grew past the limit"
            record("run.stopped", {"reason": reason})
            _kernel32().TerminateJobObject(job, 1)
            return reason
    return ""


def _tree_size(root: Path) -> int:
    total = 0
    for path in root.rglob("*"):
        with contextlib.suppress(OSError):
            if path.is_file():
                total += path.stat().st_size
    return total


def _build_env(
    policy: SandboxPolicy, scratch: Path, skill_dir: Path | None
) -> dict[str, str]:
    for each in policy.path_dirs:
        if not os.path.isabs(each) or ";" in each or "\n" in each:
            raise SandboxPolicyError(f"search folder {each!r} is refused")
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    path_dirs = [
        os.path.join(system_root, "System32"), system_root,
        *(str(p) for p in policy.tool_roots), *policy.path_dirs,
    ]  # fmt: skip
    env = {
        "PATH": ";".join(path_dirs),
        "SystemRoot": system_root,
        "windir": system_root,
        "ComSpec": os.path.join(system_root, "System32", "cmd.exe"),
        "TEMP": str(scratch),
        "TMP": str(scratch),
        "USERPROFILE": str(scratch),
        # CreateProcessW with a custom environment block fails outright with
        # ERROR_ENVVAR_NOT_FOUND (203) for an AppContainer-capable process
        # unless LOCALAPPDATA is present -- verified live, isolating exactly
        # this one variable among several candidates. Not documented; found
        # the hard way, not from any Microsoft reference.
        "LOCALAPPDATA": str(scratch),
        **policy.env,
    }
    if policy.scratch is not None:
        env["DESKMATE_TASK_SCRATCH"] = str(
            Path(policy.scratch).resolve(strict=True)
        )
    if policy.outputs is not None:
        env["DESKMATE_TASK_OUTPUTS"] = str(
            Path(policy.outputs).resolve(strict=True)
        )
    if policy.home is not None:
        env["DESKMATE_COMPANION_HOME"] = str(
            Path(policy.home).resolve(strict=True)
        )
    return env


def _shim_source(name: str) -> str:
    return (Path(__file__).resolve().parent / name).read_text(encoding="utf-8")


_NET_SHIM_SOURCE = _shim_source("net_shim_windows.py")
_FILES_SHIM_SOURCE = _shim_source("files_shim_windows.py")


def _write_sitecustomize(scratch: Path, *, with_net: bool) -> None:
    """Drops a `sitecustomize.py` into the run's own scratch directory (on
    `PYTHONPATH`, set by the caller) so that a sandboxed Python command gets
    `net_shim_windows.install()` and `files_shim_windows.install()` for free,
    before its own code runs -- Python's `site` module imports `sitecustomize`
    at interpreter start-up if one is found on the path, which happens before
    a script's own top-level code (docs/ADR_WINDOWS_PORT.md §2.5). A
    `-I`-launched interpreter ignores `PYTHONPATH` entirely (CPython's own
    isolated-mode semantics) and so never sees any of this either -- each
    shim's own already-documented scope limit, not a new gap.

    Each shim is written as its own *copy* of the module's source, under its
    own name, not pointing `PYTHONPATH` at brain/skills/ itself: that
    directory is part of the daemon's own code, inside `protected_paths()`,
    and a sandboxed run must never be able to read it -- this way the run
    gets only these files, fresh in its own already-granted, per-run scratch
    folder, never the package they came from. Kept as two separate modules,
    each imported by `sitecustomize.py` rather than concatenated into one:
    both shims happen to define same-named things (`install`, `BrokerError`,
    `_channel`, ...), which concatenating into a single module's namespace
    would make collide, silently losing one shim's own definitions to the
    other's."""
    (scratch / "_deskmate_files_shim.py").write_text(
        _FILES_SHIM_SOURCE, encoding="utf-8"
    )
    lines = ["import _deskmate_files_shim", "_deskmate_files_shim.install()"]
    if with_net:
        (scratch / "_deskmate_net_shim.py").write_text(
            _NET_SHIM_SOURCE, encoding="utf-8"
        )
        lines += ["import _deskmate_net_shim", "_deskmate_net_shim.install()"]
    (scratch / "sitecustomize.py").write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )
