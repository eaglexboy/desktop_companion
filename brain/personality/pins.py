"""Standing preferences: user notes that are pinned, so they are in every prompt and never pruned.

    python -m brain.personality.pins list
    python -m brain.personality.pins pin|unpin <id> [<id> ...]

The `remember` skill pins a note when the user says "always remember ..." and also notices when a
new note changes a pinned one (a preference the user has since changed), so it rewrites that note
instead of keeping both. The deciding is done by the model with a keyword fallback, and it only
ever rewrites a note that is already pinned.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import sys
from typing import Any

from brain.events import llm_purpose
from brain.personality.prompts import rank_memory_notes
from brain.personality.state import (
    MAX_STANDING_IN_PROMPT,
    MemoryNote,
    PersonalityStore,
)

logger = logging.getLogger("deskmate.personality.pins")

JUDGE_TIMEOUT_S = 5.0
# With many pinned notes only the ones sharing the most words with the new note are compared.
MAX_COMPARED = 40
# Without the model: a new note that shares at least this share of its words with a pinned one
# is taken as a change to it. Deliberately high; a miss only keeps two notes.
_OVERLAP_TO_REPLACE = 0.6
_WORD = re.compile(r"[^\W_]{3,}", re.UNICODE)

_JUDGE_PROMPT = """\
A user has standing notes about themselves that a companion always keeps in mind. They have just \
given a new note. Decide whether the new note CHANGES or RESTATES one of the standing notes: the \
same preference or fact (for example what they like to be called, their units, their favourite \
drink), now with a different or repeated value. A note about something else does not.

Standing notes:
{numbered}

New note: {new}

Answer with ONLY compact JSON: {{"replaces": <number of the standing note it changes, or null>}}
"""


def _words(text: str) -> set[str]:
    return set(_WORD.findall(text.lower()))


def _by_overlap(pinned: list[MemoryNote], new: str) -> MemoryNote | None:
    """The pinned note that shares the most words with `new`, if enough of them."""
    wanted = _words(new)
    best, best_share = None, 0.0
    for note in pinned:
        have = _words(note.note)
        if not wanted or not have:
            continue
        share = len(wanted & have) / min(len(wanted), len(have))
        if share > best_share:
            best, best_share = note, share
    return best if best_share >= _OVERLAP_TO_REPLACE else None


async def replaced_note(
    pool: Any, pinned: list[MemoryNote], new: str
) -> MemoryNote | None:
    """The pinned note that `new` changes or restates, or None. Never raises."""
    if not pinned:
        return None
    pinned = rank_memory_notes(pinned, new)[:MAX_COMPARED]
    if not pool.is_empty:
        numbered = "\n".join(f"{i}. {n.note}" for i, n in enumerate(pinned, 1))
        try:
            with llm_purpose("memory"):
                _, raw = await asyncio.wait_for(
                    pool.chat(
                        [
                            {
                                "role": "user",
                                "content": _JUDGE_PROMPT.format(
                                    numbered=numbered, new=new
                                ),
                            }
                        ],
                        max_tokens=40,
                    ),
                    JUDGE_TIMEOUT_S,
                )
            start, end = raw.find("{"), raw.rfind("}")
            verdict = json.loads(raw[start : end + 1])["replaces"]
            if verdict is None:
                return None
            index = int(verdict)
            if 1 <= index <= len(pinned):
                return pinned[index - 1]
            return None
        except Exception:  # a failed judgement must not lose the note
            logger.info(
                "pin judge unavailable, using word overlap", exc_info=True
            )
    return _by_overlap(pinned, new)


async def remember(
    store: PersonalityStore, pool: Any, note: str, *, always: bool = False
) -> str:
    """The `remember` skill: saves a note, pins it if asked, and rewrites the standing note it
    changes (pinned or not, that note stays pinned). Returns a short result for the status page.
    """
    changed = await replaced_note(pool, store.pinned_memory_notes(), note)
    if changed is not None:
        store.update_memory_note(changed.id, note)
        return f"updated a standing note (was: {changed.note})"
    if always:
        store.add_memory_note(note, pinned=True)
        return "saved as a standing note"
    store.add_memory_note(note)
    return "saved"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m brain.personality.pins",
        description="List, pin or unpin the notes the companion keeps about you.",
    )
    ap.add_argument("action", choices=["list", "pin", "unpin"])
    ap.add_argument("ids", nargs="*", type=int)
    args = ap.parse_args(argv)

    from brain.config import (
        MOOD_NAMES,
        TRAIT_NAMES,
        load_service_environment,
        load_settings,
    )

    load_service_environment()
    settings = load_settings()
    store = PersonalityStore(
        settings.personality_db_path,
        TRAIT_NAMES,
        MOOD_NAMES,
        identity_name=settings.personality.identity_name,
    )
    try:
        if args.action == "list":
            for note, pinned in store.all_memory_notes():
                print(
                    f"{note.id:5} {'pinned' if pinned else '      '}  {note.note}"
                )
            print(
                f"({store.count_pinned()} pinned; the {MAX_STANDING_IN_PROMPT} most relevant "
                "to each message are sent)"
            )
            return 0
        if not args.ids:
            print("give at least one note id (see `list`)", file=sys.stderr)
            return 2
        status = 0
        for note_id in args.ids:
            if store.set_memory_pinned(note_id, args.action == "pin"):
                print(f"{note_id}: {args.action}ned")
            else:
                print(f"no note {note_id}", file=sys.stderr)
                status = 1
        return status
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
