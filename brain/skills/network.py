"""The network of a sandboxed run that was granted one (docs/ADR_SKILLS_AND_AGENT_ORCHESTRATION.md,
§4.2 "Sandboxing").

The run never shares the machine's network. It keeps its own, empty one, and
`slirp4netns` connects that to the outside as an ordinary user. So it cannot
reach `localhost`, or the machine's abstract-namespace sockets. This machine's
own addresses and, unless the local network was granted too, every local and
private network are routed to a dead-end interface: traffic there is dropped,
but can still be seen. brain/skills/netwatch.py watches everything the run sends
for the audit log.

Order matters: the dead-end routes go in first, while there is no way out at
all, then the watcher starts, and only then is the connection made. The command
starts after all three. If any step fails the run is stopped without having had
a network, and a run whose watcher stops, or whose log cannot be written, is
stopped too.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, Self

from brain.process import run_process
from brain.skills.netwatch import BLOCKED_LINK

SLIRP_MISSING = (
    "'slirp4netns' is required for skills with network access. "
    "Install 'slirp4netns' via your system package manager."
)
# The sandbox's own little network, from a range set aside for testing so that it
# is unlikely to be anyone's real one. The helper answers name lookups on .3.
SUBNET = "198.19.77.0/24"
NAMESERVER = "198.19.77.3"
RESOLV_CONF = f"nameserver {NAMESERVER}\n"
HOSTS = "127.0.0.1 localhost\n::1 localhost ip6-localhost\n"
# Everything that is not the public internet (IPv4; the sandbox is given no IPv6).
LOCAL_RANGES = (
    "0.0.0.0/8",
    "10.0.0.0/8",
    "100.64.0.0/10",
    "169.254.0.0/16",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "198.18.0.0/15",
    "224.0.0.0/4",
    "240.0.0.0/4",
)
SETUP_TIMEOUT_S = 10.0
_WATCHER = Path(__file__).with_name("netwatch.py")
_BLOCKED_ADDRESS = "198.19.78.1/32"  # the dead-end interface's own
_DRAIN_S = 5.0
_NS_GET_USERNS = 0xB701  # ioctl: the user namespace that owns a namespace
_ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"}


class NetworkError(RuntimeError):
    """The sandbox's network could not be set up as required."""


def blocked_destinations(
    addresses: Iterable[str], routes: Iterable[str], *, allow_local: bool
) -> list[str]:
    """What a run may not reach. `addresses` are this machine's own, always
    blocked. Without the local network, so are the private ranges and every
    network this machine has a route to besides the default one."""
    wanted = {f"{a}/32" for a in addresses}
    if not allow_local:
        wanted.update(LOCAL_RANGES)
        wanted.update(
            str(ipaddress.ip_network(r, strict=False))
            for r in routes
            if r != "default"
        )
    nets = (ipaddress.ip_network(w) for w in wanted)
    # loopback is the sandbox's own inside its namespace, never the machine's
    return sorted(str(n) for n in nets if not n.is_loopback)


async def _ip_json(*args: str) -> list[dict[str, Any]]:
    r = await run_process(
        [_tool("ip"), "-j", "-4", *args], env=_ENV, timeout_s=SETUP_TIMEOUT_S
    )
    if not r.ok or r.stdout_truncated:
        raise NetworkError(
            f"cannot list this machine's networks: {r.stderr.strip()}"
        )
    return json.loads(r.stdout or "[]")


async def host_networks() -> tuple[list[str], list[str]]:
    """This machine's IPv4 addresses and route destinations."""
    addresses = [
        info["local"]
        for link in await _ip_json("addr", "show")
        for info in link.get("addr_info", [])
        if "local" in info
    ]
    routes = [
        r["dst"] for r in await _ip_json("route", "show", "table", "main")
    ]
    return addresses, routes


def _tool(name: str) -> str:
    found = shutil.which(name, path=_ENV["PATH"])
    if found is None:
        raise NetworkError(
            f"'{name}' is required for skills with network access."
        )
    return found


def find_slirp() -> str:
    found = shutil.which("slirp4netns")
    if found is None:
        raise RuntimeError(SLIRP_MISSING)
    return found


