"""The skill audit log (brain/skills/audit.py) and the network watcher that feeds it
(brain/skills/netwatch.py).

The real tests need `bwrap` and `slirp4netns` and are skipped without them. None of
them needs the internet: what they look at is attempts that are blocked."""

from __future__ import annotations

import json
import os
import socket
import stat
import struct
from pathlib import Path

import pytest

from brain.skills import netwatch, network
from brain.skills.audit import AuditError, AuditLog
from brain.skills.sandbox import SandboxPolicy, SandboxPolicyError
from brain.tests.test_sandbox import MemoryAudit, make_runner, needs_bwrap
from brain.tests.test_skill_network import needs_slirp


def read(log: AuditLog) -> list[dict]:
    return [
        json.loads(line)
        for path in sorted(log.directory.glob("*.jsonl"))
        for line in path.read_text(encoding="utf-8").splitlines()
    ]


# --- the log ----------------------------------------------------------------------


def test_records_are_appended_one_per_line_and_private(tmp_path):
    log = AuditLog(tmp_path / "audit")
    log.write("a", "run1", detail="line one\nline two", path=tmp_path)
    AuditLog(log.directory).write("b", event="spoof", run="spoof", ts=0)
    first, second = read(log)
    assert (first["event"], first["run"], first["v"]) == ("a", "run1", 1)
    assert (second["event"], second["run"]) == ("b", None) and second["ts"] > 0
    if (
        os.name != "nt"
    ):  # Windows has no POSIX mode bits to check (ADR_WINDOWS_PORT.md 2.6)
        assert stat.S_IMODE(log.directory.stat().st_mode) == 0o700
        [file] = log.directory.iterdir()
        assert stat.S_IMODE(file.stat().st_mode) == 0o600


def test_a_log_that_cannot_be_written_is_an_error(tmp_path):
    (tmp_path / "file").write_text("")
    with pytest.raises(AuditError):
        AuditLog(tmp_path / "file" / "audit")


# --- reading packets ----------------------------------------------------------------


def client_hello(name: str) -> bytes:
    server = struct.pack("!HBH", len(name) + 3, 0, len(name)) + name.encode()
    extensions = struct.pack("!HH", 0, len(server)) + server
    body = (
        b"\x03\x03" + bytes(32) + b"\x00" + b"\x00\x02\x13\x01" + b"\x01\x00"
        + struct.pack("!H", len(extensions)) + extensions
    )  # fmt: skip
    handshake = b"\x01" + len(body).to_bytes(3, "big") + body
    return b"\x16\x03\x01" + struct.pack("!H", len(handshake)) + handshake


def test_what_is_spoken_is_recognised_without_keeping_it():
    assert netwatch.identify(client_hello("example.com")) == {
        "protocol": "tls",
        "name": "example.com",
    }
    http = b"GET /secret?token=1 HTTP/1.1\r\nHost: example.org\r\nCookie: c\r\n\r\n"
    assert netwatch.identify(http) == {
        "protocol": "http",
        "method": "GET",
        "name": "example.org",
    }
    assert (
        netwatch.identify(b"SSH-2.0-OpenSSH\r\nmore")["banner"]
        == "SSH-2.0-OpenSSH"
    )
    assert netwatch.identify(b"\x00\x01binary")["protocol"] == "unknown"
    for cut in range(0, 60, 7):  # a truncated greeting never raises
        netwatch.identify(client_hello("example.com")[:cut])


def test_dns_questions_are_read_and_replies_ignored():
    query = (
        struct.pack("!HHHHHH", 1, 0x0100, 1, 0, 0, 0)
        + b"\x07example\x03com\x00\x00\x10\x00\x01"
    )
    assert netwatch.dns_question(query) == ("example.com", "TXT")
    assert netwatch.dns_question(query[:2] + b"\x81" + query[3:]) is None
    assert netwatch.dns_question(query[:15]) is None


def tcp_packet(src, dst, sport, dport, flags=0x18, data=b"", seq=0) -> bytes:
    tcp = (
        struct.pack("!HHIIBBHHH", sport, dport, seq, 0, 0x50, flags, 0, 0, 0)
        + data
    )
    return (
        struct.pack("!BBHHHBBH", 0x45, 0, 20 + len(tcp), 0, 0, 64, 6, 0)
        + socket.inet_aton(src) + socket.inet_aton(dst) + tcp
    )  # fmt: skip


