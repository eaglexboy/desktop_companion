"""What the user is told when a task ends, and the file that goes with it.

A helper finishes with a `summary`, which is said in full, and may add an
`answer` with more detail. Something looked up that is more than a line or two
is also saved to `answer.md` in the task's own folder, so that what was missed by
ear can be read; the user is told where. A file the task wrote in a folder the
user let it change is named too.

Opening a file is offered only for something that was looked up, and only for
kinds of file that are read, never run.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from brain.locales import words

logger = logging.getLogger("deskmate.agents")

ANSWER, ACTION = "answer", "action"
MAX_SAID = 6000  # a guard only: an answer is said as long as it is
EASY_TO_HEAR = 200  # an answer no longer than this needs no file to go back to
ANSWER_FILE = "answer.md"
MAX_NAME = 100  # longer than this is not "a few words"
# Opened with the user's own program for them; none of these can run anything.
OPENABLE = frozenset({".md", ".txt", ".csv", ".tsv", ".json", ".log", ".pdf"})
OFFER_S = 600.0  # how long "should I open it?" waits for an answer

_YES = frozenset(words("answers", "yes"))
_NO = frozenset(words("answers", "no"))


@dataclass(frozen=True)
class Report:
    kind: str = ANSWER
    path: str = ""  # a file to tell the user about
    openable: bool = False  # offer to open it
    name: str = ""  # the job in a few words, as the helper put it


def said_part(text: str, limit: int = MAX_SAID) -> str:
    """`text`, or as many of its first whole sentences as fit in `limit`."""
    text = text.strip()
    if len(text) <= limit:
        return text
    head = text[:limit]
    ends = [m.end() for m in re.finditer(r"[.!?…](?=\s)", head)]
    if ends and ends[-1] > limit // 3:
        return head[: ends[-1]]
    return head.rsplit(" ", 1)[0] + "…"


def short_name(text: str) -> str:
    """The helper's few words for the job, to follow "Finished:"; empty if it
    gave none or wrote much more than a name."""
    name = " ".join(text.split()).rstrip(".!:;, ")
    return name if len(name) <= MAX_NAME else ""


def _changed(path: str, since: float) -> str | None:
    """The file written under `path` since `since`: itself, or in a folder the
    newest of those directly in it (the folder, if that cannot be told)."""
    try:
        changed = os.stat(path).st_mtime >= since - 1
        if not os.path.isdir(path):
            return path if changed else None
        with os.scandir(path) as entries:
            new = [
                (entry.stat().st_mtime, entry.path)
                for entry in entries
                if entry.is_file(follow_symlinks=False)
                and entry.stat().st_mtime >= since - 1
            ]
    except OSError:
        return None
    if new:
        return max(new)[1]
    return path if changed else None


def build(
    area: Path,
    *,
    kind: str,
    summary: str,
    answer: str,
    name: str = "",
    written: Iterable[str] = (),
    since: float = 0.0,
) -> Report:
    """`summary` is the whole of what the helper meant to be said; `written` the
    paths it was let change, of which those changed since `since` count."""
    kind = ACTION if kind == ACTION else ANSWER
    answer, summary = answer.strip(), summary.strip()
    full = answer if len(answer) > len(summary) else summary
    saved = ""
    looked_up = kind == ANSWER and len(full) > EASY_TO_HEAR
    if looked_up or full != said_part(summary):
        try:
            area.mkdir(parents=True, exist_ok=True, mode=0o700)
            (area / ANSWER_FILE).write_text(full + "\n", encoding="utf-8")
            saved = str(area / ANSWER_FILE)
        except OSError:
            logger.exception("could not save a task's answer")
    path = next(filter(None, (_changed(p, since) for p in written)), saved)
    openable = kind == ANSWER and bool(path) and can_open(path)
    return Report(kind, path, openable, short_name(name))


def can_open(path: str) -> bool:
    return Path(path).suffix.lower() in OPENABLE and Path(path).is_file()


def open_file(path: str) -> bool:
    """Opens a document with the user's own program for it."""
    if not can_open(path):
        return False
    try:
        if sys.platform == "win32":
            os.startfile(path)  # type: ignore[attr-defined]
        else:
            opener = "open" if sys.platform == "darwin" else "xdg-open"
            subprocess.Popen(  # noqa: S603 -- a fixed program, one path of ours
                [opener, path],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
    except OSError:
        logger.exception("could not open a task's file")
        return False
    return True


def read_yes_no(text: str) -> bool | None:
    """Whether a message is simply a yes or a no; None if it is anything else."""
    if "?" in text:
        return None
    plain = " ".join(re.sub(r"[.,!¡]", " ", text.casefold()).split())
    plain = plain.replace("’", "'")
    return False if plain in _NO else True if plain in _YES else None
