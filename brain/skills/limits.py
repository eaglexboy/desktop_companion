"""Keeping skill runs from freezing the machine (docs/ADR_SKILLS_AND_AGENT_ORCHESTRATION.md,
"Resource limits").

Every run gets its own systemd scope inside one slice, so the limits cover all
concurrent runs together and need no privileges:

  * Memory: a soft cap, `MEMORY_SHARE` of the memory available when the first
    run starts. The kernel throttles the slice above it (`MemoryHigh`). If it
    stays at the cap, new runs wait and all but the largest are paused; if that
    is not enough, the largest is paused and the user is asked whether it may use
    more. It stays paused until they answer; a no stops it.
  * CPU: a low weight, so skills yield whenever anything else wants the CPU, and
    a quota recomputed as the rest of the system gets busier or quieter.
  * Processes: a ceiling taken from what the user's session has left.
  * Backstop: if the whole system runs short of memory, the largest run is
    stopped, whether or not it was allowed more.

Without a systemd user manager nothing runs: there is no unlimited fallback.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import os
import shutil
import sys
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from brain.constants import GIGABYTE, KILOBYTE, MEGABYTE
from brain.events import emit
from brain.process import run_process

logger = logging.getLogger("deskmate.skills")

SLICE = "deskmate_skills.slice"  # no hyphen: a sibling of app.slice, not nested

MEMORY_SHARE = 0.25  # of the memory available when the first run starts
OVER_AT = 0.9  # unreclaimable use at this share of the cap counts as over it
ADMIT_BELOW = 0.8  # new runs wait above this share
EXCESS_HEADROOM = (
    1.25  # an approved excess raises the cap to current use times this
)
GRACE_S = 5.0  # how long over the cap before each step is taken
FLOOR_SHARE = 0.05  # of total memory the system must keep available...
FLOOR_MIN = GIGABYTE  # ...and never less than this

CPU_WEIGHT = 20  # the default for everything else is 100
CPU_RESERVE_SHARE = 8  # one core in this many is never given to skills
CPU_STEP = 50  # percent of one core; smaller changes are not applied

TASKS_SHARE = 0.25  # of the session's unused process/thread allowance
TASKS_MIN = 64
TASKS_PER_CPU = 128

INTERVAL_S = 0.5


@dataclass(frozen=True)
class ExcessRequest:
    """A run is paused at the memory cap and wants more."""

    label: str
    used_bytes: int  # this run
    cap_bytes: int  # all runs together, now
    new_cap_bytes: int  # what a yes would raise it to


Approver = Callable[[ExcessRequest], Awaitable[bool]]


async def deny_excess(request: ExcessRequest) -> bool:
    """The answer while there is no way to ask the user."""
    return False


class Host(Protocol):
    cpus: int

    def memory(self) -> tuple[int, int]: ...  # total, available (bytes)
    def busy_cpus(self) -> float: ...  # cores in use since the last call
    def tasks_headroom(self) -> int | None: ...  # None = no limit found


class Groups(Protocol):
    async def configure(self, properties: Mapping[str, str]) -> None: ...
    async def reset(self) -> None: ...
    def wrap(self, unit: str) -> tuple[list[str], dict[str, str]]: ...
    def memory(self, unit: str) -> int: ...  # unreclaimable bytes
    def cpu_seconds(self) -> float: ...  # used by the whole slice
    def freeze(self, unit: str, frozen: bool) -> None: ...
    def kill(self, unit: str) -> None: ...


class LinuxHost:
    def __init__(self) -> None:
        self.cpus = os.cpu_count() or 1
        self._last = self._ticks()

    def memory(self) -> tuple[int, int]:
        info = {}
        for line in (
            Path("/proc/meminfo").read_text(encoding="utf-8").splitlines()
        ):
            key, _, rest = line.partition(":")
            info[key] = int(rest.split()[0]) * KILOBYTE
        return info["MemTotal"], info["MemAvailable"]

    @staticmethod
    def _ticks() -> tuple[int, int]:
        fields = [
            int(x)
            for x in Path("/proc/stat")
            .read_text(encoding="utf-8")
            .split("\n", 1)[0]
            .split()[1:9]
        ]
        idle = fields[3] + fields[4]  # idle + iowait
        return sum(fields) - idle, sum(fields)

    def busy_cpus(self) -> float:
        busy, total = self._ticks()
        last_busy, last_total = self._last
        self._last = busy, total
        if total <= last_total:
            return 0.0
        return self.cpus * (busy - last_busy) / (total - last_total)

    def tasks_headroom(self) -> int | None:
        root = Path(f"/sys/fs/cgroup/user.slice/user-{os.getuid()}.slice")
        try:
            limit = (root / "pids.max").read_text(encoding="utf-8").strip()
            used = int((root / "pids.current").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return None if limit == "max" else max(0, int(limit) - used)


class NullHost:
    """Where there is no live resource accounting yet (docs/ADR_WINDOWS_PORT.md
    §2.5: skills, and so this governor, do not run before phase 8 there), so
    nothing here needs to be accurate."""

    def __init__(self) -> None:
        self.cpus = os.cpu_count() or 1

    def memory(self) -> tuple[int, int]:
        return 0, 0

    def busy_cpus(self) -> float:
        return 0.0

    def tasks_headroom(self) -> int | None:
        return None


def default_host() -> Host:
    return LinuxHost() if sys.platform.startswith("linux") else NullHost()


class SystemdGroups:
    """The slice and its scopes, through the systemd user manager."""

    _MANAGER_ENV = ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")

    def __init__(self, slice_name: str = SLICE) -> None:
        self.slice = slice_name
        self._dir: Path | None = None

    def _env(self) -> dict[str, str]:
        env = {k: os.environ[k] for k in self._MANAGER_ENV if k in os.environ}
        return {"PATH": "/usr/bin:/bin", **env}

    async def _systemctl(self, *args: str) -> str:
        tool = shutil.which("systemctl")
        if tool is None or shutil.which("systemd-run") is None:
            raise RuntimeError(
                "Skill resource limits need systemd (systemctl, systemd-run)."
            )
        r = await run_process(
            [tool, "--user", *args], env=self._env(), timeout_s=10
        )
        if not r.ok:
            raise RuntimeError(
                f"Cannot set skill resource limits: {r.stderr.strip() or 'systemctl failed'}"
            )
        return r.stdout.strip()

    async def configure(self, properties: Mapping[str, str]) -> None:
        if self._dir is None:
            root = await self._systemctl(
                "show", "--property=ControlGroup", "--value", "--", "-.slice"
            )
            self._dir = Path("/sys/fs/cgroup") / root.lstrip("/") / self.slice
        await self._systemctl(
            "set-property",
            "--runtime",
            self.slice,
            *(f"{k}={v}" for k, v in properties.items()),
        )

    async def reset(self) -> None:
        with contextlib.suppress(RuntimeError):
            await self._systemctl("revert", self.slice)

    def wrap(self, unit: str) -> tuple[list[str], dict[str, str]]:
        prefix = [
            "systemd-run", "--user", "--scope", "--quiet", "--collect",
            "--expand-environment=no",  # a `$` in a command is the command's own
            f"--slice={self.slice}", f"--unit={unit}", "--",
        ]  # fmt: skip
        return prefix, self._env()

    def _file(self, unit: str, name: str) -> Path | None:
        return None if self._dir is None else self._dir / unit / name

    def memory(self, unit: str) -> int:
        """Anonymous and shared memory (the sandbox's /tmp included). File cache
        is left out: the kernel takes it back by itself at the cap."""
        path = self._file(unit, "memory.stat")
        try:
            stat = (
                dict(
                    line.split()
                    for line in path.read_text(encoding="utf-8").splitlines()
                )
                if path
                else {}
            )
        except OSError:
            return 0  # not started yet, or gone
        return int(stat.get("anon", 0)) + int(stat.get("shmem", 0))

    def cpu_seconds(self) -> float:
        try:
            assert self._dir is not None
            first = (
                (self._dir / "cpu.stat")
                .read_text(encoding="utf-8")
                .split("\n", 1)[0]
            )
            return int(first.split()[1]) / 1e6
        except (AssertionError, OSError, ValueError, IndexError):
            return 0.0

    def _write(self, unit: str, name: str, value: str) -> None:
        path = self._file(unit, name)
        if path is not None:
            with contextlib.suppress(OSError):  # the scope has already gone
                path.write_text(value)

    def freeze(self, unit: str, frozen: bool) -> None:
        self._write(unit, "cgroup.freeze", "1" if frozen else "0")

    def kill(self, unit: str) -> None:
        self._write(unit, "cgroup.kill", "1")


class Job:
    """One run under the governor."""

    def __init__(self, label: str, unit: str, groups: Groups) -> None:
        self.label = label
        self.unit = unit
        self._groups = groups
        self.frozen = False
        self.stopped = ""
        # the run's, so that asking about it stops its task's clock and no other
        self.context = contextvars.copy_context()
        # Set by the runner: what the audit log should keep about this run.
        self.record: Callable[[str, dict[str, object]], None] = lambda *_: None

    def note(self, event: str, **fields: object) -> None:
        try:
            self.record(event, fields)
        except Exception:
            logger.exception(
                "could not record %s for skill run %s", event, self.label
            )

    def wrap(self) -> tuple[list[str], dict[str, str]]:
        """The command prefix that starts a process inside this run's limits, and
        the environment that prefix needs."""
        return self._groups.wrap(self.unit)

    def paused(self) -> bool:
        # A freeze or stop asked for before the scope existed is applied once it does.
        if self.stopped:
            self._groups.kill(self.unit)
        if self.frozen:
            self._groups.freeze(self.unit, True)
        return self.frozen

    def freeze(self, frozen: bool) -> None:
        if frozen != self.frozen:
            self.frozen = frozen
            self._groups.freeze(self.unit, frozen)
            self.note("run.paused" if frozen else "run.resumed")
            emit(
                "skill.paused" if frozen else "skill.resumed",
                {"run": self.label},
            )

    def stop(self, reason: str) -> None:
        self.stopped = reason
        self.note("run.stopped", reason=reason)
        self._groups.kill(self.unit)
        logger.warning("stopped skill run %s: %s", self.label, reason)
        emit("skill.stopped", {"run": self.label, "reason": reason})


class ResourceGovernor:
    """Shares one set of limits between all running skills and watches them."""

    def __init__(
        self,
        *,
        approve_excess: Approver = deny_excess,
        host: Host | None = None,
        groups: Groups | None = None,
        clock: Callable[[], float] = time.monotonic,
        interval_s: float = INTERVAL_S,
    ) -> None:
        self._approve = approve_excess
        self._host = host or default_host()
        self._groups = groups or SystemdGroups()
        self._clock = clock
        self._interval = interval_s
        self._jobs: list[Job] = []  # oldest first
        self._lock = asyncio.Lock()  # admission and release
        self._monitor: asyncio.Task[None] | None = None
        self._asking: tuple[Job, asyncio.Task[None]] | None = None
        self._approved: dict[Job, int] = {}  # job -> the cap it was allowed
        self._over_since: float | None = None
        self.base_cap = 0
        self.cap = 0
        self.cpu_quota = 0  # percent of one core
        self._cpu_seen = (0.0, 0.0)  # clock, slice cpu seconds

    # --- limits -------------------------------------------------------------------

    def _floor(self) -> int:
        total, _ = self._host.memory()
        return max(FLOOR_MIN, int(total * FLOOR_SHARE))

    def _max_quota(self) -> int:
        reserve = max(1, self._host.cpus // CPU_RESERVE_SHARE)
        return 100 * max(1, self._host.cpus - reserve)

    def _tasks_limit(self) -> int:
        ceiling = TASKS_PER_CPU * self._host.cpus
        headroom = self._host.tasks_headroom()
        if headroom is None:
            return ceiling
        return max(TASKS_MIN, min(ceiling, int(headroom * TASKS_SHARE)))

    async def _start(self) -> None:
        """Fixes the limits for this busy period, from the system as it is now."""
        _, available = self._host.memory()
        self.base_cap = self.cap = max(MEGABYTE, int(available * MEMORY_SHARE))
        self.cpu_quota = self._max_quota()
        await self._groups.configure(
            {
                "MemoryHigh": str(self.cap),
                "MemorySwapMax": "0",  # swapping is what stalls a desktop
                "CPUWeight": str(CPU_WEIGHT),
                "CPUQuota": f"{self.cpu_quota}%",
                "TasksMax": str(self._tasks_limit()),
            }
        )
        self._host.busy_cpus()  # start a fresh measuring interval
        self._cpu_seen = (self._clock(), self._groups.cpu_seconds())
        self._over_since = None

    def _used(self) -> int:
        return sum(self._groups.memory(j.unit) for j in self._jobs)

    def _may_admit(self) -> bool:
        if not self._jobs:
            return True
        _, available = self._host.memory()
        return (
            self._asking is None
            and not any(j.frozen for j in self._jobs)
            and self._used() < self.cap * ADMIT_BELOW
            and available > 2 * self._floor()
        )

    @contextlib.asynccontextmanager
    async def job(self, label: str) -> AsyncIterator[Job]:
        """Waits for room, then yields a run's limits. Raises RuntimeError if
        limits cannot be applied."""
        job = Job(
            label, f"deskmate-skill-{uuid.uuid4().hex}.scope", self._groups
        )
        while True:
            async with self._lock:
                if self._may_admit():
                    if not self._jobs:
                        _, available = self._host.memory()
                        if available <= self._floor():
                            raise RuntimeError(
                                "Not enough free memory to run a skill."
                            )
                        await self._start()
                    self._jobs.append(job)
                    if self._monitor is None:
                        self._monitor = asyncio.create_task(self._watch())
                    break
            await asyncio.sleep(self._interval)
        try:
            yield job
        finally:
            await asyncio.shield(self._release(job))

    async def _release(self, job: Job) -> None:
        async with self._lock:
            self._jobs.remove(job)
            if self._asking and self._asking[0] is job:
                self._asking[1].cancel()
                self._asking = None
            if self._approved.pop(job, None) is not None:
                await self._set_cap(
                    max(self._approved.values(), default=self.base_cap)
                )
            if not self._jobs:
                if self._monitor:
                    self._monitor.cancel()
                    self._monitor = None
                await self._groups.reset()

    async def _set_cap(self, cap: int) -> None:
        if cap != self.cap:
            self.cap = cap
            await self._groups.configure({"MemoryHigh": str(cap)})

    # --- monitoring ---------------------------------------------------------------

    async def _watch(self) -> None:
        while True:
            await asyncio.sleep(self._interval)
            try:
                await self.tick()
            except Exception:
                logger.exception("skill resource monitor failed")

    async def tick(self) -> None:
        """One look at the system, and whatever it calls for."""
        if not self._jobs:
            return
        self._check_floor()
        await self._adjust_cpu()
        self._check_memory()

    def _largest(self, jobs: list[Job]) -> Job:
        return max(jobs, key=lambda j: self._groups.memory(j.unit))

    def _check_floor(self) -> None:
        if any(j.stopped for j in self._jobs):
            return  # give the last one stopped the time to release its memory
        _, available = self._host.memory()
        if self._jobs and available < self._floor():
            self._largest(self._jobs).stop(
                "the system was running out of memory"
            )

    async def _adjust_cpu(self) -> None:
        now, used = self._clock(), self._groups.cpu_seconds()
        then, used_then = self._cpu_seen
        if now <= then:
            return
        self._cpu_seen = (now, used)
        ours = max(0.0, used - used_then) / (now - then)
        others = max(0.0, self._host.busy_cpus() - ours)
        wanted = int(self._max_quota() - 100 * others)
        wanted = max(
            100, min(self._max_quota(), wanted)
        )  # always at least one core
        if abs(wanted - self.cpu_quota) >= CPU_STEP:
            self.cpu_quota = wanted
            await self._groups.configure({"CPUQuota": f"{wanted}%"})

    def _check_memory(self) -> None:
        if self._asking is not None:
            return
        live = [j for j in self._jobs if not j.stopped]
        if not live or self._used() < self.cap * OVER_AT:
            self._over_since = None
            for job in live:
                job.freeze(False)
            return
        now = self._clock()
        if self._over_since is None:
            self._over_since = now
        if now - self._over_since < GRACE_S:
            return
        running = [j for j in live if not j.frozen]
        if len(running) > 1:
            # Throttle: only the largest carries on, and gets another grace period.
            keep = self._largest(running)
            for job in running:
                if job is not keep:
                    job.freeze(True)
            self._over_since = now
            return
        culprit = self._largest(live)
        culprit.freeze(True)
        self._asking = (
            culprit,
            asyncio.create_task(self._ask(culprit), context=culprit.context),
        )

    async def _ask(self, job: Job) -> None:
        used, total_used = self._groups.memory(job.unit), self._used()
        _, available = self._host.memory()
        new_cap = min(
            int(total_used * EXCESS_HEADROOM),
            total_used + max(0, available - self._floor()),
        )
        request = ExcessRequest(
            job.label, used, self.cap, max(new_cap, self.cap)
        )
        allowed = False
        job.note(
            "memory.excess_requested",
            used_bytes=used,
            cap_bytes=request.cap_bytes,
            new_cap_bytes=request.new_cap_bytes,
        )
        # A raise that leaves the runs still over the cap is nothing worth asking for.
        if request.new_cap_bytes * OVER_AT > total_used:
            # Waits for the user for as long as it takes, with the run paused.
            # Releasing the job (it was stopped, or cancelled) ends the wait.
            try:
                allowed = await self._approve(request)
            except Exception:
                logger.exception(
                    "could not ask about extra memory for %s", job.label
                )
        job.note("memory.excess_answered", allowed=allowed)
        if allowed:
            self._approved[job] = request.new_cap_bytes
            await self._set_cap(request.new_cap_bytes)
            job.freeze(False)
        else:
            job.stop("it needed more memory than allowed")
        self._over_since = None
        self._asking = None
