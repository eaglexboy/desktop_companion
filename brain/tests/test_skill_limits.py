"""Resource limits for skill runs (brain/skills/limits.py).

The decisions are tested against a pretend machine; the last tests use the real
systemd user manager and are skipped where there is none."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess

import pytest

from brain.constants import GIGABYTE, MEGABYTE
from brain.skills import limits
from brain.skills.limits import ResourceGovernor, SystemdGroups
from brain.skills.sandbox import SandboxPolicy, SandboxRunner
from brain.tests.test_sandbox import MemoryAudit


class FakeHost:
    cpus = 16

    def __init__(self) -> None:
        self.total = 32 * GIGABYTE
        self.available = 16 * GIGABYTE
        self.busy = 0.0
        self.headroom: int | None = 10_000

    def memory(self):
        return self.total, self.available

    def busy_cpus(self):
        return self.busy

    def tasks_headroom(self):
        return self.headroom


class FakeGroups:
    def __init__(self) -> None:
        self.properties: dict[str, str] = {}
        self.usage: dict[str, int] = {}
        self.frozen: set[str] = set()
        self.killed: list[str] = []
        self.resets = 0

    async def configure(self, properties):
        self.properties.update(properties)

    async def reset(self):
        self.resets += 1

    def wrap(self, unit):
        return [], {}

    def memory(self, unit):
        return self.usage.get(unit, 0)

    def cpu_seconds(self):
        return 0.0

    def freeze(self, unit, frozen):
        (self.frozen.add if frozen else self.frozen.discard)(unit)

    def kill(self, unit):
        self.killed.append(unit)


class Rig:
    def __init__(self, answer: bool | None = None) -> None:
        self.host, self.groups = FakeHost(), FakeGroups()
        self.now = 0.0
        self.asked: list[limits.ExcessRequest] = []
        self.answer: asyncio.Future[bool] = (
            asyncio.get_running_loop().create_future()
        )
        if answer is not None:
            self.answer.set_result(answer)
        self.governor = ResourceGovernor(
            approve_excess=self._approve,
            host=self.host,
            groups=self.groups,
            clock=lambda: self.now,
            interval_s=3600,  # ticks are driven by hand
        )

    async def _approve(self, request):
        self.asked.append(request)
        return await asyncio.shield(self.answer)

    async def tick(self, after: float = limits.GRACE_S) -> None:
        self.now += after
        await self.governor.tick()
        await asyncio.sleep(0)  # let a question be asked or answered
        await asyncio.sleep(0)

    def use(self, job, bytes_: int) -> None:
        self.groups.usage[job.unit] = bytes_


async def test_the_limits_are_set_from_the_system_as_it_is_when_runs_start():
    rig = Rig()
    async with rig.governor.job("a"):
        assert rig.groups.properties == {
            "MemoryHigh": str(4 * GIGABYTE),  # 25% of the 16 GiB available
            "MemorySwapMax": "0",
            "CPUWeight": "20",
            "CPUQuota": "1400%",  # 16 cores, 2 held back
            "TasksMax": "2048",  # 128 per core, under a quarter of the headroom
        }
        rig.host.available = 8 * GIGABYTE
        async with rig.governor.job("b"):
            assert rig.governor.cap == 4 * GIGABYTE  # fixed while anything runs
    assert rig.groups.resets == 1
    async with rig.governor.job("c"):
        assert rig.governor.cap == 2 * GIGABYTE


async def test_the_process_limit_follows_what_the_session_has_left():
    rig = Rig()
    rig.host.headroom = 1000
    async with rig.governor.job("a"):
        assert rig.groups.properties["TasksMax"] == "250"


async def test_the_cpu_quota_shrinks_when_the_system_is_busy_and_recovers():
    rig = Rig()
    async with rig.governor.job("a"):
        rig.host.busy = 10.0
        await rig.tick()
        assert rig.groups.properties["CPUQuota"] == "400%"
        rig.host.busy = 16.0
        await rig.tick()
        assert (
            rig.groups.properties["CPUQuota"] == "100%"
        )  # never below one core
        rig.host.busy = 0.0
        await rig.tick()
        assert rig.groups.properties["CPUQuota"] == "1400%"


async def test_new_runs_wait_while_memory_is_nearly_used_up(monkeypatch):
    rig = Rig()
    rig.governor._interval = 0.01
    started = asyncio.Event()

    async def second():
        async with rig.governor.job("b"):
            started.set()

    async with rig.governor.job("a") as a:
        rig.use(a, int(3.5 * GIGABYTE))
        task = asyncio.create_task(second())
        await asyncio.sleep(0.05)
        assert not started.is_set()
        rig.use(a, GIGABYTE)
        await asyncio.wait_for(task, 1)


async def test_over_the_cap_the_others_are_paused_before_anyone_is_asked():
    rig = Rig()
    async with (
        rig.governor.job("small") as small,
        rig.governor.job("big") as big,
    ):
        rig.use(small, GIGABYTE)
        rig.use(big, 3 * GIGABYTE)
        await rig.tick(0)
        assert not rig.groups.frozen  # a short spike is left to the kernel
        await rig.tick()
        assert rig.groups.frozen == {small.unit} and not rig.asked
        rig.use(big, GIGABYTE)
        await rig.tick()
        assert not rig.groups.frozen and not rig.asked


async def test_still_over_the_cap_the_user_is_asked_and_a_yes_raises_it():
    rig = Rig()
    async with rig.governor.job("other") as other:
        async with rig.governor.job("big") as big:
            rig.use(big, 4 * GIGABYTE)
            for after in (0, limits.GRACE_S, limits.GRACE_S):
                await rig.tick(after)
            assert [r.label for r in rig.asked] == ["big"]
            assert rig.groups.frozen == {other.unit, big.unit}
            rig.answer.set_result(True)
            await asyncio.sleep(0.01)
            assert rig.governor.cap == 5 * GIGABYTE and not big.stopped
            await rig.tick()
            assert not rig.groups.frozen
        assert rig.governor.cap == 4 * GIGABYTE  # the raise ends with that run


async def test_a_no_stops_the_run():
    rig = Rig(False)
    async with rig.governor.job("big") as big:
        rig.use(big, 4 * GIGABYTE)
        await rig.tick(0)
        await rig.tick()
        await asyncio.sleep(0.05)
        assert len(rig.asked) == 1
        assert big.stopped and rig.groups.killed == [big.unit]


async def test_silence_keeps_the_run_paused_until_it_ends():
    rig = Rig(None)  # nobody answers
    async with rig.governor.job("big") as big:
        rig.use(big, 4 * GIGABYTE)
        await rig.tick(0)
        await rig.tick()
        for _ in range(3):
            await rig.tick(3600)
        assert len(rig.asked) == 1
        assert big.frozen and not big.stopped
        assert rig.governor._asking is not None
        _, asking = rig.governor._asking
    await asyncio.sleep(0)
    assert asking.cancelled() and rig.governor._asking is None


async def test_without_a_way_to_ask_the_answer_is_no():
    assert await limits.deny_excess(limits.ExcessRequest("x", 1, 1, 2)) is False


async def test_nobody_is_asked_when_there_is_no_memory_left_to_give():
    rig = Rig(True)
    async with rig.governor.job("big") as big:
        rig.use(big, 4 * GIGABYTE)
        rig.host.available = 2 * GIGABYTE  # above the 1.6 GiB floor, only just
        await rig.tick(0)
        await rig.tick()
        assert not rig.asked and big.stopped


async def test_a_system_short_of_memory_stops_the_largest_run_one_at_a_time():
    rig = Rig()
    async with (
        rig.governor.job("small") as small,
        rig.governor.job("big") as big,
    ):
        rig.use(small, MEGABYTE)
        rig.use(big, GIGABYTE)
        rig.host.available = GIGABYTE
        await rig.tick()
        await rig.tick()
        assert big.stopped and not small.stopped


async def test_nothing_starts_without_free_memory():
    rig = Rig()
    rig.host.available = GIGABYTE
    with pytest.raises(RuntimeError, match="free memory"):
        async with rig.governor.job("a"):
            pass


async def test_without_systemd_nothing_runs(monkeypatch):
    monkeypatch.setattr(limits.shutil, "which", lambda _: None)
    governor = ResourceGovernor(host=FakeHost(), groups=SystemdGroups())
    with pytest.raises(RuntimeError, match="need systemd"):
        async with governor.job("a"):
            pass


# --- the real thing -------------------------------------------------------------


def _can_run() -> bool:
    if not shutil.which("systemd-run") or not shutil.which("bwrap"):
        return False
    probe = [
        "systemd-run",
        "--user",
        "--scope",
        "--quiet",
        "--collect",
        "/usr/bin/true",
    ]
    return (
        subprocess.run(
            probe, capture_output=True, timeout=10, check=False
        ).returncode
        == 0
    )


needs_systemd = pytest.mark.skipif(
    not _can_run(), reason="no systemd user manager"
)


@pytest.fixture
def real():
    name = f"deskmate_test_{os.getpid()}.slice"
    groups = SystemdGroups(name)

    def make(**kw):
        return ResourceGovernor(groups=groups, **{"interval_s": 0.1, **kw})

    yield make, groups
    subprocess.run(
        ["systemctl", "--user", "stop", name],
        capture_output=True,
        timeout=10,
        check=False,
    )


@needs_systemd
async def test_a_real_run_is_inside_the_slice_with_its_limits(real):
    make, groups = real
    governor = make()
    runner = SandboxRunner(2, governor=governor, audit=MemoryAudit())
    async with governor.job(
        "holder"
    ):  # keeps the slice configured while we look
        r = await runner.run(["/bin/sh", "-c", "env; sleep 1"], timeout_s=10)
        assert r.ok, r.stderr
        assert "DBUS_SESSION_BUS_ADDRESS" not in r.stdout
        assert "XDG_RUNTIME_DIR" not in r.stdout
        task = asyncio.create_task(runner.run(["/bin/sleep", "1"]))
        await asyncio.sleep(0.5)
        slice_dir = groups._dir
        assert slice_dir is not None
        assert (slice_dir / "memory.high").read_text(
            encoding="utf-8"
        ).strip() != "max"
        assert (slice_dir / "memory.swap.max").read_text(
            encoding="utf-8"
        ).strip() == "0"
        assert (slice_dir / "cpu.weight").read_text(
            encoding="utf-8"
        ).strip() == "20"
        assert (slice_dir / "cpu.max").read_text(encoding="utf-8").split()[
            0
        ] != "max"
        assert (slice_dir / "pids.max").read_text(
            encoding="utf-8"
        ).strip() != "max"
        assert (await task).ok


@needs_systemd
async def test_a_dollar_sign_reaches_the_command_unchanged(real):
    make, _ = real
    r = await SandboxRunner(1, governor=make(), audit=MemoryAudit()).run(
        ["/bin/sh", "-c", "X=1; echo $X ${HOME}"]
    )
    assert r.stdout == "1 /tmp/home\n", r.stderr


@needs_systemd
async def test_a_paused_run_makes_no_progress_and_its_time_limit_waits(
    real, tmp_path
):
    make, _ = real
    governor = make(interval_s=3600)  # or the monitor, rightly, resumes it
    runner = SandboxRunner(1, governor=governor, audit=MemoryAudit())
    task = asyncio.create_task(
        runner.run(
            ["/bin/sh", "-c", f"sleep 0.5; touch {tmp_path}/done"],
            SandboxPolicy(write_paths=(tmp_path,)),
            timeout_s=2,
        )
    )
    await asyncio.sleep(0.2)
    [job] = governor._jobs
    job.freeze(True)
    await asyncio.sleep(3)
    assert not task.done() and not (tmp_path / "done").exists()
    job.freeze(False)
    r = await task
    assert r.ok, (r.stderr, r.timed_out)
    assert (tmp_path / "done").exists()


@needs_systemd
async def test_a_real_run_that_outgrows_the_cap_is_asked_about_then_stopped(
    real, monkeypatch
):
    monkeypatch.setattr(limits, "GRACE_S", 0.5)
    make, _ = real
    # A small cap, whatever this machine has: 128 MiB.
    host = limits.LinuxHost()
    _, available = host.memory()
    monkeypatch.setattr(limits, "MEMORY_SHARE", 128 * MEGABYTE / available)
    asked = []

    async def refuse(request):
        asked.append(request)
        return False

    runner = SandboxRunner(
        1, governor=make(approve_excess=refuse, host=host), audit=MemoryAudit()
    )
    hog = "x = []\nwhile len(x) < 400: x.append(bytearray(b'x') * (1 << 20))\nimport time; time.sleep(60)"
    r = await asyncio.wait_for(
        runner.run(["/usr/bin/python3", "-c", hog], timeout_s=60), 40
    )
    assert asked and "memory" in r.stopped and not r.ok
