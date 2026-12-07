"""Turns a model reply into plain text fit to be spoken and shown in a bubble.

The companion talks out loud, so Markdown (asterisks, headings, bullets,
backticks) and emoji get read out as noise or dropped by the voice. The
system prompt asks for plain speech; this is the backstop for when the model
does it anyway. Applied once, in the chat path, so the spoken text, the
bubble, the stored chat and the chat_response event all agree.
"""

from __future__ import annotations

import re
from functools import partial
from urllib.parse import urlsplit

from brain.language import lookup_by_language
from brain.locales import LOCALES, words

_CODE_FENCE = re.compile(r"```[^\n]*\n?(.*?)```", re.DOTALL)
_INLINE_CODE = re.compile(r"`([^`\n]*)`")
_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_BARE_URL = re.compile(r"https?://[^\s<>\"`]+")
_HELD = re.compile("\x01(\\d+)\x01")
# *single asterisks* are emphasis ("a *huge* fan"), a vocal cue the voice
# should make ("*sigh*"), or a silent stage direction ("*antenna flickers*").
# Neither TTS engine takes emotion or non-verbal tags (Pocket has no style
# controls; VoxCPM only a voice-design prefix, which cloning ignores), so a cue
# is rewritten as a sound the engine can actually say. Tune the table by ear.
_SINGLE_STAR = re.compile(r"(?<![*\w])\*(?!\*)([^*\n]{1,200}?)\*(?![*\w])")


def _cue_table(
    rows: list[list[str]],
) -> tuple[tuple[re.Pattern[str], str], ...]:
    return tuple((re.compile(p, re.IGNORECASE), sound) for p, sound in rows)


# Spoken stand-ins per language (docs/ADR_MULTI_LANGUAGE_CHAT.md 2.5.6), from
# `[speech] cues`. The model may write the cue word in either language, so each
# table also matches the English word. A language with no table drops the cue
# rather than speaking an English sound inside foreign speech. `es-mx` uses `es`.
VOCAL_CUES: dict[str, tuple[tuple[re.Pattern[str], str], ...]] = {
    tag: _cue_table(data["speech"]["cues"])
    for tag, data in LOCALES.items()
    if "cues" in data.get("speech", {})
}


# Verbs a model writes as a one-word silent stage direction ("*smiles*",
# "*nodding*"). Only their INFLECTED forms count as an action: "*look* at
# this" is emphasis on a base word, but "*looks*" can only be a stage
# direction. Vocal cues ("*laughs*", "*sighs*") are caught earlier and become
# sounds, so they are deliberately not here. `action_verbs` are inflected by
# the English rules below; `action_forms` are matched as written.
_ACTION_VERBS = frozenset(words("speech", "action_verbs"))
_ACTION_FORMS = frozenset(words("speech", "action_forms"))
_ACTION_INFLECTIONS = ("s", "es", "ed", "d", "ing")


def _is_silent_action(word: str) -> bool:
    word = word.lower()
    if word in _ACTION_FORMS:
        return True
    for suffix in _ACTION_INFLECTIONS:
        if len(word) <= len(suffix) + 1 or not word.endswith(suffix):
            continue
        stem = word[: -len(suffix)]
        # smiles -> smile, nodded -> nod (doubled consonant), hopping -> hop,
        # waving -> wave (dropped e), curtsied -> curtsy.
        candidates = {
            stem,
            stem + "e",
            stem[:-1] if len(stem) > 2 and stem[-1] == stem[-2] else stem,
        }
        if stem.endswith("i"):
            candidates.add(stem[:-1] + "y")
        if suffix in ("es", "ed") and stem.endswith("i"):
            candidates.add(stem[:-1] + "y")
        if candidates & _ACTION_VERBS:
            return True
    return False


# Marks where a stage direction was removed, so the gap it leaves can be
# closed ("Sure thing *winks*." must not become "Sure thing .").
_DROPPED = "\x00"


def _star_span(match: re.Match[str], language: str = "en") -> str:
    inner = match.group(1).strip()
    table = lookup_by_language(VOCAL_CUES, language)
    for pattern, sound in table or ():
        if pattern.search(inner):
            return sound
    if table is None and _is_cue_like(inner):
        return _DROPPED
    words = inner.split()
    # Anything longer than a word is a silent action with nothing to say
    # aloud. One word is emphasis and keeps its word -- unless it is an
    # inflected action verb ("*smiles*"), which is a stage direction.
    if len(words) != 1 or _is_silent_action(words[0].strip(".,!?;:…")):
        return _DROPPED
    return inner


