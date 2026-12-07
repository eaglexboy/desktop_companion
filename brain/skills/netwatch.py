"""Watches a sandboxed run's network and reports it, one JSON object per line.

Run by brain/skills/network.py inside the run's network namespace (never
imported by the daemon at run time, standard library only). It prints
`{"event": "ready"}` once it is listening, then:

  flow.open        a new connection or datagram flow, and which way it went:
                   `out`, `blocked` (to a refused destination; dropped) or
                   `sandbox` (the run's own loopback, which is not the host's)
  flow.identified  what was first spoken on it: tls, http, ssh or unknown, with
                   the server name or Host header where there is one
  http.request     each request on an unencrypted HTTP connection: method and
                   the address asked for, query included
  dns.query        each name looked up
  flow.progress    totals so far, for flows still active
  flow.close       totals, when the run is over
  watch.summary    packets seen and any the kernel dropped before we read them

Apart from those names and addresses, nothing that was sent or received is
reported. Addresses can carry passwords and tokens. It ends when its standard
input closes, after reading what is still queued.
"""

from __future__ import annotations

import json
import os
import re
import select
import socket
import struct
import sys
import time

BLOCKED_LINK = (
    "blocked"  # the dead-end interface refused destinations are routed to
)
PROGRESS_S = 15.0
MAX_FLOWS = 4096
MAX_NAMES = 4096
MAX_TEXT = 255
MAX_URL = 4096
MAX_REQUESTS = 20_000

_ETH_P_ALL = 3
_ETH_IPV4, _ETH_IPV6 = 0x0800, 0x86DD
_OUTGOING = 4
_SOL_PACKET, _PACKET_STATISTICS = 263, 6
_PROTOCOLS = {1: "icmp", 6: "tcp", 17: "udp", 58: "icmpv6"}
_HTTP_METHODS = (
    b"GET ",
    b"POST ",
    b"PUT ",
    b"HEAD ",
    b"DELETE ",
    b"OPTIONS ",
    b"PATCH ",
    b"CONNECT ",
    b"TRACE ",
)
_METHODS = b"|".join(m.strip() for m in _HTTP_METHODS)
_REQUEST = re.compile(rb"(?:" + _METHODS + rb") [^ \r\n]+ HTTP/1\.[01]")
_DNS_TYPES = {
    1: "A",
    5: "CNAME",
    12: "PTR",
    15: "MX",
    16: "TXT",
    28: "AAAA",
    33: "SRV",
    65: "HTTPS",
    255: "ANY",
}


def _text(raw: bytes) -> str:
    return raw[:MAX_TEXT].decode("ascii", errors="replace")


def parse_ip(
    packet: bytes, ethertype: int
) -> tuple[str, str, int, bytes] | None:
    """(source, destination, protocol number, payload), or None if it is not IP."""
    if ethertype == _ETH_IPV4 and len(packet) >= 20:
        header = (packet[0] & 0x0F) * 4
        total = int.from_bytes(packet[2:4], "big") or len(packet)
        if int.from_bytes(packet[6:8], "big") & 0x1FFF:
            return None  # a later fragment: no ports to read
        return (socket.inet_ntop(socket.AF_INET, packet[12:16]), socket.inet_ntop(socket.AF_INET, packet[16:20]),
                packet[9], packet[header:total])  # fmt: skip
    if ethertype == _ETH_IPV6 and len(packet) >= 40:
        proto, offset = packet[6], 40
        while (
            proto in (0, 43, 60) and len(packet) >= offset + 8
        ):  # extension headers
            proto, offset = (
                packet[offset],
                offset + (packet[offset + 1] + 1) * 8,
            )
        return (socket.inet_ntop(socket.AF_INET6, packet[8:24]), socket.inet_ntop(socket.AF_INET6, packet[24:40]),
                proto, packet[offset:])  # fmt: skip
    return None


def tls_server_name(data: bytes) -> str | None:
    """The server name in a TLS ClientHello; "" if it is one without a name,
    None if `data` is not a ClientHello."""
    if len(data) < 6 or data[0] != 0x16 or data[1] != 0x03 or data[5] != 0x01:
        return None
    try:
        at = 5 + 4 + 2 + 32  # record, handshake header, version, random
        at += 1 + data[at]  # session id
        at += 2 + int.from_bytes(data[at : at + 2], "big")  # cipher suites
        at += 1 + data[at]  # compression methods
        end = at + 2 + int.from_bytes(data[at : at + 2], "big")
        at += 2
        while at + 4 <= min(end, len(data)):
            kind, size = struct.unpack_from("!HH", data, at)
            if kind == 0:
                name_size = int.from_bytes(data[at + 7 : at + 9], "big")
                return _text(data[at + 9 : at + 9 + name_size])
            at += 4 + size
    except (IndexError, struct.error):
        pass
    return ""


