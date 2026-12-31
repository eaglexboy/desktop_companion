"""Tests for brain/skills/sandbox_wsl2.py that do not need a real WSL2
install -- see that module's own docstring: nothing in this file proves a
WSL2 run actually works, only that the pure logic (status caching,
`/mnt` path conversion, grant validation, bwrap-argv construction) behaves
as designed."""

from __future__ import annotations

import pytest

from brain.skills.sandbox import SandboxPolicy, SandboxPolicyError
from brain.skills.sandbox_wsl2 import (
    WSL2Error,
    WSL2Status,
    _build_wsl_argv,
    _check_remote_grant,
    _decode_wsl_bytes,
    _windows_path_to_mnt,
    wsl2_status,
)


class _FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


def test_wsl2_status_is_cached_until_the_ttl_expires(monkeypatch):
    import brain.skills.sandbox_wsl2 as m

    monkeypatch.setattr(m, "_status_cache", {})
    calls = []

    async def fake_wsl_exec(*args, distribution="", timeout_s=20.0):
        calls.append(args)
        if args == ("true",):
            return 0, "", ""
        return 0, "/usr/bin/bwrap", ""

    monkeypatch.setattr(m, "_wsl_exec", fake_wsl_exec)
    clock = _FakeClock(start=1000.0)

    status1 = _run(wsl2_status(clock=clock))
    assert status1 == WSL2Status(True, True, "")
    assert len(calls) == 2

    clock.now += 10.0
    status2 = _run(wsl2_status(clock=clock))
    assert status2 == status1
    assert len(calls) == 2, "should have used the cache, not run wsl.exe again"

    clock.now += m.STATUS_TTL_S + 1.0
    _run(wsl2_status(clock=clock))
    assert len(calls) == 4, "the cache should have expired and been refreshed"


def test_wsl2_status_reports_not_installed_when_wsl_itself_fails(monkeypatch):
    import brain.skills.sandbox_wsl2 as m

    monkeypatch.setattr(m, "_status_cache", {})

    async def fake_wsl_exec(*args, distribution="", timeout_s=20.0):
        raise WSL2Error("wsl.exe could not be started")

    monkeypatch.setattr(m, "_wsl_exec", fake_wsl_exec)
    status = _run(wsl2_status(clock=_FakeClock()))
    assert status.installed is False
    assert status.bwrap is False
    assert status.ready is False


def test_wsl2_status_reports_installed_but_bwrap_missing(monkeypatch):
    import brain.skills.sandbox_wsl2 as m

    monkeypatch.setattr(m, "_status_cache", {})

    async def fake_wsl_exec(*args, distribution="", timeout_s=20.0):
        if args == ("true",):
            return 0, "", ""
        return 1, "", "bwrap: command not found"

    monkeypatch.setattr(m, "_wsl_exec", fake_wsl_exec)
    status = _run(wsl2_status(clock=_FakeClock()))
    assert status.installed is True
    assert status.bwrap is False
    assert status.ready is False
    assert "bwrap" in status.detail


def _run(coro):
    import asyncio

    return asyncio.run(coro)


@pytest.mark.parametrize(
    ("windows_path", "mnt_path"),
    [
        (r"C:\Users\x\y", "/mnt/c/Users/x/y"),
        (r"D:\skills\pack\run.py", "/mnt/d/skills/pack/run.py"),
    ],
)
def test_windows_path_to_mnt_follows_wsls_own_mount_convention(
    windows_path, mnt_path
):
    from pathlib import PureWindowsPath

    assert _windows_path_to_mnt(PureWindowsPath(windows_path)) == mnt_path


def test_windows_path_to_mnt_refuses_a_path_with_no_drive():
    from pathlib import PureWindowsPath

    with pytest.raises(SandboxPolicyError):
        _windows_path_to_mnt(PureWindowsPath("relative/path"))


@pytest.mark.parametrize(
    "bad",
    [
        r"C:\Users\x",
        "relative/path",
        "/home/../etc",
        "/mnt",
        "/mnt/c/Users/x",
        "/etc/passwd",
        "/usr/local/lib",
    ],
)
def test_check_remote_grant_refuses_windows_and_system_paths(bad):
    with pytest.raises(SandboxPolicyError):
        _check_remote_grant(bad, "grant")


@pytest.mark.parametrize("good", ["/home/user/data", "/opt/data", "/tmp/out"])
def test_check_remote_grant_accepts_a_plain_linux_path(good):
    assert _check_remote_grant(good, "grant") == good