_BOLD = re.compile(r"(\*\*|__)(.+?)\1", re.DOTALL)
_ITALIC_UNDERSCORE = re.compile(r"(?<![\w])_([^_\n]+)_(?![\w])")
_STRIKE = re.compile(r"~~(.+?)~~", re.DOTALL)
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+", re.MULTILINE)
_BLOCKQUOTE = re.compile(r"^\s{0,3}>\s?", re.MULTILINE)
_BULLET = re.compile(r"^\s*(?:[-*+•]|\d{1,2}[.)])\s+", re.MULTILINE)
_RULE = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$", re.MULTILINE)
_TABLE_PIPES = re.compile(r"^\s*\|?[\s:|-]+\|[\s:|-]*$", re.MULTILINE)
_EMOTICON = re.compile(
    r"(?<!\w)[:;=8xX][-'^o]?[)(DPpOo3/\\|*$@]+(?!\w)|(?<!\w)<3(?!\w)|(?<!\w)\^_\^(?!\w)|(?<!\w)[oO]_[oO](?!\w)"
)
_EMOJI = re.compile(
    "["
    "\U0001f000-\U0001faff"  # pictographs, emoticons, transport, symbols, newer emoji
    "\U00002600-\U000027bf"  # misc symbols, dingbats
    "\U00002b00-\U00002bff"  # arrows, stars
    "\U0001f1e6-\U0001f1ff"  # flags
    "\U00002190-\U000021ff"
    "\U000025a0-\U000025ff"
    "\U00002300-\U000023ff"
    "\U0000fe00-\U0000fe0f"  # variation selectors
    "\U0000200d\U000020e3\U000e0020-\U000e007f"
    "]+"
)
_SENTENCE_END = (".", "!", "?", ":", ";", ",")


def _is_cue_like(inner: str) -> bool:
    """With no cue table for the language, a starred English cue word still must
    not be spoken: it is dropped. Other starred words are emphasis."""
    return any(p.search(inner) for p, _ in VOCAL_CUES["en"])


def _split_url(url: str) -> tuple[str, str]:
    """An address and the punctuation of the sentence that ran into it."""
    end = len(url)
    while end:
        last = url[end - 1]
        unopened = any(
            last == shut and url[:end].count(shut) > url[:end].count(opened)
            for opened, shut in (("(", ")"), ("[", "]"))
        )
        if last not in ".,;:!?…'*_" and not unopened:
            break
        end -= 1
    return url[:end], url[end:]


def _site(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").removeprefix("www.")
    except ValueError:
        return ""


def to_plain_speech(
    text: str, language: str = "en", *, keep_urls: bool = False
) -> str:
    """A web address becomes its site's name, which can be said; `keep_urls`
    leaves it whole, for text that is only read."""
    addresses: list[str] = []

    def hold(match: re.Match[str]) -> str:
        url, after = _split_url(match.group(0))
        addresses.append(url if keep_urls else _site(url))
        return f"\x01{len(addresses) - 1}\x01{after}"

    text = _CODE_FENCE.sub(lambda m: m.group(1), text)
    text = _IMAGE.sub("", text)
    text = _LINK.sub(r"\1", text)
    text = _BARE_URL.sub(hold, text)
    text = _INLINE_CODE.sub(r"\1", text)
    text = _SINGLE_STAR.sub(partial(_star_span, language=language), text)
    text = re.sub(r"[ \t]*\x00(?=[ \t]*[.,!?;:…])", "", text).replace(
        _DROPPED, ""
    )
    text = _BOLD.sub(r"\2", text)
    text = _STRIKE.sub(r"\1", text)
    text = _ITALIC_UNDERSCORE.sub(r"\1", text)
    text = _RULE.sub("", text)
    text = _TABLE_PIPES.sub("", text)
    text = _HEADING.sub("", text)
    text = _BLOCKQUOTE.sub("", text)
    text = _BULLET.sub("", text)
    text = _EMOJI.sub("", text)
    text = _EMOTICON.sub("", text)
    text = text.replace("*", "").replace("|", " ")

    # One line per thought becomes one sentence per thought, so the voice
    # pauses where the list or paragraph broke instead of running on.
    pieces = []
    for line in text.splitlines():
        line = re.sub(r"[ \t]+", " ", line).strip()
        if not line:
            continue
        pieces.append(line if line.endswith(_SENTENCE_END) else line + ".")
    plain = " ".join(pieces).strip()
    return _HELD.sub(lambda m: addresses[int(m.group(1))], plain)
