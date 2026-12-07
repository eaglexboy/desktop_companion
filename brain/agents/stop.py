"""Telling the companion to stop, while it is handed over to a task (Dedicated
Task Mode) and so does not run the model for anything else.

Only a message that is nothing but a request to stop counts: "stop it, and then
tell me a joke" is conversation, and conversation waits until the task ends.
"""

from __future__ import annotations

import re

from brain.locales import alternation

_STOP = re.compile(
    rf"^\s*(?:(?:{alternation('stop', 'leads')})[\s,]+)*"
    rf"(?:{alternation('stop', 'verbs')})"
    rf"(?:\s+(?:{alternation('stop', 'tails')}))*\s*[.!¡]*\s*$",
    re.IGNORECASE,
)


def is_stop_request(text: str) -> bool:
    return len(text) <= 60 and "?" not in text and bool(_STOP.match(text))