def test_a_connection_is_reported_once_with_totals_at_the_end():
    events: list[dict] = []
    watch = netwatch.Watcher(events.append)
    me, there = "198.19.77.100", "203.0.113.9"
    watch.packet(
        "tap0", True, 0x800, tcp_packet(me, there, 5000, 443, flags=0x02)
    )
    watch.packet(
        "tap0", False, 0x800, tcp_packet(there, me, 443, 5000, flags=0x12)
    )
    hello = tcp_packet(me, there, 5000, 443, data=client_hello("a.example"))
    watch.packet("tap0", True, 0x800, hello)
    watch.packet("tap0", True, 0x800, hello)
    watch.close(packets=4, dropped=0)
    assert [e["event"] for e in events] == [
        "flow.open", "flow.identified", "flow.close", "watch.summary",
    ]  # fmt: skip
    opened, found, closed, _ = events
    assert (opened["dest"], opened["port"], opened["via"]) == (
        there,
        443,
        "out",
    )
    assert found["name"] == "a.example"
    assert (closed["packets_out"], closed["packets_in"]) == (3, 1)


def test_a_server_speaking_ssh_on_a_web_port_shows_up():
    events: list[dict] = []
    watch = netwatch.Watcher(events.append)
    me, there = "198.19.77.100", "203.0.113.9"
    watch.packet(
        "tap0", True, 0x800, tcp_packet(me, there, 5000, 443, flags=0x02)
    )
    watch.packet(
        "tap0",
        False,
        0x800,
        tcp_packet(there, me, 443, 5000, data=b"SSH-2.0-x\r\n"),
    )
    assert events[-1]["protocol"] == "ssh" and events[-1]["port"] == 443


def sent(chunks, start=1000) -> list[dict]:
    """The requests seen when `chunks` are sent on one connection; a chunk may
    be (offset, bytes) to send something again or leave a gap."""
    events: list[dict] = []
    watch = netwatch.Watcher(events.append)
    at = 0
    for chunk in chunks:
        offset, data = chunk if isinstance(chunk, tuple) else (at, chunk)
        at = offset + len(data)
        packet = tcp_packet(
            "198.19.77.100", "203.0.113.9", 5000, 80, data=data,
            seq=(start + offset) % 2**32,
        )  # fmt: skip
        watch.packet("tap0", True, 0x800, packet)
    return [e for e in events if e["event"] == "http.request"]


GET = b"GET /items?id=7&token=abc HTTP/1.1\r\nHost: a.example\r\n\r\n"


def test_every_http_request_is_reported_with_its_query():
    post = b"POST /a/b?x=1 HTTP/1.1\r\nContent-Length: 2\r\n\r\nhi"
    found = sent([GET, post, GET + GET])
    assert [(e["method"], e["path"]) for e in found] == [
        ("GET", "/items?id=7&token=abc"),
        ("POST", "/a/b?x=1"),
        ("GET", "/items?id=7&token=abc"),
        ("GET", "/items?id=7&token=abc"),
    ]
    assert found[0]["dest"] == "203.0.113.9" and "truncated" not in found[0]


@pytest.mark.parametrize("start", [1000, 2**32 - 5], ids=["plain", "wraps"])
def test_split_and_repeated_packets_count_a_request_once(start):
    pieces = [GET[:1], GET[1:9], GET[9:30], GET[30:]]
    assert len(sent(pieces, start)) == 1
    assert len(sent([GET, (0, GET), (5, GET[5:])], start)) == 1
    # partly new: what was already seen is not read twice
    assert len(sent([GET, (0, GET + GET)], start)) == 2


def test_long_addresses_are_cut_and_encrypted_traffic_is_not_searched():
    [long] = sent([b"GET /?q=" + b"a" * 9000 + b" HTTP/1.1\r\n\r\n"])
    assert long["truncated"] and len(long["path"]) == netwatch.MAX_URL
    assert sent([client_hello("a.example"), GET]) == []


def test_the_number_of_requests_is_bounded(monkeypatch):
    monkeypatch.setattr(netwatch, "MAX_REQUESTS", 2)
    assert len(sent([GET] * 5)) == 2


def test_the_number_of_flows_is_bounded_and_says_so(monkeypatch):
    monkeypatch.setattr(netwatch, "MAX_FLOWS", 3)
    events: list[dict] = []
    watch = netwatch.Watcher(events.append)
    for port in range(10):
        watch.packet(
            "tap0", True, 0x800, tcp_packet("1.1.1.1", "2.2.2.2", 5000, port)
        )
    watch.close(10, 0)
    assert [e["event"] for e in events].count("flow.limit") == 1
    assert events[-1]["flows_not_recorded"] == 7


def test_junk_packets_are_ignored():
    watch = netwatch.Watcher(lambda e: None)
    for junk in (b"", b"\x45", bytes(19), b"\xff" * 64):
        for ethertype in (0x800, 0x86DD, 0x806):
            watch.packet("tap0", True, ethertype, junk)


# --- runs -------------------------------------------------------------------------


