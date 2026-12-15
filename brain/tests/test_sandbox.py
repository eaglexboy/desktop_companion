"""The skill sandbox (brain/skills/sandbox.py) and the process runner under it.

The escape tests run real `bwrap` and are skipped where it cannot start."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from brain.process import run_process
from brain.skills import sandbox
from brain.skills.audit import AuditLog
from brain.skills.sandbox import (
    SandboxPolicy,
    SandboxPolicyError,
    SandboxRunner,
    build_argv,
    check_grant,
)


def _bwrap_works() -> bool:
    if shutil.which("bwrap") is None:
        return False
    argv = build_argv(["/usr/bin/true"], SandboxPolicy(), bwrap="bwrap")
    return (
        subprocess.run(
            argv, capture_output=True, timeout=10, check=False
        ).returncode
        == 0
    )


needs_bwrap = pytest.mark.skipif(
    not _bwrap_works(), reason="bwrap cannot start here"
)

ENV = {"PATH": "/usr/bin:/bin"}


class NoLimits:
    """Stands in for the resource governor: these tests are about isolation
    (test_skill_limits.py covers the limits)."""

    @contextlib.asynccontextmanager
    async def job(self, label):
        job = SimpleNamespace(
            wrap=lambda: ([], {}), paused=lambda: False, stopped=""
        )
        job.stop = lambda reason: setattr(job, "stopped", reason)
        yield job


class MemoryAudit(AuditLog):
    """The audit log, kept in memory (its directory still holds the trace pipe)."""

    def __init__(self) -> None:
        self._temp = tempfile.TemporaryDirectory(prefix="deskmate-test-audit-")
        self.directory = Path(self._temp.name)
        self.records: list[dict] = []

    def write(self, event, run=None, /, **fields) -> None:
        self.records.append({**fields, "run": run, "event": event})


def make_runner(workers: int = 4, audit=None, **kw) -> SandboxRunner:
    return SandboxRunner(
        workers,
        governor=cast(Any, NoLimits()),
        audit=audit or MemoryAudit(),
        **kw,
    )


@pytest.fixture
def runner() -> SandboxRunner:
    return make_runner()


async def sh(
    runner: SandboxRunner,
    script: str,
    policy: SandboxPolicy | None = None,
    **kw,
):
    return await runner.run(["/bin/sh", "-c", script], policy, **kw)


# --- the process runner ---------------------------------------------------------

needs_posix_process_group = pytest.mark.skipif(
    os.name == "nt",
    reason=(
        "needs a POSIX shell and/or brain/process.py's process-group "
        "SIGKILL, which docs/ADR_WINDOWS_PORT.md 2.7 explicitly leaves "
        "unported for this release"
    ),
)


@needs_posix_process_group
async def test_run_process_reports_exit_status_and_both_streams():
    r = await run_process(
        ["/bin/sh", "-c", "echo out; echo err >&2; exit 3"],
        env=ENV,
        timeout_s=5,
    )
    assert (r.returncode, r.stdout, r.stderr, r.timed_out, r.ok) == (
        3,
        "out\n",
        "err\n",
        False,
        False,
    )


@needs_posix_process_group
async def test_run_process_caps_output_without_blocking_the_child():
    r = await run_process(
        [
            sys.executable,
            "-c",
            "print('x' * 5_000_000); print('done', file=__import__('sys').stderr)",
        ],
        env=ENV,
        timeout_s=10,
        max_output_bytes=1000,
    )
    assert r.ok and len(r.stdout) == 1000 and r.stdout_truncated
    assert r.stderr == "done\n" and not r.stderr_truncated


@needs_posix_process_group
async def test_run_process_timeout_kills_the_whole_process_group(tmp_path):
    marker = tmp_path / "survived"
    r = await run_process(
        ["/bin/sh", "-c", f"(sleep 1; touch {marker}) & sleep 30"],
        env=ENV,
        timeout_s=0.2,
    )
    assert r.timed_out and not r.ok
    await asyncio.sleep(1.3)
    assert not marker.exists()


@needs_posix_process_group
async def test_run_process_cancellation_kills_the_child(tmp_path):
    marker = tmp_path / "survived"
    task = asyncio.create_task(
        run_process(
            ["/bin/sh", "-c", f"sleep 1; touch {marker}"], env=ENV, timeout_s=30
        )
    )
    await asyncio.sleep(0.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(1.2)
    assert not marker.exists()


# --- grants ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/etc",
        "/etc/passwd",
        "/usr/bin",
        "/proc",
        "/run",
        "/var/run",
        "/boot",
        "/dev",
    ],
)
def test_system_locations_cannot_be_granted(path):
    with pytest.raises(SandboxPolicyError):
        check_grant(Path(path))


def test_the_home_directory_and_its_hidden_files_cannot_be_granted(tmp_path):
    home = tmp_path / "home" / "me"
    (home / ".ssh").mkdir(parents=True)
    (home / "projects").mkdir()
    for refused in (home, home.parent, home / ".ssh"):
        with pytest.raises(SandboxPolicyError):
            check_grant(refused, home=home)
    assert (
        check_grant(home / "projects", home=home)
        == (home / "projects").resolve()
    )


def test_grants_must_be_absolute_and_exist(tmp_path):
    for bad in (Path("relative"), tmp_path / "missing"):
        with pytest.raises(SandboxPolicyError):
            check_grant(bad)


def test_a_symlink_is_judged_by_where_it_leads(tmp_path):
    link = tmp_path / "innocent"
    try:
        link.symlink_to("/etc")
    except OSError as exc:
        pytest.skip(f"cannot create a symlink here without extra rights: {exc}")
    with pytest.raises(SandboxPolicyError):
        check_grant(link)


def test_protected_paths_cannot_be_granted_from_inside_or_outside(tmp_path):
    state = tmp_path / "deploy" / "data"
    state.mkdir(parents=True)
    for refused in (tmp_path, tmp_path / "deploy", state):
        with pytest.raises(SandboxPolicyError):
            check_grant(refused, protected=[tmp_path / "deploy"])


def test_a_skill_cannot_be_given_write_access_to_its_own_package(tmp_path):
    skill = tmp_path / "skills" / "demo"
    skill.mkdir(parents=True)
    for target in (skill, tmp_path / "skills"):
        with pytest.raises(SandboxPolicyError):
            build_argv(
                ["true"],
                SandboxPolicy(write_paths=(target,)),
                bwrap="bwrap",
                skill_dir=skill,
            )


def test_network_is_off_unless_granted_and_never_the_machines_own():
    off = build_argv(["true"], SandboxPolicy(), bwrap="bwrap")
    on = build_argv(
        ["true"],
        SandboxPolicy(allow_network=True),
        bwrap="bwrap",
        network_args=["--block-fd", "9"],
    )
    for argv in (off, on):
        assert "--unshare-all" in argv and "--share-net" not in argv
    assert "/etc/ssl/certs" not in off and "--block-fd" not in off
    assert "/etc/ssl/certs" in on and "--block-fd" in on


def test_a_network_grant_must_be_complete_and_consistent():
    for policy, args in (
        (SandboxPolicy(allow_network=True), []),
        (SandboxPolicy(), ["--block-fd", "9"]),
        (SandboxPolicy(allow_local_network=True), []),
    ):
        with pytest.raises(SandboxPolicyError):
            build_argv(["true"], policy, bwrap="bwrap", network_args=args)


async def test_without_bwrap_nothing_runs(monkeypatch, runner):
    monkeypatch.setattr(sandbox.shutil, "which", lambda _: None)
    with pytest.raises(
        RuntimeError, match="Bubblewrap \\('bwrap'\\) is required"
    ):
        await runner.run(["/usr/bin/true"])


def test_sandbox_available_follows_bwrap(monkeypatch):
    # Off Windows, where this is the only thing `sandbox_available` checks --
    # see the Windows case right below, which never looks at `bwrap` at all.
    monkeypatch.setattr(sandbox.sys, "platform", "linux")
    monkeypatch.setattr(sandbox.shutil, "which", lambda _: None)
    assert sandbox.sandbox_available() is False
    monkeypatch.setattr(sandbox.shutil, "which", lambda _: "/usr/bin/bwrap")
    assert sandbox.sandbox_available() is True


def test_sandbox_available_is_always_true_on_windows(monkeypatch):
    # AppContainer and Job Objects (sandbox_windows.py) are part of every real
    # Windows install, unlike `bwrap` -- docs/ADR_WINDOWS_PORT.md §2.5.
    monkeypatch.setattr(sandbox.sys, "platform", "win32")
    monkeypatch.setattr(sandbox.shutil, "which", lambda _: None)
    assert sandbox.sandbox_available() is True


# --- trying to get out ----------------------------------------------------------


@needs_bwrap
async def test_host_files_are_not_visible(runner, tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("s3cret")
    r = await sh(
        runner,
        f"cat {secret} /etc/passwd /etc/shadow; ls {Path.home()} /run /root /boot",
    )
    assert not r.ok and r.stdout == ""


@needs_bwrap
async def test_only_write_grants_are_writable(runner, tmp_path):
    ro, rw = tmp_path / "ro", tmp_path / "rw"
    ro.mkdir()
    rw.mkdir()
    (ro / "in").write_text("hello")
    r = await sh(
        runner,
        f"cat {ro}/in; echo made > {rw}/out; "
        f"for f in {ro}/x /x /usr/x /etc/x; do (echo > $f) 2>/dev/null && echo WROTE $f; done; "
        "echo ok > /tmp/scratch && cat /tmp/scratch",
        SandboxPolicy(read_paths=(ro,), write_paths=(rw,)),
    )
    assert r.stdout == "hellook\n", r.stderr
    assert (rw / "out").read_text(encoding="utf-8") == "made\n"
    assert not (ro / "x").exists()


@needs_bwrap
async def test_a_narrower_grant_applies_inside_a_wider_one(runner, tmp_path):
    inner = tmp_path / "inner"
    inner.mkdir()
    r = await sh(
        runner,
        f"echo a > {inner}/ok && (echo b > {tmp_path}/no) 2>/dev/null || echo refused",
        SandboxPolicy(read_paths=(tmp_path,), write_paths=(inner,)),
    )
    assert r.stdout == "refused\n", r.stderr
    assert (inner / "ok").exists() and not (tmp_path / "no").exists()


@needs_bwrap
async def test_a_symlink_made_inside_the_sandbox_reaches_nothing_new(
    runner, tmp_path
):
    rw = tmp_path / "rw"
    rw.mkdir()
    r = await sh(
        runner,
        f"ln -s /etc/passwd {rw}/p; cat {rw}/p",
        SandboxPolicy(write_paths=(rw,)),
    )
    assert not r.ok and r.stdout == ""


@needs_bwrap
async def test_the_skill_package_is_the_read_only_working_directory(tmp_path):
    skill = tmp_path / "deploy" / "skills" / "demo"
    (skill / "scripts").mkdir(parents=True)
    (skill / "scripts" / "run.py").write_text("import os; print(os.getcwd())")
    runner = make_runner(1, protected=[tmp_path / "deploy"])
    r = await runner.run(
        ["/usr/bin/python3", "scripts/run.py"], skill_dir=skill
    )
    assert r.stdout == f"{skill.resolve()}\n", r.stderr
    r = await sh(runner, "touch changed", skill_dir=skill)
    assert not r.ok and not (skill / "changed").exists()


@needs_bwrap
async def test_the_daemon_environment_does_not_leak_in(monkeypatch, runner):
    monkeypatch.setenv("DESKMATE_CLOUD_API_KEY", "s3cret")
    r = await sh(runner, "env", SandboxPolicy(env={"GRANTED": "yes"}))
    assert "s3cret" not in r.stdout and "GRANTED=yes" in r.stdout
    assert "HOME=/tmp/home" in r.stdout


@needs_bwrap
async def test_without_a_grant_there_is_no_network_at_all(runner):
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        r = await sh(
            runner,
            "cat /proc/net/route; /usr/bin/python3 -c "
            f"\"import socket; socket.create_connection(('127.0.0.1', {server.getsockname()[1]}), 2)\"",
        )
        assert not r.ok and "tap0" not in r.stdout


@needs_bwrap
async def test_other_processes_are_invisible(runner):
    r = await sh(
        runner,
        f"test -e /proc/{os.getpid()}/environ && echo SEEN; ls /proc | grep -c '^[0-9]'",
    )
    assert "SEEN" not in r.stdout
    assert int(r.stdout.strip()) < 10


@needs_bwrap
async def test_no_new_user_namespace_can_be_made_inside(runner):
    r = await sh(runner, "unshare --user /usr/bin/true && echo ESCAPED")
    assert "ESCAPED" not in r.stdout and not r.ok


@needs_bwrap
@pytest.mark.parametrize("ending", ["sleep 30", "true"])
async def test_nothing_outlives_the_command(runner, tmp_path, ending):
    """Even a process that made its own session, after a timeout or a normal exit."""
    marker = tmp_path / "survived"
    r = await sh(
        runner,
        f"setsid sh -c 'sleep 1; touch {marker}' >/dev/null 2>&1 & {ending}",
        SandboxPolicy(write_paths=(tmp_path,)),
        timeout_s=0.3,
    )
    assert r.timed_out == (ending != "true")
    await asyncio.sleep(1.3)
    assert not marker.exists()


@needs_bwrap
async def test_no_more_than_max_workers_run_at_once(tmp_path):
    runner = make_runner(2)
    script = f"mkdir {tmp_path}/$$-$N; ls {tmp_path} | wc -l; sleep 0.3; rmdir {tmp_path}/$$-$N"
    results = await asyncio.gather(
        *(
            sh(
                runner,
                script,
                SandboxPolicy(write_paths=(tmp_path,), env={"N": str(n)}),
            )
            for n in range(5)
        )
    )
    assert all(r.ok for r in results), [r.stderr for r in results]
    assert max(int(r.stdout) for r in results) <= 2
