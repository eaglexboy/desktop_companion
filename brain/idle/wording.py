"""How the companion words its one question to the user (brain/idle/runner.py).

The question is the only thing it ever says on its own. Its wording may come
from the local model, but never what it is asking for: the access is listed on
screen from the permission system's own text, and the model is shown only the
skill's name, never its description (which comes from whoever wrote the skill).
A reply that does not look like a short polite line naming the skill is
dropped for the fixed wording.
"""

from __future__ import annotations

import re

MAX_LINE = 240
_NAME = re.compile(r"[^\w .-]")

PROMPT = (
    "{persona} Write ONE short, polite sentence in {language} that asks the user to approve a skill "
    'called "{skill}" for you to use on your own, when they are not talking to you. Address the user with '
    "{address_note}. Do not describe what the skill does, do not promise anything, no emoji, no quotation "
    "marks, no preamble. Reply with the sentence only."
)


def safe_name(skill: str) -> str:
    """A skill's name for a prompt (its id's last part): letters, digits, spaces, dots, dashes, short."""
    return _NAME.sub("", skill.rsplit("/", 1)[-1]).strip()[:40]


def build_prompt(persona: str, language: str, skill: str, address: str) -> str:
    note = (
        f'the words "{address.lstrip(", ")}" in your sentence'
        if address
        else "no title or name"
    )
    return PROMPT.format(
        persona=" ".join(persona.split())[:200]
        or "You are a friendly desktop companion.",
        language=language,
        skill=safe_name(skill),
        address_note=note,
    )


def accept(text: str | None, skill: str) -> str | None:
    """The model's line if it can be used, else None."""
    if not text:
        return None
    line = " ".join(text.split()).strip("\"'“”‘’ ")
    if not line or len(line) > MAX_LINE:
        return None
    if safe_name(skill).lower() not in line.lower():
        return None  # it must say what it is asking about
    if re.search(r"https?://|[`<>{}\[\]]", line):
        return None
    return line