def _data_fd(text: str) -> int:
    read, write = os.pipe()
    os.write(write, text.encode())  # a few lines: far below the pipe's buffer
    os.close(write)
    return read


async def _readable(fd: int) -> bytes:
    loop = asyncio.get_running_loop()
    ready: asyncio.Future[None] = loop.create_future()

    def wake() -> None:
        if not ready.done():
            ready.set_result(None)

    loop.add_reader(fd, wake)
    try:
        await ready
    finally:
        loop.remove_reader(fd)
    return os.read(fd, 4096)


class IsolatedNetwork:
    """One run's network. Give `bwrap_args` to bwrap and `pass_fds` to the
    process that starts it, then `await attach()` once it has started. Use as a
    context manager: leaving it ends the connection.

    `record(event, fields)` receives what the audit log should keep; `failed(why)`
    is called if the run can no longer be watched or recorded, and must stop it.
    """

    def __init__(
        self,
        *,
        allow_local: bool = False,
        record: Callable[[str, dict[str, Any]], None],
        failed: Callable[[str], None],
    ) -> None:
        self._allow_local = allow_local
        self._record = record
        self._failed = failed
        self._watcher: asyncio.subprocess.Process | None = None
        self._watching: asyncio.Task[None] | None = None
        self._closing = False
        self._slirp_path = find_slirp()
        self._fds: set[int] = set()
        self._helper: asyncio.subprocess.Process | None = None
        info_read, info_write = self._pipe()
        block_read, block_write = self._pipe()
        resolv, hosts = (
            self._own(_data_fd(RESOLV_CONF)),
            self._own(_data_fd(HOSTS)),
        )
        self._info, self._release = info_read, block_write
        self.pass_fds = (info_write, block_read, resolv, hosts)
        self.bwrap_args = [
            "--info-fd", str(info_write),
            "--block-fd", str(block_read),  # the command waits for attach()
            "--ro-bind-data", str(resolv), "/etc/resolv.conf",
            "--ro-bind-data", str(hosts), "/etc/hosts",
        ]  # fmt: skip

    def _own(self, fd: int) -> int:
        self._fds.add(fd)
        return fd

    def _pipe(self) -> tuple[int, int]:
        read, write = os.pipe()
        return self._own(read), self._own(write)

    def _close(self, *fds: int) -> None:
        for fd in fds:
            if fd in self._fds:
                self._fds.remove(fd)
                os.close(fd)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        # Only reached once the sandbox has ended: closing `_release` earlier would
        # let a still-waiting command start. Closing the exit pipe stops the helper.
        await (
            self._finish_watching()
        )  # reads what is queued, while the namespace is there
        self._close(*tuple(self._fds))
        if self._helper is not None:
            try:
                await asyncio.wait_for(self._helper.wait(), 2.0)
            except TimeoutError:
                self._helper.kill()
                await self._helper.wait()

    async def attach(self) -> None:
        """Blocks what must be blocked, connects, and lets the command start."""
        self._close(*self.pass_fds)  # the child has its own copies now
        try:
            await asyncio.wait_for(self._attach(), SETUP_TIMEOUT_S)
        except TimeoutError:
            raise NetworkError(
                "setting up the sandbox's network took too long"
            ) from None
        except OSError as exc:
            raise NetworkError(
                f"cannot set up the sandbox's network: {exc}"
            ) from exc

    async def _attach(self) -> None:
        import fcntl  # Linux-only sandbox network; not imported at module level (Windows)

        info = b""
        while not info.rstrip().endswith(b"}"):
            chunk = await _readable(self._info)
            if not chunk:
                return  # bwrap ended before it got this far; its own error says why
            info += chunk
        pid = json.loads(info)["child-pid"]
        # bwrap names the child before it has finished setting up its user
        # namespace; entered too early, we would have no rights in it.
        uid_map = Path(f"/proc/{pid}/uid_map")
        while not uid_map.read_text(encoding="utf-8").strip():
            await asyncio.sleep(0.005)
        net = self._own(os.open(f"/proc/{pid}/ns/net", os.O_RDONLY))
        user = self._own(fcntl.ioctl(net, _NS_GET_USERNS))
        await self._block(user, net)
        await self._watch(user, net)
        await self._connect(user, net)
        os.write(self._release, b"1")

    @staticmethod
    def _enter(user: int, net: int) -> list[str]:
        """The command prefix that runs something inside the run's network."""
        return [
            _tool("nsenter"),
            f"--user=/proc/self/fd/{user}",
            f"--net=/proc/self/fd/{net}",
            "--preserve-credentials",
        ]

    async def _block(self, user: int, net: int) -> None:
        addresses, routes = await host_networks()
        destinations = blocked_destinations(
            addresses, routes, allow_local=self._allow_local
        )
        commands = [
            ["link", "add", BLOCKED_LINK, "type", "dummy"],
            ["link", "set", BLOCKED_LINK, "up"],
            ["addr", "add", _BLOCKED_ADDRESS, "dev", BLOCKED_LINK],
            *(
                ["route", "replace", d, "dev", BLOCKED_LINK]
                for d in destinations
            ),
        ]
        for command in commands:
            r = await run_process(
                [*self._enter(user, net), _tool("ip"), *command],
                env=_ENV,
                timeout_s=SETUP_TIMEOUT_S,
                pass_fds=(user, net),
            )
            if not r.ok:
                raise NetworkError(
                    f"cannot block access ({' '.join(command)}): {r.stderr.strip()}"
                )
        self._record(
            "net.blocked",
            {"destinations": destinations, "local_network": self._allow_local},
        )

    async def _watch(self, user: int, net: int) -> None:
        self._watcher = await asyncio.create_subprocess_exec(
            *self._enter(user, net),
            sys.executable, "-I", str(_WATCHER),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_ENV,
            pass_fds=(user, net),
        )  # fmt: skip
        assert self._watcher.stdout is not None
        first = await self._watcher.stdout.readline()
        if b'"ready"' not in first:
            raise NetworkError("the network watcher did not start")
        self._watching = asyncio.create_task(self._relay(self._watcher.stdout))

    async def _relay(self, lines: asyncio.StreamReader) -> None:
        complete = False
        try:
            while line := await lines.readline():
                fields = json.loads(line)
                event = fields.pop("event")
                complete = complete or event == "watch.summary"
                self._record(f"net.{event}", fields)
        except (
            Exception
        ) as exc:  # noqa: BLE001 -- unrecorded traffic must not go on
            self._failed(f"its network activity could not be recorded ({exc})")
            return
        if not complete and not self._closing:
            self._failed("the network watcher stopped")

    async def _finish_watching(self) -> None:
        self._closing = True
        if self._watcher is None:
            return
        if self._watcher.stdin is not None:
            self._watcher.stdin.close()
        try:
            if self._watching is not None:
                await asyncio.wait_for(self._watching, _DRAIN_S)
            await asyncio.wait_for(self._watcher.wait(), _DRAIN_S)
        except TimeoutError:
            self._watcher.kill()
            await self._watcher.wait()
            self._record("net.watch_incomplete", {})

    async def _connect(self, user: int, net: int) -> None:
        ready_read, ready_write = self._pipe()
        exit_read, _exit_write = self._pipe()  # held open for as long as we are
        with tempfile.TemporaryFile() as log:
            self._helper = await asyncio.create_subprocess_exec(
                self._slirp_path,
                "--configure",
                "--mtu=65520",
                f"--cidr={SUBNET}",
                "--disable-host-loopback",
                "--enable-seccomp",
                f"--ready-fd={ready_write}",
                f"--exit-fd={exit_read}",
                f"--userns-path=/proc/self/fd/{user}",
                "--netns-type=path",
                f"/proc/self/fd/{net}",
                "tap0",
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                env=_ENV,
                pass_fds=(ready_write, exit_read, user, net),
            )
            self._close(ready_write, exit_read)
            if await _readable(ready_read) != b"1":
                log.seek(0)
                tail = log.read()[-500:].decode(errors="replace").strip()
                raise NetworkError(
                    f"slirp4netns could not connect the sandbox: {tail}"
                )
