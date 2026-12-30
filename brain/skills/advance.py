"""Reading approval given in advance out of the user's own request
(docs/ADR_SKILLS_AND_AGENT_ORCHESTRATION.md, "Approval in advance"):
"Research X, and if you need to search the web that's OK."

Fixed rules from the `[advance]` tables of `brain/locales`, with no model call, so that nothing a model
says can widen what the user said. They err towards reading too little: what is
missed is simply asked about when the task needs it. A sentence counts only if it
gives permission ("you can", "it's OK to") and holds no "not"; a folder counts
only if the sentence also says to read or change it.

Only ever give this the user's own message. What it finds is still confirmed with
them (`PermissionBroker.approve_in_advance`).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from brain.locales import alternation, either, merged, words

MAX_REQUEST = 1000  # anything longer is more than a request: likely pasted


@dataclass(frozen=True)
class Read:
    network: bool = False
    local_network: bool = False
    read_paths: tuple[str, ...] = ()
    write_paths: tuple[str, ...] = ()


def _words(key: str) -> str:
    return alternation("advance", key)


def _patterns(key: str) -> re.Pattern[str]:
    """Whole patterns, each with its own word boundaries."""
    return re.compile(_words(key))


_PERMISSION = re.compile(rf"\b(?:{_words('permission')})\b")
# "let me know if you can ..." gives nothing
_ASKING = re.compile(
    rf"\b(?:{_words('asking_lead')})\s+(?:(?:{_words('asking_if')})\s+)?"
    rf"(?:{_words('asking_you')})\b"
)
_HARMLESS = re.compile(rf"\b(?:{_words('harmless')})\b")
_NEGATION = _patterns("negation")
_INTERNET = re.compile(
    either(
        (
            (
                rf"\b(?:{_words('internet_verbs')})\b[^,]*?"
                rf"\b(?:{_words('internet_nouns')})\b"
            ),
            *words("advance", "internet"),
        )
    )
)
_LAN = _patterns("local_network")
_WRITE = _words("write_verbs")
_READ = _words("read_verbs")
_TOKEN = re.compile(
    rf"\b(?:(?P<write>{_WRITE})|(?P<read>{_READ}))\b|\x00(?P<path>\d+)\x00"
)

# a name for a folder of the user's -> its key in the desktop's user-dirs file
_FOLDERS = merged("advance", "folders")
_FALLBACK = {
    "DOCUMENTS": "Documents", "DOWNLOAD": "Downloads", "DESKTOP": "Desktop",
    "PICTURES": "Pictures", "MUSIC": "Music", "VIDEOS": "Videos",
}  # fmt: skip
_NAMED = (
    rf"\b(?:{_words('possessives')})\s+(?P<folder>{either(_FOLDERS)})\b"
    rf"(?:\s+(?:{_words('folder_words')}))?"
)
_PATHS = re.compile(
    r"""(?P<q>["'`])(?P<quoted>(?:~/|/)[^\n]*?)(?P=q)(?![\w/])"""
    r"""|(?<![\w.:/~])(?P<bare>(?:~/|/)[^\s"'`<>|,;]+)"""
    rf"""|(?i:{_NAMED})""",
)
_QUOTED = re.compile(r'"[^"\n]*"|“[^”]*”|`[^`]*`')
_CLAUSES = re.compile(
    rf"[.!;\n]+(?:\s+|$)|\?|,?\s+\b(?:{_words('clause_breaks')})\b"
)


def user_folder(key: str, home: Path | None = None) -> str:
    """Where the desktop keeps the user's Documents, Downloads and so on."""
    home = home or Path.home()
    config = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    try:
        text = (config / "user-dirs.dirs").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        text = ""
    found = re.search(rf'^XDG_{key}_DIR="(.*)"', text, re.MULTILINE)
    if found:
        value = found[1]
        if value.startswith("$HOME"):
            # user-dirs.dirs always uses "/", whatever this host does; let
            # Path join the rest onto `home` properly instead of leaving a
            # literal "/" stuck to a Windows-style path.
            rest = value[len("$HOME") :].lstrip("/")
            return str(home / rest) if rest else str(home)
        return value
    return str(home / _FALLBACK[key])


def read_request(text: str, home: Path | None = None) -> Read:
    if len(text) > MAX_REQUEST:
        return Read()
    text = re.sub(
        r"```.*?(?:```|\Z)", " ", text, flags=re.DOTALL
    )  # code blocks
    text = re.sub(r"^[ \t]*>.*$", " ", text, flags=re.MULTILINE)  # quoted lines
    text = text.replace("’", "'").replace("\x00", "")
    paths: list[str] = []

    def hold(match: re.Match[str]) -> str:
        if match["folder"]:
            path = user_folder(_FOLDERS[match["folder"].lower()], home)
        elif match["quoted"]:
            path = match["quoted"]
        else:
            path = match["bare"].rstrip(".!?:)]}")
        paths.append(path)
        rest = (
            match[0][len(match["bare"].rstrip(".!?:)]}")) :]
            if match["bare"]
            else ""
        )
        return f" \x00{len(paths) - 1}\x00{rest} "

    # paths are set aside first: they hold the dots that would end a sentence
    text = _PATHS.sub(hold, text)
    text = _QUOTED.sub(" ", text)  # words being quoted are not the user's own
    network = local = False
    reading: dict[str, None] = {}
    writing: dict[str, None] = {}
    # each question mark leaves a mark in its clause, so a question can be told apart
    for clause in _CLAUSES.split(text.replace("?", "\x01?")):
        lowered = _HARMLESS.sub(" ", clause.casefold())
        if (
            "\x01" in lowered
            or not _PERMISSION.search(lowered)
            or _ASKING.search(lowered)
            or _NEGATION.search(lowered)
        ):
            continue
        network = network or bool(_INTERNET.search(lowered))
        local = local or bool(_LAN.search(lowered))
        verbs: set[str] = set()
        mode = ""
        waiting: list[str] = []  # paths named before what to do with them
        for token in _TOKEN.finditer(lowered):
            if token["path"] is None:
                verbs.add("write" if token["write"] else "read")
                continue
            if verbs:
                mode = "write" if "write" in verbs else "read"
                verbs = set()
            path = paths[int(token["path"])]
            if mode:
                (writing if mode == "write" else reading)[path] = None
            else:
                waiting.append(path)
        if verbs:  # "... /a and /b, you can change them"
            late = writing if "write" in verbs else reading
            late.update(dict.fromkeys(waiting))
    return Read(
        network=network,
        local_network=local,
        read_paths=tuple(p for p in reading if p not in writing),
        write_paths=tuple(writing),
    )
