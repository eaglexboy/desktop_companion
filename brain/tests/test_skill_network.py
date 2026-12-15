"""The network of a sandboxed run (brain/skills/network.py): the internet, never this machine,
and the local network only when granted.

The real tests need `bwrap` and `slirp4netns` and are skipped without them. None
of them needs the internet."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket

import pytest

from brain.process import run_process
from brain.skills import network
from brain.skills.limits import ResourceGovernor, SystemdGroups
from brain.skills.network import (
    LOCAL_RANGES,
    NetworkError,
    blocked_destinations,
    host_networks,
)
from brain.skills.sandbox import SandboxPolicy, SandboxRunner
from brain.tests.test_sandbox import MemoryAudit, make_runner, needs_bwrap

needs_slirp = pytest.mark.skipif(
    shutil.which("slirp4netns") is None, reason="slirp4netns is not installed"
)

ONLINE = SandboxPolicy(allow_network=True)
LOCAL = SandboxPolicy(allow_network=True, allow_local_network=True)

# Runs inside the sandbox: tries each target, and reports the routes it was given.
PROBE = """
import json, socket, subprocess, sys
out = {}
for label, family, address in json.loads(sys.argv[1]):
    s = socket.socket(getattr(socket, family)); s.settimeout(2)
    try:
        s.connect(tuple(address) if isinstance(address, list) else address); out[label] = "reached"
    except OSError as e:
        out[label] = e.strerror or str(e)
    s.close()
ip = lambda *a: subprocess.run(["/usr/sbin/ip", *a], capture_output=True, text=True)
out["routes"] = ip("-4", "route", "show").stdout
out["changed routes"] = ip("route", "del", "default").returncode == 0
out["resolv"] = open("/etc/resolv.conf").read()
print(json.dumps(out))
"""


def test_this_machine_is_always_blocked_and_the_local_network_unless_granted():
    addresses, routes = (
        ["127.0.0.1", "192.168.0.5", "203.0.113.7"],
        [
            "default",
            "203.0.113.0/24",
            "192.168.0.0/24",
        ],
    )
    without = blocked_destinations(addresses, routes, allow_local=False)
    assert set(LOCAL_RANGES) <= set(without)
    # a local network on public addresses is still a local network
    assert {"203.0.113.0/24", "203.0.113.7/32", "192.168.0.5/32"} <= set(
        without
    )
    assert blocked_destinations(addresses, routes, allow_local=True) == [
        "192.168.0.5/32",
        "203.0.113.7/32",
    ]


async def _probe(policy: SandboxPolicy, targets: list, runner=None) -> dict:
    runner = runner or make_runner()
    r = await runner.run(
        ["/usr/bin/python3", "-I", "-c", PROBE, json.dumps(targets)], policy
    )
    assert r.ok, r.stderr
    return json.loads(r.stdout)


@pytest.fixture
async def services():
    """Listeners on this machine that a sandbox must never reach."""
    addresses, _ = await host_networks()
    external = [a for a in addresses if not a.startswith("127.")]
    abstract = f"deskmate-test-{os.getpid()}"
    with (
        socket.socket() as loopback,
        socket.socket() as everywhere,
        socket.socket(socket.AF_UNIX) as unix,
    ):
        loopback.bind(("127.0.0.1", 0))
        everywhere.bind(("0.0.0.0", 0))
        unix.bind("\0" + abstract)
        for s in (loopback, everywhere, unix):
            s.listen()
        lo, any_ = loopback.getsockname()[1], everywhere.getsockname()[1]
        gateway = network.NAMESERVER.rsplit(".", 1)[0] + ".2"
        targets = [
            ["localhost", "AF_INET", ["127.0.0.1", lo]],
            ["0.0.0.0", "AF_INET", ["0.0.0.0", lo]],
            ["helper gateway", "AF_INET", [gateway, lo]],
            ["helper gateway, open service", "AF_INET", [gateway, any_]],
            ["helper dns", "AF_INET", [network.NAMESERVER, lo]],
            ["abstract socket", "AF_UNIX", "\0" + abstract],
            *(
                [f"own address {a}", "AF_INET", [a, port]]
                for a in external
                for port in (lo, any_)
            ),
        ]
        yield targets


@needs_bwrap
@needs_slirp
@pytest.mark.parametrize(
    "policy", [ONLINE, LOCAL], ids=["internet", "local too"]
)
async def test_a_networked_run_cannot_reach_this_machine(services, policy):
    out = await _probe(policy, services)
    for label, _, _ in services:
        assert out[label] != "reached", label
    assert "tap0" in out["routes"] and "default via" in out["routes"]
    assert out["resolv"] == network.RESOLV_CONF
    assert out["changed routes"] is False


@needs_bwrap
@needs_slirp
async def test_the_local_network_is_blocked_unless_granted():
    without = (await _probe(ONLINE, []))["routes"]
    granted = (await _probe(LOCAL, []))["routes"]
    for destination in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"):
        assert f"{destination} dev blocked" in without
        assert f"{destination} dev blocked" not in granted


@needs_bwrap
@needs_slirp
@pytest.mark.parametrize("step", ["_block", "_connect"])
async def test_if_the_network_cannot_be_set_up_the_command_never_runs(
    monkeypatch, tmp_path, step
):
    async def fail(*_):
        raise NetworkError("no")

    monkeypatch.setattr(network.IsolatedNetwork, step, fail)
    policy = SandboxPolicy(allow_network=True, write_paths=(tmp_path,))
    with pytest.raises(NetworkError):
        await make_runner().run(
            ["/usr/bin/touch", str(tmp_path / "ran")], policy
        )
    await asyncio.sleep(0.5)
    assert not (tmp_path / "ran").exists()


@needs_bwrap
@needs_slirp
async def test_nothing_is_left_open_or_running_afterwards():
    before = len(os.listdir("/proc/self/fd"))
    for _ in range(3):
        await _probe(ONLINE, [])
    await asyncio.sleep(0.1)
    assert len(os.listdir("/proc/self/fd")) <= before
    r = await run_process(
        ["/usr/bin/pgrep", "-P", str(os.getpid()), "slirp4netns"],
        env={},
        timeout_s=5,
    )
    assert r.stdout == ""


@needs_bwrap
async def test_without_slirp4netns_a_networked_run_does_not_start(monkeypatch):
    which = shutil.which
    monkeypatch.setattr(
        network.shutil,
        "which",
        lambda name, **kw: None if name == "slirp4netns" else which(name, **kw),
    )
    with pytest.raises(RuntimeError, match="slirp4netns"):
        await make_runner().run(["/usr/bin/true"], ONLINE)


@needs_bwrap
@needs_slirp
async def test_a_networked_run_inside_the_real_resource_limits(services):
    if (
        await run_process(
            [
                "systemd-run",
                "--user",
                "--scope",
                "--quiet",
                "--collect",
                "/usr/bin/true",
            ],
            env=dict(os.environ),
            timeout_s=10,
        )
    ).returncode:
        pytest.skip("no systemd user manager")
    name = f"deskmate_nettest_{os.getpid()}.slice"
    groups = SystemdGroups(name)
    runner = SandboxRunner(
        1, governor=ResourceGovernor(groups=groups), audit=MemoryAudit()
    )
    try:
        out = await _probe(ONLINE, services, runner)
        assert "tap0" in out["routes"]
        assert not [t for t, _, _ in services if out[t] == "reached"]
    finally:
        await groups._systemctl("stop", name)