def identify(data: bytes) -> dict[str, str]:
    """What the first bytes of a TCP conversation look like."""
    name = tls_server_name(data)
    if name is not None:
        return {"protocol": "tls", "name": name}
    if data.startswith(b"SSH-"):
        return {
            "protocol": "ssh",
            "banner": _text(data.split(b"\r")[0].split(b"\n")[0]),
        }
    if data.startswith(_HTTP_METHODS):
        found = {"protocol": "http", "method": _text(data.split(b" ", 1)[0])}
        for line in data.split(b"\r\n")[1:]:
            if line.lower().startswith(b"host:"):
                found["name"] = _text(line[5:].strip())
                break
        return found
    return {"protocol": "unknown", "first_bytes": data[:8].hex()}


def request_lines(data: bytes) -> tuple[list[tuple[str, str, bool]], bytes]:
    """The HTTP requests in a stretch of what was sent, as (method, address,
    cut short), and the unfinished end to put before what comes next."""
    *lines, rest = data.split(b"\r\n")
    found = []
    for line in lines:
        # searched for, not matched: a request can follow a body on the same line
        if m := _REQUEST.search(line):
            method, address, _ = m.group().split(b" ")
            found.append(
                (
                    method.decode(),
                    address[:MAX_URL].decode(errors="replace"),
                    len(address) > MAX_URL,
                )
            )
    if len(rest) > MAX_URL:  # too long to wait for: report what there is
        head = rest.split(b" ", 2)
        if rest.startswith(_HTTP_METHODS) and len(head) > 1:
            found.append(
                (
                    head[0].decode(),
                    head[1][:MAX_URL].decode(errors="replace"),
                    True,
                )
            )
        rest = b""
    return found, rest


def dns_question(message: bytes) -> tuple[str, str] | None:
    """(name, type) of a DNS query, or None."""
    if (
        len(message) < 17
        or message[2] & 0x80
        or not int.from_bytes(message[4:6], "big")
    ):
        return None
    labels, at = [], 12
    while at < len(message) and message[at]:
        size = message[at]
        if size > 63:
            return None
        labels.append(
            message[at + 1 : at + 1 + size].decode("ascii", errors="replace")
        )
        at += 1 + size
    if at + 3 > len(message):
        return None
    kind = int.from_bytes(message[at + 1 : at + 3], "big")
    return ".".join(labels)[:MAX_TEXT], _DNS_TYPES.get(kind, str(kind))


