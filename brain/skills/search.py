"""Finding the skill a request needs (docs/ADR_SKILLS_AND_AGENT_ORCHESTRATION.md,
4.3 "Selection without listing").

A small in-memory BM25 index over what the standard calls a skill's metadata:
name, description, the user's own search tags and the category. Only enabled
skills are in it: a disabled one is absent, so no query can reach it. No model
and no dependency; the cost of a search does not depend on how long the
skills' instructions are.

`decide` is the rule that says whether a search already settled the matter or a
model must choose. It is fixed and tested without any model.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field

from brain.locales import words

K1 = 1.5
B = 0.75
# How often a word is counted in each field: a match in the name says more than
# one somewhere in the prose.
WEIGHT_NAME = 3
WEIGHT_TAGS = 2
WEIGHT_CATEGORY = 2
WEIGHT_DESCRIPTION = 1

_WORD = re.compile(r"[^\W_]+", re.UNICODE)
_STOP = frozenset(words("search", "filler"))
_ENDINGS = words(
    "search", "endings"
)  # coarse on purpose; "pdf" and "pdfs" meet


def tokens(text: str) -> list[str]:
    """Lower-case words, without filler, each cut back to a rough stem."""
    out = []
    for word in _WORD.findall(text.casefold()):
        if word in _STOP or len(word) < 2:
            continue
        for ending in _ENDINGS:
            if word.endswith(ending) and len(word) - len(ending) >= 3:
                word = word[: -len(ending)]
                break
        out.append(word)
    return out


@dataclass(frozen=True)
class Entry:
    """What is searched for one skill."""

    skill_id: str
    name: str
    description: str
    category: str = ""
    tags: tuple[str, ...] = ()


@dataclass(frozen=True)
class Hit:
    skill_id: str
    score: float


@dataclass(frozen=True)
class Decision:
    """`kind` is "none" (no candidate), "selected" (`skill_id` is the one) or
    "choose" (a model must pick one of `candidates`)."""

    kind: str
    skill_id: str | None = None
    candidates: tuple[Hit, ...] = field(default=())


def parse_tags(raw: object) -> tuple[str, ...]:
    """`deskmate.tags` metadata: words separated by commas or spaces."""
    return tuple(t for t in re.split(r"[,\s]+", str(raw or "").casefold()) if t)


class Index:
    def __init__(self, entries: Iterable[Entry]) -> None:
        self._entries = {e.skill_id: e for e in entries}
        self._terms: dict[str, Counter[str]] = {}
        self._length: dict[str, int] = {}
        document_frequency: Counter[str] = Counter()
        for e in self._entries.values():
            counts: Counter[str] = Counter()
            for text, weight in (
                (e.name, WEIGHT_NAME),
                (" ".join(e.tags), WEIGHT_TAGS),
                (e.category, WEIGHT_CATEGORY),
                (e.description, WEIGHT_DESCRIPTION),
            ):
                for term in tokens(text):
                    counts[term] += weight
            self._terms[e.skill_id] = counts
            self._length[e.skill_id] = sum(counts.values())
            document_frequency.update(counts.keys())
        n = len(self._entries)
        self._idf = {
            term: math.log(1 + (n - df + 0.5) / (df + 0.5))
            for term, df in document_frequency.items()
        }
        self._average = (sum(self._length.values()) / n) if n else 0.0

    def __len__(self) -> int:
        return len(self._entries)

    def categories(self) -> list[str]:
        """The categories of the indexed skills, the most common first."""
        counted = Counter(
            e.category for e in self._entries.values() if e.category
        )
        return [
            c for c, _ in sorted(counted.items(), key=lambda i: (-i[1], i[0]))
        ]

    def search(
        self, query: str, *, category: str | None = None, limit: int = 5
    ) -> list[Hit]:
        """Skills that share a word with the query, best first. A category
        narrows the search to that category."""
        wanted = {t for t in tokens(query) if t in self._idf}
        if not wanted:
            return []
        category = (category or "").strip().casefold()
        hits = []
        for skill_id, counts in self._terms.items():
            if (
                category
                and self._entries[skill_id].category.casefold() != category
            ):
                continue
            norm = 1 - B + B * self._length[skill_id] / (self._average or 1.0)
            score = sum(
                self._idf[t] * counts[t] * (K1 + 1) / (counts[t] + K1 * norm)
                for t in wanted
                if counts[t]
            )
            if score > 0:
                hits.append(Hit(skill_id, round(score, 6)))
        hits.sort(key=lambda h: (-h.score, h.skill_id))
        return hits[:limit]


def decide(hits: list[Hit], *, winner_margin: float) -> Decision:
    """One candidate wins outright. With more, the leader wins when its score
    is at least `winner_margin` times the runner-up's, however many there are;
    a close call goes to a model. (Measured 2026-12-01: sending every search
    with more than three candidates to a model meant nearly all of them did.)"""
    if not hits:
        return Decision("none")
    if len(hits) == 1:
        return Decision("selected", hits[0].skill_id, tuple(hits))
    if hits[0].score >= winner_margin * hits[1].score:
        return Decision("selected", hits[0].skill_id, tuple(hits))
    return Decision("choose", None, tuple(hits))