def test_build_wsl_argv_shapes_a_bwrap_command_from_linux_grants():
    policy = SandboxPolicy(
        read_paths=("/home/user/data",),  # pyright: ignore[reportArgumentType] -- a Linux path as text: a Path would turn it into a Windows one there
        write_paths=("/tmp/out",),  # pyright: ignore[reportArgumentType] -- a Linux path as text: a Path would turn it into a Windows one there
        allow_network=True,
    )
    argv = _build_wsl_argv(
        ["echo", "hi"], policy, skill_dir="/tmp/deskmate-skill-abc"
    )

    assert argv[0] == "bwrap"
    assert "--share-net" in argv
    assert (
        "/etc/nsswitch.conf" in argv
    ), "network grant should pull in the network-only /etc files"
    assert argv[-5:] == [
        "--chdir",
        "/tmp/deskmate-skill-abc",
        "--",
        "echo",
        "hi",
    ]
    for linux_path in (
        "/home/user/data",
        "/tmp/out",
        "/tmp/deskmate-skill-abc",
    ):
        assert linux_path in argv


def test_build_wsl_argv_refuses_a_windows_shaped_grant():
    policy = SandboxPolicy(read_paths=(r"C:\Users\x",))  # pyright: ignore[reportArgumentType] -- a Linux path as text: a Path would turn it into a Windows one there
    with pytest.raises(SandboxPolicyError):
        _build_wsl_argv(["true"], policy, skill_dir=None)


def test_build_wsl_argv_without_network_omits_share_net_and_network_etc_files():
    policy = SandboxPolicy(allow_network=False)
    argv = _build_wsl_argv(["true"], policy, skill_dir=None)
    assert "--share-net" not in argv
    assert "/etc/nsswitch.conf" not in argv
    assert (
        "/etc/alternatives" in argv
    ), "the always-present /etc files should still be there"


def test_build_wsl_argv_clears_the_environment_before_setting_it_explicitly():
    """Caught live: with no --clearenv, a real run's plain `env` dump showed
    the Windows PATH, hostname and username -- all of it either `wsl.exe`'s
    own inherited environment or WSL's own interop feature, neither
    filtered by anything this module used to do."""
    argv = _build_wsl_argv(["true"], SandboxPolicy(), skill_dir=None)
    assert "--clearenv" in argv
    clearenv_index = argv.index("--clearenv")
    setenv_index = argv.index("--setenv")
    assert (
        clearenv_index < setenv_index
    ), "--clearenv must come before any --setenv"
    assert "PATH" in argv and argv[argv.index("PATH") - 1] == "--setenv"
    assert "HOME" in argv
    assert "/usr/bin" in argv[argv.index("PATH") + 1]


def test_build_wsl_argv_passes_through_policys_own_env_and_path_dirs():
    """policy.env and policy.path_dirs used to be silently dropped for a
    WSL2 run -- now they reach the sandboxed command the same way
    sandbox.py's own sandbox_env() already does for the native runners."""
    policy = SandboxPolicy(
        env={"MY_TOKEN": "secret-value"}, path_dirs=("/opt/tool/bin",)
    )
    argv = _build_wsl_argv(["true"], policy, skill_dir=None)
    assert "MY_TOKEN" in argv
    assert argv[argv.index("MY_TOKEN") + 1] == "secret-value"
    path_value = argv[argv.index("PATH") + 1]
    assert "/opt/tool/bin" in path_value


def test_build_wsl_argv_refuses_a_windows_shaped_path_dir():
    policy = SandboxPolicy(path_dirs=(r"C:\tools",))
    with pytest.raises(SandboxPolicyError):
        _build_wsl_argv(["true"], policy, skill_dir=None)


def test_decode_wsl_bytes_detects_real_utf16le_text():
    """Caught live: `wsl.exe`'s own error text for an unrecognized
    distribution came back UTF-16LE, decoded as if it were UTF-8 --
    `T\\x00h\\x00e...` instead of `The...`."""
    utf16_text = "There is no distribution with the supplied name.".encode(
        "utf-16-le"
    )
    assert (
        _decode_wsl_bytes(utf16_text)
        == "There is no distribution with the supplied name."
    )


def test_decode_wsl_bytes_leaves_plain_utf8_text_alone():
    utf8_text = b"bwrap is not installed in this WSL2 distribution"
    assert (
        _decode_wsl_bytes(utf8_text)
        == "bwrap is not installed in this WSL2 distribution"
    )


def test_decode_wsl_bytes_handles_empty_bytes():
    assert _decode_wsl_bytes(b"") == ""
