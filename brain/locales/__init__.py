"""Everything the brain knows about a particular language, one `<tag>.toml` per
language in this folder (README.md describes the sections).

Two ways of reading it: `LOCALES[tag]` for what belongs to the language of the
turn (the lines the companion says), and `words` / `alternation` / `merged` for
what the user may say, which is matched in every language at once.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Iterable
from pathlib import Path
from typing import Any

LOCALES_DIR = Path(__file__).parent

_NEVER = r"(?!)"  # matches nothing: an empty list must not match everything


def _load() -> dict[str, dict[str, Any]]:
    found = {}
    for path in LOCALES_DIR.glob("*.toml"):
        try:
            found[path.stem] = tomllib.loads(path.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as exc:
            raise ValueError(f"{path.name}: {exc}") from exc
    return dict(
        sorted(found.items(), key=lambda i: (i[1].get("priority", 1000), i[0]))
    )


LOCALES = _load()


def words(section: str, key: str) -> tuple[str, ...]:
    """The list `[section] key` of every language, in order, without repeats."""
    return tuple(
        dict.fromkeys(
            item
            for data in LOCALES.values()
            for item in data.get(section, {}).get(key, ())
        )
    )


def merged(section: str, key: str | None = None) -> dict[str, str]:
    """The table `[section]` (or `[section] key`) of every language in one."""
    found: dict[str, str] = {}
    for data in LOCALES.values():
        table = data.get(section, {})
        found.update(table.get(key, {}) if key else table)
    return found


def either(patterns: Iterable[str]) -> str:
    """Regex fragments as one alternation, to be put inside a group."""
    return "|".join(patterns) or _NEVER


def alternation(section: str, key: str) -> str:
    return either(words(section, key))


def literal_alternation(names: Iterable[str]) -> str:
    """Plain names as an alternation, the longest first."""
    return either(sorted(map(re.escape, names), key=len, reverse=True))
