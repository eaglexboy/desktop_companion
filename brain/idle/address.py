"""What to call the user, from what the companion already knows.

A name the user's own (global) memory notes give wins; the caller falls back
to the gender noted for the user (sir / ma'am), and to nothing. How a note
states a name, and which words are not names, are in the locale files
(`[user_name]`), so a language is added there and not here.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from brain.locales import words

_WORD = r"([^\W\d_][\w'’-]{1,29})"
_PATTERNS = [
    re.compile(p.replace("{name}", _WORD), re.IGNORECASE)
    for p in words("user_name", "statements")
]
_NOT_NAMES = frozenset(w.casefold() for w in words("user_name", "not_names"))


def find_name(notes: Iterable[str]) -> str | None:
    """The first name a note gives (pinned notes first, as the caller orders
    them), or None. Only a capitalised word counts."""
    for note in notes:
        for pattern in _PATTERNS:
            for found in pattern.finditer(note):
                name = found.group(1).rstrip("'’-")
                if name[:1].isupper() and name.casefold() not in _NOT_NAMES:
                    return name
    return None