@needs_bwrap
async def test_a_run_is_recorded_from_start_to_end_without_secrets(tmp_path):
    audit = MemoryAudit()
    await make_runner(audit=audit).run(
        ["/bin/sh", "-c", "echo out; exit 2"],
        SandboxPolicy(read_paths=(tmp_path,), env={"API_KEY": "s3cret"}),
    )
    start, end = audit.records[0], audit.records[-1]
    assert (start["event"], end["event"]) == ("run.start", "run.end")
    assert {r["run"] for r in audit.records} == {start["run"]}
    assert start["env_names"] == ["API_KEY"]
    assert start["read_paths"] == [str(tmp_path)] and start["network"] is False
    assert (end["returncode"], end["stdout_chars"]) == (2, 4)
    assert "s3cret" not in json.dumps(audit.records)


@needs_bwrap
async def test_a_refused_run_is_recorded():
    audit = MemoryAudit()
    with pytest.raises(SandboxPolicyError):
        await make_runner(audit=audit).run(
            ["/usr/bin/true"], SandboxPolicy(read_paths=(Path("/etc"),))
        )
    assert [r["event"] for r in audit.records] == ["run.start", "run.failed"]
    assert "/etc" in audit.records[1]["detail"]


@needs_bwrap
async def test_the_audit_log_cannot_be_granted_and_a_full_disk_runs_nothing(
    tmp_path,
):
    log = AuditLog(tmp_path / "audit")
    runner = make_runner(audit=log)
    with pytest.raises(SandboxPolicyError):
        await runner.run(
            ["/usr/bin/true"], SandboxPolicy(write_paths=(tmp_path,))
        )

    class Broken(MemoryAudit):
        def write(self, *a, **kw):
            raise AuditError("full")

    with pytest.raises(AuditError):
        await make_runner(audit=Broken()).run(
            ["/usr/bin/touch", str(tmp_path / "ran")],
            SandboxPolicy(write_paths=(tmp_path,)),
        )
    assert not (tmp_path / "ran").exists()


CONNECT = """
import socket, sys
for host, port in (("192.168.254.254", 8080), ("10.99.99.99", 22), ("127.0.0.1", 8765)):
    s = socket.socket(); s.settimeout(0.5)
    try: s.connect((host, port))
    except OSError: pass
    s.close()
u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); u.sendto(b"x", ("172.16.5.5", 9999))
q = b"\\x00\\x01\\x01\\x00\\x00\\x01" + bytes(6) + b"\\x08deskmate\\x07invalid\\x00\\x00\\x01\\x00\\x01"
u.sendto(q, (sys.argv[1], 53))
"""


@needs_bwrap
@needs_slirp
async def test_a_networked_run_records_every_attempt_blocked_ones_included():
    audit = MemoryAudit()
    r = await make_runner(audit=audit).run(
        ["/usr/bin/python3", "-I", "-c", CONNECT, network.NAMESERVER],
        SandboxPolicy(allow_network=True),
    )
    assert r.ok, (r.stderr, r.stopped)
    events = [r["event"] for r in audit.records]
    assert (
        events[:2] == ["run.start", "net.blocked"] and events[-1] == "run.end"
    )
    assert (
        "net.watch.summary" in events and "net.watch_incomplete" not in events
    )
    opened = {
        (r["dest"], r["port"], r["via"])
        for r in audit.records
        if r["event"] == "net.flow.open"
    }
    assert {
        ("192.168.254.254", 8080, "blocked"),
        ("10.99.99.99", 22, "blocked"),
        ("172.16.5.5", 9999, "blocked"),
        ("127.0.0.1", 8765, "sandbox"),
        (network.NAMESERVER, 53, "out"),
    } <= opened
    assert any(
        r["event"] == "net.dns.query" and r["name"] == "deskmate.invalid"
        for r in audit.records
    )
    assert {r["run"] for r in audit.records} == {audit.records[0]["run"]}


@needs_bwrap
@needs_slirp
@pytest.mark.parametrize("failure", ["watcher dies", "log fails"])
async def test_a_run_that_can_no_longer_be_watched_is_stopped(
    monkeypatch, tmp_path, failure
):
    class FailsOnTraffic(MemoryAudit):
        def write(self, event, run=None, /, **fields):
            if event == "net.flow.open" and failure == "log fails":
                raise AuditError("full")
            super().write(event, run, **fields)

    if failure == "watcher dies":
        leaves = tmp_path / "watcher.py"  # says it is ready, then is gone
        leaves.write_text(
            'import time\nprint(\'{"event":"ready"}\', flush=True)\ntime.sleep(0.3)\n'
        )
        monkeypatch.setattr(network, "_WATCHER", leaves)
    audit = FailsOnTraffic()
    r = await make_runner(audit=audit).run(
        [
            "/usr/bin/python3", "-I", "-c",
            CONNECT + "import time; time.sleep(1.5)", network.NAMESERVER,
        ],
        SandboxPolicy(allow_network=True),
    )  # fmt: skip
    expected = "watcher stopped" if failure == "watcher dies" else "recorded"
    assert expected in r.stopped and not r.ok
