"""Taking permissions back by telling the companion: "forget my permissions for
git", "stop letting pdf-tools use the internet", "forget all skill permissions".

Fixed rules on the user's own message, with no model call. Taking back only ever
narrows what a skill may do, so it needs no confirmation and a spoken request is
enough. The message must start with the instruction, so that talk about
permissions is left to the conversation.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from brain.locales import alternation, either, words
from brain.skills.permissions import (
    INTERNET,
    LOCAL,
    NETWORK,
    READ,
    WRITE,
    PermissionStore,
)

# (tool, target) filters for `PermissionStore.revoke`; None matches any
Narrow = tuple[tuple[str | None, str | None], ...]
EVERYTHING: Narrow = ((None, None),)
_KINDS: dict[str, Narrow] = {
    "local network": ((NETWORK, LOCAL),),
    "internet": ((NETWORK, INTERNET), (NETWORK, LOCAL)),
    "file": ((READ, None), (WRITE, None)),
}


def _words(key: str) -> str:
    return alternation("revoke", key)


_LEAD = (
    r"^\s*(?:[\w'-]+\s*,\s*)?"  # "Pip, ..."
    rf"(?:(?:{_words('lead_words')})\b[\s,]*)*"
)
_END = rf"(?:\s*,?\s*(?:{_words('end_words')}))?\s*[.!?]*\s*$"


def _messages(key: str) -> tuple[re.Pattern[str], ...]:
    """Patterns for a whole message, between its usual start and end."""
    return tuple(
        re.compile(
            p.replace("{lead}", _LEAD).replace("{end}", _END), re.IGNORECASE
        )
        for p in words("revoke", key)
    )


_FORGET = _messages("forget")
_STOP = _messages("stop_allowing")
_ALL_NAMES = re.compile(rf"^(?:{_words('all_names')})$", re.IGNORECASE)


@dataclass(frozen=True)
class Request:
    name: str | None  # None: every skill
    narrow: Narrow = EVERYTHING
    # the message is clearly about skill permissions, even if no name matches
    certain: bool = True


def _narrow(kind: str | None) -> Narrow:
    kind = " ".join((kind or "").casefold().split())
    if not kind:
        return EVERYTHING
    if re.search(_words("local_kind"), kind):
        return _KINDS["local network"]
    if re.search(_words("file_kind"), kind):
        return _KINDS["file"]
    return _KINDS["internet"]


def _first(patterns: tuple[re.Pattern[str], ...], text: str):
    return next(filter(None, (p.match(text) for p in patterns)), None)


def parse(text: str) -> Request | None:
    """What a message asks to take back, or None if it is not such a request."""
    if match := _first(_FORGET, text):
        groups = match.groupdict()
        name = groups.get("name")
        if name and _ALL_NAMES.match(name.strip()):
            name = None
        elif not name and not groups.get("all"):
            return None  # "forget my permissions": whose? Left to conversation
        return Request(
            name,
            _narrow(groups.get("kind") or groups.get("kind2")),
            certain=bool(
                re.fullmatch(
                    _words("permission_nouns"), groups["noun"], re.IGNORECASE
                )
                or groups.get("skillword")
            ),
        )
    if match := _first(_STOP, text):
        name = match["name"]
        if _ALL_NAMES.match(name.strip()):
            name = None
        rest = match["rest"] or ""
        kind = re.search(_words("rest_kinds"), rest, re.IGNORECASE)
        return Request(name, _narrow(kind[0] if kind else None), certain=False)
    return None


def _plain(name: str) -> str:
    name = name.casefold().strip().strip("\"'`")
    skill = _words("skill_words")
    name = re.sub(rf"^(?:{either(words('revoke', 'articles'))})\s+", "", name)
    name = re.sub(rf"\s+(?:{skill})$", "", name)
    name = re.sub(rf"^(?:{skill})\s+", "", name)
    return re.sub(r"[\s_-]+", "-", name)


def matching(
    name: str, skill_ids: Iterable[str], aliases: dict[str, str]
) -> list[str]:
    """The skills a name refers to: an id, a bare name, `name@source` or an
    alias. Several skills of one name all match: taking too much back only means
    being asked again."""
    wanted = _plain(name)
    found = []
    for skill_id in skill_ids:
        source, _, bare = skill_id.rpartition("/")
        names = [skill_id, bare, f"{bare}@{source}", aliases.get(skill_id, "")]
        if wanted and any(wanted == _plain(n) for n in names if n):
            found.append(skill_id)
    return found


def revoke(
    store: PermissionStore, skills: Iterable[str | None], narrow: Narrow
) -> int:
    return sum(
        store.revoke(skill, tool=tool, target=target)
        for skill in skills
        for tool, target in narrow
    )
