"""Message catalogue for the companion's own lines (greetings, notices).
English is the source of truth and the fallback; a missing key or language
falls back to English and is logged once. `es-mx` entries override `es`,
which overrides nothing else: lookup goes exact tag, primary language, English.
The lines are the `[messages]` table of each `locales/<tag>.toml`.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from brain.language import normalize_language, primary_language
from brain.locales import LOCALES

logger = logging.getLogger("deskmate.messages")

GENDERED: dict[str, dict[str, dict[str, str]]] = {
    tag: data["gendered_lines"]
    for tag, data in LOCALES.items()
    if "gendered_lines" in data
}

CATALOGUE: dict[str, dict[str, str]] = {
    tag: data["messages"] for tag, data in LOCALES.items() if "messages" in data
}


def has_language(language: str) -> bool:
    """Whether the catalogue has any entry for this language (or its primary)."""
    tag = normalize_language(language) or language
    return tag in CATALOGUE or primary_language(tag) in CATALOGUE


_warned: set[tuple[str, str]] = set()


def _lookup(language: str, key: str) -> str | None:
    tag = normalize_language(language) or language
    own, user = _genders()
    for candidate in (tag, primary_language(tag)):
        variants = GENDERED.get(candidate, {}).get(key, {})
        for name in (f"self_{own}", f"user_{user}"):
            if name in variants:
                return variants[name]
        value = CATALOGUE.get(candidate, {}).get(key)
        if value is not None:
            return value
    return None


# The companion's gender and the user's ("feminine", "masculine" or "neutral").
_genders: Callable[[], tuple[str, str]] = lambda: ("neutral", "neutral")


def set_gender_source(source: Callable[[], tuple[str, str]]) -> None:
    global _genders
    _genders = source


def message(lang: str, key: str, /, **values: object) -> str:
    """The line `key` in `language`, formatted with `values`."""
    template = _lookup(lang, key)
    if template is None:
        if (lang, key) not in _warned:
            _warned.add((lang, key))
            logger.warning(
                "no %r message for language %r; using English", key, lang
            )
        template = _lookup("en", key) or key
    # Day-part words carry their own plural ending in Spanish ("os días").
    if "{part_suffix}" in template and "part" in values:
        values = {
            **values,
            "part_suffix": _lookup(lang, f"part.{values['part']}") or "",
        }
    elif "part" in values:
        values = {
            **values,
            "part": _lookup(lang, f"part.{values['part']}") or values["part"],
        }
    return template.format(**values)


# --- what the overlay shows ---------------------------------------------------
# Questions, menus and other fixed text on screen are in the pinned language, or
# the home language when none is pinned: unlike a spoken reply, they should not
# change each time detection does.

_interface: Callable[[], str] = lambda: "en"


def set_interface_language(source: Callable[[], str]) -> None:
    global _interface
    _interface = source


def interface_language() -> str:
    return _interface()


def ui(key: str, /, **values: object) -> str:
    """The line `key` for the screen."""
    return message(interface_language(), key, **values)


def templates(language: str, prefix: str) -> dict[str, str]:
    """Every line under `prefix`, by the rest of its key, with the placeholders
    left for whoever shows it to fill."""
    return {
        key.removeprefix(prefix): _lookup(language, key) or english
        for key, english in CATALOGUE["en"].items()
        if key.startswith(prefix)
    }