class Watcher:
    """Turns packets into events. `emit` receives each event as a dict."""

    def __init__(self, emit, clock=time.monotonic) -> None:
        self._emit = emit
        self._clock = clock
        self.flows: dict[tuple, dict] = {}
        self.overflow = 0
        self._names: set[tuple[str, str]] = set()
        self.requests = self.requests_dropped = 0
        self._reported = clock()

    def packet(
        self, link: str, outgoing: bool, ethertype: int, packet: bytes
    ) -> None:
        if link == "lo" and not outgoing:
            return  # loopback shows every packet twice
        parsed = parse_ip(packet, ethertype)
        if parsed is None:
            return
        source, destination, number, payload = parsed
        if number == 58 and payload[:1] and 130 <= payload[0] <= 143:
            return  # IPv6 neighbour and multicast chatter the kernel sends by itself
        local_port = remote_port = flags = 0
        data = b""
        if number in (6, 17) and len(payload) >= 8:
            first, second = struct.unpack_from("!HH", payload)
            local_port, remote_port = (
                (first, second) if outgoing else (second, first)
            )
            if number == 6 and len(payload) >= 20:
                flags, data = payload[13], payload[(payload[12] >> 4) * 4 :]
            elif number == 17:
                data = payload[8:]
        remote = destination if outgoing else source
        key = (number, local_port, remote, remote_port)
        flow = self.flows.get(key)
        if flow is None:
            if link == "lo" and number == 6 and flags & 0x12 != 0x02:
                return  # on loopback only a connection attempt starts a flow
            if (
                link == "lo"
                and (number, remote_port, source, local_port) in self.flows
            ):
                return  # a reply on a flow already known
            if len(self.flows) >= MAX_FLOWS:
                if not self.overflow:
                    self._emit({"event": "flow.limit", "limit": MAX_FLOWS})
                self.overflow += 1
                return
            via = (
                "blocked"
                if link == BLOCKED_LINK
                else "sandbox" if link == "lo" else "out"
            )
            flow = self.flows[key] = {
                "proto": _PROTOCOLS.get(number, str(number)), "dest": remote, "port": remote_port,
                "via": via, "source_port": local_port,
            }  # fmt: skip
            self._emit({"event": "flow.open", **flow})
            flow.update(bytes_out=0, bytes_in=0, packets_out=0, packets_in=0, identified=False,
                        changed=False, started=self._clock(), next=None, unfinished=b"",
                        encrypted=False)  # fmt: skip
        side = "out" if outgoing else "in"
        flow[f"bytes_{side}"] += len(packet)
        flow[f"packets_{side}"] += 1
        flow["changed"] = True
        if remote_port == 53 and outgoing and data:
            self._dns(flow, data[2:] if number == 6 else data)
        elif number == 6 and data and not flow["identified"]:
            found = identify(data)
            # a server speaking first only tells us something if we recognise it
            if outgoing or found["protocol"] != "unknown":
                flow["identified"] = True
                flow["encrypted"] = found["protocol"] in ("tls", "ssh")
                self._emit({"event": "flow.identified", "dest": remote, "port": remote_port,
                            "via": flow["via"], "source_port": local_port, **found})  # fmt: skip
        if number == 6 and outgoing and data and not flow["encrypted"]:
            self._requests(flow, int.from_bytes(payload[4:8], "big"), data)

    def _requests(self, flow: dict, sequence: int, data: bytes) -> None:
        """Follows what is sent in order, so that a request split over several
        packets is still read, and one sent again is not counted again."""
        end = (sequence + len(data)) % 2**32
        if flow["next"] is not None and sequence != flow["next"]:
            behind = (flow["next"] - sequence) % 2**32
            if behind < 2**31:  # sent again: only what is new
                if behind >= len(data):
                    return
                data = data[behind:]
            else:
                flow["unfinished"] = b""  # something in between was missed
        flow["next"] = end
        found, flow["unfinished"] = request_lines(flow["unfinished"] + data)
        for method, address, cut in found:
            if self.requests >= MAX_REQUESTS:
                if not self.requests_dropped:
                    self._emit({"event": "http.limit", "limit": MAX_REQUESTS})
                self.requests_dropped += 1
                continue
            self.requests += 1
            self._emit({"event": "http.request", "dest": flow["dest"], "port": flow["port"],
                        "via": flow["via"], "source_port": flow["source_port"], "method": method,
                        "path": address, **({"truncated": True} if cut else {})})  # fmt: skip

    def _dns(self, flow: dict, message: bytes) -> None:
        question = dns_question(message)
        if (
            question is None
            or question in self._names
            or len(self._names) >= MAX_NAMES
        ):
            return
        self._names.add(question)
        self._emit(
            {
                "event": "dns.query",
                "name": question[0],
                "type": question[1],
                "dest": flow["dest"],
            }
        )

    def _totals(self, event: str, flow: dict) -> None:
        keys = (
            "proto",
            "dest",
            "port",
            "via",
            "source_port",
            "bytes_out",
            "bytes_in",
            "packets_out",
            "packets_in",
        )
        self._emit({"event": event, **{k: flow[k] for k in keys},
                    "seconds": round(self._clock() - flow["started"], 3)})  # fmt: skip

    def progress(self) -> None:
        if self._clock() - self._reported < PROGRESS_S:
            return
        self._reported = self._clock()
        for flow in self.flows.values():
            if flow["changed"]:
                flow["changed"] = False
                self._totals("flow.progress", flow)

    def close(self, packets: int, dropped: int) -> None:
        for flow in self.flows.values():
            self._totals("flow.close", flow)
        self._emit({"event": "watch.summary", "flows": len(self.flows), "flows_not_recorded": self.overflow,
                    "requests_not_recorded": self.requests_dropped,
                    "packets": packets, "packets_dropped": dropped})  # fmt: skip


def _emit(event: dict) -> None:
    sys.stdout.write(json.dumps(event, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def main() -> None:
    sock = socket.socket(
        socket.AF_PACKET, socket.SOCK_DGRAM, socket.htons(_ETH_P_ALL)
    )
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
    sock.setblocking(False)
    watcher = Watcher(_emit)
    packets = 0

    def drain() -> None:
        nonlocal packets
        while True:
            try:
                data, (link, ethertype, kind, *_) = sock.recvfrom(262144)
            except BlockingIOError:
                return
            packets += 1
            watcher.packet(link, kind == _OUTGOING, ethertype, data)

    _emit({"event": "ready"})
    while True:
        readable, _, _ = select.select([sock, sys.stdin], [], [], 1.0)
        drain()
        watcher.progress()
        if sys.stdin in readable and not os.read(sys.stdin.fileno(), 1024):
            break
    drain()
    _, dropped = struct.unpack(
        "II", sock.getsockopt(_SOL_PACKET, _PACKET_STATISTICS, 8)
    )
    watcher.close(packets, dropped)


if __name__ == "__main__":
    main()
