"""Which destinations count as "the local network" (docs/ADR_SKILLS_AND_AGENT_ORCHESTRATION.md,
§2 "Network approval"): a decision every platform's sandbox needs, and that
needs nothing platform-specific to make. Linux's own `IsolatedNetwork`
(brain/skills/network.py) answers a related but different question -- which
*machine addresses and routes* to dead-end -- from this machine's real
interfaces; this module answers it for one destination at a time, which is
what both `SkillRuntime.local_hosts` (to ask the user up front) and the
Windows network broker (to decide, per connection, docs/ADR_WINDOWS_PORT.md)
need.
"""

from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit


def host_of(value: str) -> str | None:
    """The host part of a URL or a bare `host[:port]`, or None."""
    text = value.strip()
    try:
        return urlsplit(text if "//" in text else f"//{text}").hostname
    except ValueError:
        return None


def on_local_network(host: str) -> bool:
    """True for a name or address that is another device on the user's own
    network (a private address, or a `.lan`, `.local` or one-word name), not
    this machine and not the internet."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        name = host.rstrip(".").lower()
        return (
            "." not in name
            and name != "localhost"
            or name.endswith(
                (
                    ".lan",
                    ".local",
                    ".internal",
                    ".home.arpa",
                    ".home",
                    ".localdomain",
                )
            )
        )
    return address.is_private and not address.is_loopback
