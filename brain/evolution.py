"""Avatar Appearance Evolution glue: wires together the router's
`change_appearance`/`revert_appearance` tool stubs, personality's
reflection-cycle autonomous-redesign eligibility gate, the Blender
compile/publish/stage pipeline, and desktop presence transitions.

The router's tool handlers and `reflect.py`'s `on_eligible` callback both
need an actual implementation somewhere; this module exists so
`brain/main.py` just instantiates `AvatarEvolution` and wires its methods
in as callbacks, rather than inlining this logic into main.py directly.
"""

from __future__ import annotations

import asyncio
import difflib
import itertools
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable, Coroutine
from pathlib import Path
from typing import Any

from brain.appearance.blender_gen import (
    CompileResult,
    cancel_running_build,
    compile_and_publish,
    reveal_staged,
)
from brain.appearance.manifest import (
    AssetManifest,
    load_manifest,
    mark_version_status,
    revert_to_version,
    save_manifest,
)
from brain.appearance.spec import (
    CatalogError,
    LookSpec,
    available_custom_templates,
    ensure_catalogs_seeded,
    example_look_spec,
    load_templates_catalog,
    load_wardrobe_catalog,
    look_summary,
    merge_delta,
    validate_against_catalogs,
)
from brain.appearance.thumbnails import ensure_thumbnails
from brain.config import Settings
from brain.events import emit, llm_purpose
from brain.llm_pool import LLMPool
from brain.personality.state import PersonalityStore
from brain.presence.desktop_bridge import PresenceState
from brain.router import Router

logger = logging.getLogger("deskmate.evolution")

_JSON_OBJECT_RE = re.compile(r"\{.*\}", re.DOTALL)


def _extract_json_object(raw: str) -> str:
    match = _JSON_OBJECT_RE.search(raw)
    return match.group(0) if match else raw


_DELTA_SYNTHESIS_PROMPT = """\
You are the appearance-design process behind a desktop companion agent's 3D \
avatar. Propose a small change to its look as a JSON delta -- only the \
fields that should change, to be merged onto the current look. Never invent \
values outside the catalogs below.

Current look:
{current_look_json}

Available base templates: {template_ids}
Available outfits: {outfits}
Available footwear: {footwear}
{wardrobe_notes}Available accessories per socket: {accessories}
{budget_block}
Context for this change: {trigger_context}

Use only the options listed above. If what was asked for cannot be done with \
them, still pick the closest options and add "unmet": "<one sentence: what is \
missing>" -- never invent an option name.

Respond with ONLY compact JSON representing the delta (a partial LookSpec; \
omit anything unchanged). Example shape:
{{"wardrobe": {{"outfit": "wizard_robe"}}, "accessories": {{"socket_eyes": "glasses"}}, "palette": {{"primary": "#1E1E2E"}}}}
"""


def describe_wearables(deploy_dir, template_ids: list[str]) -> tuple[str, Any]:
    """What the designer is told it can put on a body. Bodies differ (an
    installed model keeps its own clothes and may lack hands or a neck), so
    when every template offers the same accessories they are listed once, and
    otherwise per group of templates. Returns (extra prompt lines, accessories).
    """
    from brain.appearance.models import effective_wardrobe_catalog

    per_template = {
        t: effective_wardrobe_catalog(deploy_dir, t) for t in template_ids
    }
    keep_clothes = [
        t for t, c in per_template.items() if c["outfits"] == ["none"]
    ]
    own_outfits = {
        t: [o for o in c["outfits"] if o != "none"]
        for t, c in per_template.items()
        if c["outfits"] != ["none"] and c["footwear"] == ["none"]
    }
    notes = ""
    if keep_clothes and len(keep_clothes) < len(per_template):
        notes += f"Outfits and footwear apply only to procedural bodies; {', '.join(keep_clothes)} keep their own clothes.\n"
    if own_outfits:
        listed = "; ".join(
            f"{t}: {', '.join(names)}" for t, names in own_outfits.items()
        )
        notes += f"These bodies keep their own clothes unless given one of their own outfits (the generic outfit and footwear lists do not apply to them): {listed}.\n"
    groups: dict[str, list[str]] = {}
    by_key: dict[str, Any] = {}
    for template, catalog in per_template.items():
        key = json.dumps(catalog["accessories"], sort_keys=True)
        groups.setdefault(key, []).append(template)
        by_key[key] = catalog["accessories"]
    if len(groups) <= 1:
        return notes, next(iter(by_key.values()), {})
    lines = "; ".join(
        f"on {', '.join(ts)}: {by_key[key]}" for key, ts in groups.items()
    )
    return notes, lines


_RETRY_SUFFIX = "\n\nYour previous answer was invalid: {error}\nRespond again with ONLY corrected compact JSON, same shape as before."

_AUTONOMOUS_BUDGET_BLOCK = (
    "Change at most 1 to 3 attributes total. {base_template_clause}\n"
)
_BASE_TEMPLATE_ALLOWED_CLAUSE = (
    'You may change "base_template" if a new one truly fits.'
)
_BASE_TEMPLATE_FORBIDDEN_CLAUSE = (
    'Do NOT include "base_template" in your delta.'
)

# Stages of one redesign, in order. `done`/`staged`/`failed` are terminal.
# Mirrored 1:1 by overlay/qml/Main.qml's appearance status pill.
_PROGRESS_LABELS = {
    "designing": "Designing a new look...",
    "building": "Building the 3D model...",
    "done": "New look ready!",
    "staged": "New look built, revealing it when you're back",
    "failed": "Couldn't change my look",
    "unchanged": "I already look like that",
}
ProgressHook = Callable[[dict[str, Any]], Awaitable[None]]

_MAX_AUTONOMOUS_LEAVES = 3
_BASE_TEMPLATE_OPENNESS_THRESHOLD = 85.0
_BASE_TEMPLATE_MIN_DAYS = 7


def _flatten(delta: dict, prefix: tuple = ()) -> list[tuple[tuple, object]]:
    leaves: list[tuple[tuple, object]] = []
    for key, value in delta.items():
        path = (*prefix, key)
        if isinstance(value, dict):
            leaves.extend(_flatten(value, path))
        else:
            leaves.append((path, value))
    return leaves


def _unflatten(leaves: list[tuple[tuple, object]]) -> dict:
    result: dict = {}
    for path, value in leaves:
        node = result
        for key in path[:-1]:
            node = node.setdefault(key, {})
        node[path[-1]] = value
    return result


def cap_delta_budget(delta: dict, max_leaves: int) -> dict:
    """Hard safety cap behind the LLM's own instruction-following (same
    philosophy as reflect.py's trait/mood clamps): truncates to the first
    `max_leaves` leaf fields (dict insertion order), rather than rejecting
    the whole delta outright."""
    leaves = _flatten(delta)
    if len(leaves) <= max_leaves:
        return delta
    return _unflatten(leaves[:max_leaves])


def base_template_change_allowed(
    store: PersonalityStore, openness: float
) -> bool:
    """Base template changes require openness >= 85 AND the current
    base_template to have been held for >= 7 days
    (`agent_state.base_template_since`, unset means "can't prove it's been
    long enough" -- never assumed true by absence)."""
    if openness < _BASE_TEMPLATE_OPENNESS_THRESHOLD:
        return False
    since_raw = store.get_agent_state("base_template_since")
    if since_raw is None:
        return False
    return (time.time() - float(since_raw)) >= _BASE_TEMPLATE_MIN_DAYS * 86400


def trigger_b_bias_lines(
    traits: dict[str, float], mood: dict[str, float]
) -> list[str]:
    """Only covers the trait/mood extremes with concrete guidance behind
    them -- no invented phrasing for axes/bands without a real rule (e.g.
    low boldness, low formality, valence)."""
    lines = []
    openness = traits.get("openness", 50.0)
    if openness >= 70:
        lines.append(
            "High openness: feel free to try a new wardrobe style, a new accessory socket, "
            "or even an alternate base template if it truly fits."
        )
    elif openness <= 30:
        lines.append(
            "Low openness: prefer slight palette tweaks or subtle accessory shifts over bold changes."
        )
    if traits.get("boldness", 50.0) >= 70:
        lines.append(
            "High boldness: favor vibrant, saturated palettes and striking, expressive accessories."
        )
    if traits.get("formality", 50.0) >= 70:
        lines.append(
            "High formality: favor structured, tailored outfits (e.g. a lab coat or vest) "
            "over casual or whimsical styles."
        )
    if mood.get("energy", 50.0) >= 70:
        lines.append(
            "High energy mood: lean toward brighter, more energetic accent colors."
        )
    if mood.get("stress", 50.0) >= 70:
        lines.append("Elevated stress mood: lean toward cozy, relaxed attire.")
    return lines


_VERSION_IN_REQUEST = re.compile(
    r"(?:\bversion|\bv|\blook|#)\s*(?:number\s*|no\.?\s*)?#?\s*(\d+)\b",
    re.IGNORECASE,
)


def _requested_version(request: str) -> int | None:
    """The look number a user named ("go back to version 12", "restore look #7"), or None."""
    match = _VERSION_IN_REQUEST.search(request or "")
    return int(match.group(1)) if match else None


# --- the look lock -----------------------------------------------------------------
#
# An imported model took real work to get right, and the designer (a language model
# picking from catalogs) cannot improve it: it has no wardrobe, and a redesign would
# quietly replace it with a generated body. So while the current look is a custom
# (imported) model, the companion will not change its look on its own and declines a
# request to, until the user says it may or asks for a generated look. The lock is
# derived, not stored: it holds while the current base template is a custom model the
# user has not unlocked, and `look_unlocked_for` remembers which one they did.

_CUSTOM_PREFIX = "custom:"
_UNLOCK_PHRASES = (
    "you can change your",
    "you may change your",
    "free to change your",
    "feel free to change your",
    "go ahead and change your",
    "okay to change your",
    "ok to change your",
    "fine to change your",
    "you can redesign",
    "you can switch your look",
    "unlock your look",
    "unlock your appearance",
    "unlock yourself",
)
_GENERATED_LOOK = re.compile(r"\b(generated|procedural)\b", re.IGNORECASE)
_LOCKED_REPLY = (
    "I'm keeping this look, it took a lot of work to get right. Tell me I can change my look "
    "and I will, or ask me to go back to a generated one."
)


_ACCESSORIES_REPLY = (
    "I can add or remove accessories, but I'm keeping my body and clothes. Tell me I can change "
    "my look if you want more than that."
)
_KEPT_REPLY = (
    "I'm keeping this look for now. Tell me I can change my look and I will."
)

# Per-personality look policy (agent_state "look_policy"; absent means "auto").
LOOK_AUTO, LOOK_LOCKED, LOOK_UNLOCKED, LOOK_ACCESSORIES = (
    "auto",
    "locked",
    "unlocked",
    "accessories",
)
_ACCESSORIES_ONLY_NOTE = (
    "\nThis character may only add or remove accessories. Do not change the body, outfit, "
    'footwear, colours, surface or proportions: propose only an "accessories" change.'
)
_POLICY_KEY = "look_policy"


def _wants_unlock(request: str) -> bool:
    lowered = (request or "").lower().replace("'", "").replace("’", "")
    return any(phrase.replace("'", "") in lowered for phrase in _UNLOCK_PHRASES)


def _wants_generated(request: str) -> bool:
    return bool(_GENERATED_LOOK.search(request or ""))


# Words of a request to switch to an installed model that name no model ("change your look to the
# BMO model"): what is left of the request once they are gone has to be the model's own name.
_SWITCH_FILLER = frozenset(
    [
        "change",
        "switch",
        "go",
        "turn",
        "your",
        "my",
        "look",
        "looks",
        "to",
        "into",
        "the",
        "a",
        "an",
        "be",
        "become",
        "use",
        "wear",
        "please",
        "back",
        "like",
        "as",
        "model",
        "character",
        "body",
        "version",
        "rig",
    ]
)
_MODEL_NAME_NOISE = frozenset({"animated", "rigged"})
# One of these has to be there: a bare name ("avocado?") is a mention, not a request.
_SWITCH_WORDS = frozenset(
    [
        "change",
        "switch",
        "turn",
        "become",
        "be",
        "use",
        "wear",
        "model",
        "character",
        "body",
        "version",
        "look",
        "go",
    ]
)


_REBUILD_WORDS = frozenset({"rebuild", "refresh", "reload", "redo", "remake"})
_REBUILD_TARGETS = frozenset(
    {"look", "model", "yourself", "it", "avatar", "body", "character"}
)


def _wants_rebuild(request: str) -> bool:
    """A request to build the look it already has again (a model's files may have changed under it)."""
    said = set(re.findall(r"[a-z0-9]+", (request or "").lower()))
    return bool(_REBUILD_WORDS & said) and bool(_REBUILD_TARGETS & said)


# The companion says it is making the change: "switching to", "I'll swap", "let me become". Only its
# own commitment counts, never the user's wording.
_PROMISES_A_CHANGE = re.compile(
    r"\b(?:switching|swapping|changing|shifting|becoming|transforming|morphing)\b"
    r"|\b(?:i'll|i will|i'm going to|let me|here goes|going to)\s+"
    r"(?:\w+\s+)?(?:switch|swap|change|shift|become|transform|morph|turn into)\b",
    re.IGNORECASE,
)


def _model_the_user_named(text: str, templates: list[str]) -> str | None:
    """The installed model whose whole name is among the words of `text`, wherever they are in it
    ("now let's test the robot polygonal one"), when exactly one is: a part of a name several models
    share ("robot") or two models named together name none."""
    said = set(re.findall(r"[a-z0-9]+", (text or "").lower()))
    names = {
        template: [
            w
            for w in template.removeprefix(_CUSTOM_PREFIX).split("_")
            if w not in _MODEL_NAME_NOISE
        ]
        for template in templates
    }
    vocabulary = {w for name in names.values() for w in name}
    mentioned = said & vocabulary
    if not mentioned:
        return None
    whole = [t for t, name in names.items() if name and set(name) <= said]
    if len(whole) == 1:
        return whole[0]
    if whole:
        return None
    # a part of a name that only one model has ("milo")
    return _model_of_words(mentioned, names)


def _model_title(template: str) -> str:
    """ "custom:milo_robot_rigged" as "milo robot"."""
    return " ".join(
        w
        for w in template.removeprefix(_CUSTOM_PREFIX).split("_")
        if w not in _MODEL_NAME_NOISE
    )


def _named_model(
    request: str, templates: list[str], *, needs_switch_word: bool = True
) -> str | None:
    """The installed model (a `custom:<name>` id) that `request` asks to become, if it asks for one
    and nothing else: the words that are left once the filler is gone are the model's name (a word
    one letter off, "avacado", counts as that name). Asking for a bunny-ears hat names no model.
    """
    said = re.findall(r"[a-z0-9]+", (request or "").lower())
    words = [w for w in said if w not in _SWITCH_FILLER]
    if not words or (needs_switch_word and not _SWITCH_WORDS & set(said)):
        return None
    names = {
        template: [
            w
            for w in template.removeprefix(_CUSTOM_PREFIX).split("_")
            if w not in _MODEL_NAME_NOISE
        ]
        for template in templates
    }
    vocabulary = sorted({w for name in names.values() for w in name})
    # A misspelt word is read as the name words it is close to (only for words of some length: "bmo"
    # is exact); a word two names are close to ("mile": mike, milo) leaves the other words to choose.
    options = [
        (
            [w]
            if w in vocabulary or len(w) < 4
            else difflib.get_close_matches(w, vocabulary, n=3, cutoff=0.75)
            or [w]
        )
        for w in words
    ]
    found = {
        match
        for choice in itertools.product(*options)
        if (match := _model_of_words(set(choice), names)) is not None
    }
    return found.pop() if len(found) == 1 else None


def _model_of_words(words: set[str], names: dict[str, list[str]]) -> str | None:
    """The model whose name is exactly `words`; failing that, the only one whose name has all of
    them ("milo" is "milo robot"; "robot" alone is several, so none)."""
    exact = [t for t, name in names.items() if name and words == set(name)]
    if exact:
        return max(exact, key=lambda t: len(names[t]))
    partial = [t for t, name in names.items() if words <= set(name)]
    return partial[0] if len(partial) == 1 else None


class AvatarEvolution:
    """Owns the real logic behind the two router tool stubs, the reflection
    loop's autonomous-redesign eligibility callback, the presence-transition
    reveal hook, boot-time staged-asset reconciliation, and asset-swap-failure
    rollback. Constructed once and wired into the Router/reflect.py/
    DesktopPresenceBridge by whatever assembles the daemon."""

    def __init__(
        self,
        settings: Settings,
        store: PersonalityStore,
        local_pool: LLMPool,
        *,
        get_presence_state: Callable[[], PresenceState] = lambda: (
            PresenceState.ACTIVE
        ),
        clock: Callable[[], float] = time.time,
        on_progress: ProgressHook | None = None,
    ) -> None:
        self._settings = settings
        self._store = store
        self._local_pool = local_pool
        self._get_presence_state = get_presence_state
        self._clock = clock
        self._on_progress = on_progress
        self._background_tasks: set[asyncio.Task] = set()
        # What the last delta synthesis could not do with the catalogs (the
        # model's own "unmet" note), and why it last failed -- read by the
        # caller right after `_synthesize_delta()` returns.
        self._unmet: str | None = None
        self._last_error: Exception | None = None
        ensure_catalogs_seeded(settings.deploy_dir)

    def wire_tools(self, router: Router) -> None:
        """Overwrites router.py's `change_appearance`/`revert_appearance`
        stubs (registered by `build_router()`) with the real handlers on
        this instance -- `Router.register_tool()` just does a dict
        assignment keyed by name, so re-registering under the same name
        cleanly replaces the stub. Called once by whatever assembles the
        daemon."""
        router.register_tool(
            "change_appearance",
            "Change the companion's visual appearance based on a free-form request.",
            {
                "type": "object",
                "properties": {"request": {"type": "string"}},
                "required": ["request"],
            },
            self.change_appearance,
        )
        router.register_tool(
            "revert_appearance",
            "Revert the companion's appearance to its previous look.",
            {"type": "object", "properties": {}},
            self.revert_appearance,
        )
        router.register_tool(
            "unlock_appearance",
            "Let the companion change its look again after the user said it may (an imported look is kept until then).",
            {"type": "object", "properties": {}},
            self.unlock_appearance,
        )

    # --- the look lock ------------------------------------------------------

    def look_policy(self) -> str:
        """This personality's rule for look changes: "auto" (an imported model is kept, a
        generated look may change), "locked" (never changes) or "unlocked" (may always change).
        """
        value = self._store.get_agent_state(_POLICY_KEY)
        return (
            value
            if value in (LOOK_LOCKED, LOOK_UNLOCKED, LOOK_ACCESSORIES)
            else LOOK_AUTO
        )

    def look_locked(self) -> bool:
        """True while the companion must not change its look: the personality says so, or
        (on "auto") the current look is an imported model the user has not freed.
        """
        policy = self.look_policy()
        if policy != LOOK_AUTO:
            return policy == LOOK_LOCKED
        base = self.current_look_spec().base_template
        return (
            base.startswith(_CUSTOM_PREFIX)
            and self._store.get_agent_state("look_unlocked_for") != base
        )

    def _refresh_lock(self) -> None:
        """Called after the current look changes: an unlock only covers the model it
        was given for, so moving to a different look forgets it (and the old model
        is locked again if it comes back)."""
        unlocked_for = self._store.get_agent_state("look_unlocked_for")
        if (
            unlocked_for is not None
            and unlocked_for != self.current_look_spec().base_template
        ):
            self._store.set_agent_state("look_unlocked_for", None)

    async def unlock_appearance(self, _request: str = "") -> str:
        """The `unlock_appearance` tool / `unlock_look` skill: the user says the
        companion may change its look again."""
        if not self.look_locked():
            return "My look isn't locked, I can change it whenever you ask."
        if self.look_policy() == LOOK_LOCKED:
            # The user's own word frees a look the personality was set to keep.
            self._store.set_agent_state(_POLICY_KEY, None)
        self._store.set_agent_state(
            "look_unlocked_for", self.current_look_spec().base_template
        )
        self._store.add_memory_note("The user said I may change my look again.")
        return "Okay, I'm free to change my look again."

    async def _back_to_generated(self) -> str:
        """Goes back to the most recent look that was not an imported model."""
        manifest = load_manifest(self._settings.deploy_dir)
        generated = [
            v.version
            for v in (manifest.versions if manifest else [])
            if not v.look_spec.get("base_template", "").startswith(
                _CUSTOM_PREFIX
            )
        ]
        if not generated:
            return "I don't have a generated look to go back to yet. Tell me I can change my look and I'll design one."
        return await self._restore_version(manifest, max(generated))

    # --- current look -----------------------------------------------------

    def current_look_spec(self) -> LookSpec:
        manifest = load_manifest(self._settings.deploy_dir)
        if manifest is not None:
            current = manifest.current()
            if current is not None:
                return LookSpec.model_validate(current.look_spec)
        # default_look_spec is a path relative to the repo root (same
        # convention blender_gen.py's GENERATOR_SCRIPT uses) -- not
        # workspace_dir/deploy_dir, which are pure runtime data locations.
        repo_root = Path(__file__).resolve().parent.parent
        default_path = repo_root / self._settings.appearance.default_look_spec
        if default_path.is_file():
            return LookSpec.model_validate(json.loads(default_path.read_text()))
        return example_look_spec()

    def current_look_summary(self) -> str:
        return look_summary(self.current_look_spec())

    def look_context(self) -> str:
        """What the companion is told about its look: the one-line summary and, so that it neither
        denies a model it has nor invents one, the models it can become. An installed model keeps its
        own colours, so the palette in the summary does not describe it."""
        spec = self.current_look_spec()
        summary = look_summary(spec)
        installed = available_custom_templates(self._settings.deploy_dir)
        if not installed:
            return summary
        names = [_model_title(t) for t in installed]
        worn = (
            f" You are wearing the installed model {_model_title(spec.base_template)}, which keeps its own colours and shape (the palette above does not apply to it)."
            if spec.base_template in installed
            else ""
        )
        return (
            f"{summary}{worn} Installed models you can become on request, and the only ones you have: "
            + ", ".join(names)
            + "."
        )

    # --- delta synthesis (shared by Trigger A and Trigger B) --------------

    async def _synthesize_delta(
        self,
        current: LookSpec,
        *,
        trigger_context: str,
        budget_block: str = "",
        allow_base_template_change: bool = True,
    ) -> dict | None:
        self._unmet = None
        self._last_error = None
        if self._local_pool.is_empty:
            logger.warning(
                "no local LLM pool configured, cannot synthesize an appearance delta"
            )
            return None

        catalogs_dir = self._settings.catalogs_dir
        templates = load_templates_catalog(catalogs_dir)["templates"]
        wardrobe_catalog = load_wardrobe_catalog(catalogs_dir)
        wardrobe_notes, accessories = describe_wearables(
            self._settings.deploy_dir,
            [
                *sorted(templates),
                *available_custom_templates(self._settings.deploy_dir),
            ],
        )
        accessories_only = self.look_policy() == LOOK_ACCESSORIES
        if accessories_only:
            trigger_context += _ACCESSORIES_ONLY_NOTE
        prompt = _DELTA_SYNTHESIS_PROMPT.format(
            current_look_json=current.model_dump_json(),
            template_ids=", ".join(
                [
                    *sorted(templates),
                    *available_custom_templates(self._settings.deploy_dir),
                ]
            ),
            outfits=", ".join(wardrobe_catalog["outfits"]),
            footwear=", ".join(wardrobe_catalog["footwear"]),
            wardrobe_notes=wardrobe_notes,
            accessories=accessories,
            budget_block=budget_block,
            trigger_context=trigger_context,
        )

        last_error: Exception | None = None
        for attempt in range(2):
            try:
                with llm_purpose("appearance"):
                    _, raw = await self._local_pool.chat(
                        [{"role": "user", "content": prompt}], max_tokens=400
                    )
                delta = json.loads(_extract_json_object(raw))
                if not isinstance(delta, dict):
                    raise TypeError(
                        f"expected a JSON object, got {type(delta).__name__}"
                    )
                unmet = delta.pop("unmet", None)
                if not allow_base_template_change:
                    delta.pop("base_template", None)
                if accessories_only:
                    # Whatever the designer proposed, only its accessories are taken.
                    changed = delta.get("accessories")
                    delta = (
                        {"accessories": changed}
                        if isinstance(changed, dict)
                        else {}
                    )
                if budget_block:
                    delta = cap_delta_budget(delta, _MAX_AUTONOMOUS_LEAVES)
                merged = merge_delta(current, delta)
                validate_against_catalogs(merged, self._settings.deploy_dir)
                self._unmet = (
                    unmet.strip()[:300]
                    if isinstance(unmet, str) and unmet.strip()
                    else None
                )
                return delta
            except (
                Exception
            ) as exc:  # noqa: BLE001 -- a bad delta must not crash the caller
                last_error = exc
                self._last_error = exc
                if attempt == 0:
                    prompt = prompt + _RETRY_SUFFIX.format(error=exc)

        logger.warning(
            "delta synthesis failed twice (%s), giving up for this trigger",
            last_error,
        )
        return None

    def _stamp_redesign_metadata(
        self, previous: LookSpec, new: LookSpec
    ) -> None:
        self._store.set_agent_state(
            "last_redesign_timestamp", str(self._clock())
        )
        if new.base_template != previous.base_template:
            self._store.set_agent_state(
                "base_template_since", str(self._clock())
            )

    def _is_user_active(self) -> bool:
        return self._get_presence_state() == PresenceState.ACTIVE

    async def _progress(self, stage: str, source: str, **extra: Any) -> None:
        """Narrates one redesign stage to the event bus (status page) and the
        `on_progress` hook (overlay). Observation only: a failing hook must
        never break the redesign it is reporting on."""
        payload = {
            "stage": stage,
            "label": _PROGRESS_LABELS[stage],
            "source": source,
            **extra,
        }
        emit(f"appearance.{stage}", payload)
        logger.info(
            "appearance %s (%s)%s",
            stage,
            source,
            f": {extra['error']}" if "error" in extra else "",
        )
        if self._on_progress is None:
            return
        try:
            await self._on_progress(payload)
        except Exception:
            logger.exception(
                "appearance on_progress hook failed for stage %r", stage
            )

    async def _finish(self, result: CompileResult, source: str) -> None:
        stage = "done" if result.outcome == "published" else "staged"
        if result.outcome == "published":
            self._refresh_lock()
        await self._progress(stage, source, version=result.version)

    # --- Trigger A: user-prompted ------------------------------------------

    def _schedule_background(
        self, coro: Coroutine[Any, Any, Any]
    ) -> asyncio.Task:
        task = asyncio.ensure_future(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    def is_direct_look_request(self, request: str) -> bool:
        """Whether `request` is just a request to become one of the installed models, or to build the
        current look again: asked for plainly enough to be carried out without the designer.
        """
        return _named_model(
            request, available_custom_templates(self._settings.deploy_dir)
        ) is not None or (
            _wants_rebuild(request)
            and self.current_look_spec().base_template.startswith(
                _CUSTOM_PREFIX
            )
        )

    def promised_look_change(self, user_text: str, reply: str) -> str | None:
        """The installed model the companion said it is switching to, when the user's message names
        exactly one: for a reply that says "switching to ..." but sent no action. The words of the
        request are not looked at for a switch word (asking to "test" or "try" a model is a request
        too); the companion's own promise is the check. Returns the model's name as a request for
        `change_appearance`, or None."""
        if not _PROMISES_A_CHANGE.search(reply or ""):
            return None
        template = _model_the_user_named(
            user_text, available_custom_templates(self._settings.deploy_dir)
        )
        return _model_title(template) if template else None

    async def change_appearance(self, request: str) -> str:
        """The real `change_appearance` tool handler (replaces router.py's
        stub): reply immediately, do the actual synthesis+compile in the
        background, cancelling any in-flight autonomous build first (user
        intent always wins). An imported look is locked: see look_locked()."""
        if _wants_rebuild(
            request
        ) and self.current_look_spec().base_template.startswith(_CUSTOM_PREFIX):
            cancel_running_build()
            self._schedule_background(
                self.generate_from_full_spec(
                    self.current_look_spec(), source="user"
                )
            )
            return "Rebuilding my look. Give me a minute."
        if self.look_policy() == LOOK_ACCESSORIES and _wants_unlock(request):
            self._store.set_agent_state(_POLICY_KEY, None)
            self._store.add_memory_note(
                "The user said I may change my look again."
            )
            return "Okay, I'm free to change my look again."
        # (the companion's own request for the change, "sci fi soldier", has no "change" in it)
        named = _named_model(
            request,
            available_custom_templates(self._settings.deploy_dir),
            needs_switch_word=False,
        )
        if named is not None and self.look_policy() == LOOK_ACCESSORIES:
            return _ACCESSORIES_REPLY
        if named is not None and self.look_policy() != LOOK_LOCKED:
            # A named installed model is a direct request, not a redesign: it is made even
            # while an imported look is kept.
            current = self.current_look_spec()
            switched = current.model_copy(update={"base_template": named})
            try:
                validate_against_catalogs(switched, self._settings.deploy_dir)
            except CatalogError:
                logger.info(
                    "cannot switch to %s with the current wardrobe; asking the designer",
                    named,
                )
            else:
                cancel_running_build()
                self._schedule_background(
                    self.generate_from_full_spec(switched, source="user")
                )
                name = named.removeprefix(_CUSTOM_PREFIX).replace("_", " ")
                if (
                    named == current.base_template
                ):  # (the model's files may have changed under it)
                    return f"I'm already wearing the {name} model, so I'm building it again. Give me a minute."
                return f"Switching to {name}. Give me a minute to change."
        if self.look_locked():
            if _wants_unlock(request):
                return await self.unlock_appearance()
            if self.look_policy() == LOOK_LOCKED:
                return _KEPT_REPLY
            if _wants_generated(request):
                return await self._back_to_generated()
            return _LOCKED_REPLY
        cancel_running_build()
        self._schedule_background(self._run_trigger_a(request))
        return "I like that idea. Let me put something together..."

    def _record_unmet(self, request: str, missing: str) -> None:
        """The catalogs could not express (all of) a request. Surfaced as an
        event and a memory note so the companion knows what it wanted and a
        later version (docs/ADR_GENERATED_BODIES.md) has real requests to
        design against; nothing here changes how the look is built."""
        emit("appearance.unmet", {"request": request, "missing": missing})
        logger.info(
            "appearance request not fully expressible with the catalogs: %s (%s)",
            request,
            missing,
        )
        self._store.add_memory_note(
            f"Couldn't fully do an appearance request ({request!r}): {missing}"
        )

    async def _run_trigger_a(self, request: str) -> CompileResult | None:
        current = self.current_look_spec()
        await self._progress("designing", "user", request=request)
        delta = await self._synthesize_delta(current, trigger_context=request)
        if delta is None:
            # No spoken follow-up (the caller already replied with "let me
            # put something together"); the failed stage is what tells the
            # user, via the overlay's status pill.
            logger.info(
                "Trigger A: could not synthesize a valid delta for request=%r",
                request,
            )
            if isinstance(self._last_error, CatalogError):
                # The model reached for an option that does not exist.
                self._record_unmet(request, str(self._last_error))
                error = "I don't have the parts to build that yet"
            else:
                error = "couldn't come up with a valid design"
            await self._progress("failed", "user", error=error)
            return None
        if self._unmet:
            self._record_unmet(request, self._unmet)

        merged = merge_delta(current, delta)
        if merged == current:
            # The design came back identical to what is already worn; a
            # rebuild would publish a new version that looks exactly the same.
            logger.info(
                "Trigger A: design for request=%r matches the current look, not rebuilding",
                request,
            )
            await self._progress("unchanged", "user", request=request)
            return None
        await self._progress("building", "user", summary=look_summary(merged))
        try:
            result = await compile_and_publish(
                self._settings, merged, is_user_present=lambda: True
            )
        except Exception as exc:
            # This runs as a detached background task (see
            # change_appearance()) -- an uncaught exception here would
            # otherwise only surface via asyncio's default handler.
            logger.exception(
                "Trigger A: compile_and_publish failed for request=%r", request
            )
            await self._progress("failed", "user", error=str(exc)[:200])
            return None
        await self._finish(result, "user")
        if result.outcome == "published":
            self._stamp_redesign_metadata(current, merged)
            self._store.add_memory_note(
                f"Changed appearance at the user's request: {look_summary(merged)}."
            )
        return result

    async def generate_from_full_spec(
        self, look_spec: LookSpec, *, source: str = "api"
    ) -> CompileResult | None:
        """Backs `POST /appearance/generate`: the caller already
        supplied a complete `LookSpec` directly (no delta-synthesis LLM call
        needed at all, unlike Trigger A's free-text `change_appearance()`).
        Catalog validation is the REST endpoint's own job (so a bad spec
        gets a synchronous 422 instead of a silent background failure);
        this assumes it already passed. Treated as always-present/immediate-
        reveal, same as Trigger A -- a direct API call implies an operator
        is watching for the result."""
        current = self.current_look_spec()
        await self._progress(
            "building", source, summary=look_summary(look_spec)
        )
        try:
            result = await compile_and_publish(
                self._settings, look_spec, is_user_present=lambda: True
            )
        except Exception as exc:
            logger.exception(
                "generate_from_full_spec: compile_and_publish failed"
            )
            await self._progress("failed", source, error=str(exc)[:200])
            return None
        await self._finish(result, source)
        if result.outcome == "published":
            self._stamp_redesign_metadata(current, look_spec)
            self._store.add_memory_note(
                f"Appearance set directly via the API: {look_summary(look_spec)}."
                if source == "api"
                else f"Changed appearance at the user's request: {look_summary(look_spec)}."
            )
        return result

    def schedule_generate_from_full_spec(self, look_spec: LookSpec) -> None:
        """Fire-and-forget entry point for `POST /appearance/generate`,
        which returns `202 Accepted` before the compile finishes -- same
        background-task bookkeeping as `change_appearance()`, exposed
        publicly since the REST layer has no business reaching into
        `_background_tasks` itself."""
        self._schedule_background(self.generate_from_full_spec(look_spec))

    async def apply_look(
        self, look_spec: LookSpec, *, source: str = "personality"
    ) -> bool:
        """Make `look_spec` the current look (a personality load, ADR_PERSONALITY_PROFILES 2.4
        step 3). A kept `.glb` that was built from the same spec is a pointer rewrite; anything
        else is built and published as a new version. True when the look is now current.
        Never raises: the caller decides what a failure means."""
        current = self.current_look_spec()
        if current == look_spec:
            return True
        manifest = load_manifest(self._settings.deploy_dir)
        for entry in reversed(manifest.versions if manifest else []):
            if (
                manifest is not None
                and entry.status == "ok"
                and (self._settings.current_dir / entry.glb_filename).is_file()
                and LookSpec.model_validate(entry.look_spec) == look_spec
            ):
                save_manifest(
                    self._settings.deploy_dir,
                    revert_to_version(manifest, entry.version),
                )
                self._refresh_lock()
                self._stamp_redesign_metadata(current, look_spec)
                await self._progress("done", source, version=entry.version)
                return True
        await self._progress(
            "building", source, summary=look_summary(look_spec)
        )
        try:
            result = await compile_and_publish(
                self._settings, look_spec, is_user_present=lambda: True
            )
        except Exception as exc:
            logger.exception("apply_look: compile_and_publish failed")
            await self._progress("failed", source, error=str(exc)[:200])
            return False
        await self._finish(result, source)
        if result.outcome != "published":
            return False
        self._stamp_redesign_metadata(current, look_spec)
        return True

    # --- Trigger A: revert --------------------------------------------------

    async def revert_appearance(self, request: str = "") -> str:
        """The real `revert_appearance` tool handler. Without a version in the
        request it steps back one version; "go back to version 12" goes to that
        one. A look whose file is still kept is a manifest pointer rewrite;
        an older one is rebuilt from the LookSpec the manifest keeps for every
        version (published as a new version, so numbers never go backwards)."""
        manifest = load_manifest(self._settings.deploy_dir)
        requested = _requested_version(request)
        if requested is not None:
            return await self._restore_version(manifest, requested)

        if manifest is None or manifest.current_version <= 1:
            return "There's no previous look for me to revert to yet."

        target_version = manifest.current_version - 1
        target_entry = manifest.get_version(target_version)
        if (
            target_entry is None
            or not (
                self._settings.current_dir / target_entry.glb_filename
            ).is_file()
        ):
            return "I can't revert that far back -- that look isn't kept around anymore."

        reverted = revert_to_version(manifest, target_version)
        save_manifest(self._settings.deploy_dir, reverted)
        self._refresh_lock()
        self._store.set_agent_state(
            "last_redesign_timestamp", str(self._clock())
        )
        await self._progress(
            "done", "user", version=target_version
        )  # the overlay hot-reloads on "done"
        return f"Done -- back to how I looked before: {look_summary(LookSpec.model_validate(target_entry.look_spec))}."

    async def _restore_version(
        self, manifest: AssetManifest | None, version: int
    ) -> str:
        entry = manifest.get_version(version) if manifest is not None else None
        if manifest is None or entry is None:
            return f"I don't have a look numbered {version}."
        if manifest.current_version == version:
            return f"I already look like version {version}."
        spec = LookSpec.model_validate(entry.look_spec)
        if (self._settings.current_dir / entry.glb_filename).is_file():
            save_manifest(
                self._settings.deploy_dir, revert_to_version(manifest, version)
            )
            self._refresh_lock()
            self._store.set_agent_state(
                "last_redesign_timestamp", str(self._clock())
            )
            await self._progress(
                "done", "user", version=version
            )  # the overlay hot-reloads on "done"
            return f"Done -- back to version {version}: {look_summary(spec)}."
        cancel_running_build()
        self._schedule_background(self._rebuild_version(version, spec))
        return f"Version {version} isn't kept around, but I remember how it went. Let me put it back together..."

    async def _rebuild_version(
        self, version: int, spec: LookSpec
    ) -> CompileResult | None:
        current = self.current_look_spec()
        await self._progress("building", "user", summary=look_summary(spec))
        try:
            result = await compile_and_publish(
                self._settings, spec, is_user_present=lambda: True
            )
        except Exception as exc:
            logger.exception("rebuilding look version %d failed", version)
            await self._progress("failed", "user", error=str(exc)[:200])
            return None
        await self._finish(result, "user")
        if result.outcome == "published":
            self._stamp_redesign_metadata(current, spec)
            self._store.add_memory_note(
                f"Went back to the look of version {version}: {look_summary(spec)}."
            )
        return result

    # --- Trigger B: autonomous evolution ------------------------------------

    async def trigger_b_on_eligible(self) -> None:
        """The real `on_eligible` callback for
        `reflect.maybe_trigger_autonomous_redesign()`."""
        if self.look_locked():
            logger.info(
                "Trigger B: the look is locked to an imported model, not redesigning"
            )
            return
        current = self.current_look_spec()
        traits = self._store.get_traits()
        mood = self._store.get_mood()
        allow_base_template = base_template_change_allowed(
            self._store, traits.get("openness", 50.0)
        )

        bias_lines = trigger_b_bias_lines(traits, mood)
        base_clause = (
            _BASE_TEMPLATE_ALLOWED_CLAUSE
            if allow_base_template
            else _BASE_TEMPLATE_FORBIDDEN_CLAUSE
        )
        budget_block = _AUTONOMOUS_BUDGET_BLOCK.format(
            base_template_clause=base_clause
        )
        if bias_lines:
            budget_block = "\n".join(bias_lines) + "\n" + budget_block

        await self._progress("designing", "autonomous")
        delta = await self._synthesize_delta(
            current,
            trigger_context="An autonomous personality-driven reflection cycle.",
            budget_block=budget_block,
            allow_base_template_change=allow_base_template,
        )
        if delta is None:
            logger.info(
                "Trigger B: could not synthesize a valid delta this cycle"
            )
            await self._progress(
                "failed",
                "autonomous",
                error="couldn't come up with a valid design",
            )
            return

        merged = merge_delta(current, delta)
        await self._progress(
            "building", "autonomous", summary=look_summary(merged)
        )
        try:
            result = await compile_and_publish(
                self._settings, merged, is_user_present=self._is_user_active
            )
        except Exception as exc:
            # Called directly from reflect.maybe_trigger_autonomous_redesign()
            # -- an uncaught exception here would propagate into the
            # reflection loop itself, not just this one cycle.
            logger.exception("Trigger B: compile_and_publish failed")
            await self._progress("failed", "autonomous", error=str(exc)[:200])
            return

        await self._finish(result, "autonomous")
        if result.outcome == "published":
            self._stamp_redesign_metadata(current, merged)
            self._store.add_memory_note(
                f"Autonomously changed appearance during a reflection cycle: {look_summary(merged)}."
            )
        elif result.outcome == "staged":
            # last_redesign_timestamp is deliberately NOT stamped here --
            # it's stamped at reveal time, not at staging time, so the
            # cooldown can't quietly complete during a long Away period
            # without the change ever actually being revealed.
            self._store.set_agent_state("staged_version", str(result.version))

    # --- presence-transition reveal hook ------------------------------------

    async def on_presence_transition(
        self, old_state: PresenceState, new_state: PresenceState
    ) -> None:
        """Wired as `DesktopPresenceBridge`'s `on_transition` callback.
        Reveals a staged build exactly on an Away|Idle -> Active edge, never
        on boot (boot reconciliation is a separate method below)."""
        if (
            new_state != PresenceState.ACTIVE
            or old_state == PresenceState.ACTIVE
        ):
            return

        staged_raw = self._store.get_agent_state("staged_version")
        if staged_raw is None:
            return

        version = int(staged_raw)
        current = self.current_look_spec()
        try:
            result = reveal_staged(self._settings, version)
        except Exception:
            # Must never crash the caller -- this runs inside a
            # DesktopPresenceBridge watcher task, and an uncaught
            # exception here would take that whole task down.
            # The staged file can legitimately go missing between boot
            # reconciliation and an observed transition (e.g. manual
            # cleanup mid-session); clear the stale pointer and move on.
            logger.exception(
                "failed to reveal staged version %s on presence transition; clearing it",
                version,
            )
            self._store.set_agent_state("staged_version", None)
            return

        self._store.set_agent_state("staged_version", None)
        revealed_entry = (
            result.manifest.get_version(version)
            if result.manifest is not None
            else None
        )
        if revealed_entry is not None:
            new_look = LookSpec.model_validate(revealed_entry.look_spec)
            self._refresh_lock()
            self._stamp_redesign_metadata(current, new_look)
            self._store.add_memory_note(
                f"Revealed an appearance change that was staged while away: {look_summary(new_look)}."
            )
            self._schedule_background(
                ensure_thumbnails(self._settings, result.manifest)
            )

    def reconcile_staged_on_boot(self) -> None:
        """Boot-time crash reconciliation: if `staged_version` is set but
        the file is gone (e.g. the daemon crashed mid-build, or scratch
        was cleaned by hand),
        clear it. Otherwise leave it exactly as-is and wait for a real
        presence transition -- never reveal on boot."""
        staged_raw = self._store.get_agent_state("staged_version")
        if staged_raw is None:
            return
        glb_path = self._settings.staged_dir / f"look-v{staged_raw}.glb"
        if not glb_path.is_file():
            logger.warning(
                "agent_state.staged_version=%s but %s is missing; clearing",
                staged_raw,
                glb_path,
            )
            self._store.set_agent_state("staged_version", None)

    # --- asset-swap-failure rollback ----------------------------------------

    def handle_asset_swap_failure(self, failed_version: int) -> None:
        """On `asset_swap_result: {ok: false}`, mark the version corrupted and
        roll the manifest pointer back one. If there's no earlier version
        to fall back to (a fresh install's very first build failing), marks
        it corrupted and logs critical without crashing -- there's no
        "version 0 / no avatar" sentinel in the manifest schema to fall
        back to instead."""
        manifest = load_manifest(self._settings.deploy_dir)
        if manifest is None:
            logger.critical(
                "asset_swap_result ok:false for version %s but no manifest exists",
                failed_version,
            )
            return
        manifest = mark_version_status(manifest, failed_version, "corrupted")
        if failed_version <= 1:
            logger.critical(
                "version %s failed to swap and there is no earlier version to roll back to "
                "(fresh-install first build) -- leaving current_version pointed at the "
                "corrupted asset rather than crashing",
                failed_version,
            )
            save_manifest(self._settings.deploy_dir, manifest)
            return
        manifest = revert_to_version(manifest, failed_version - 1)
        save_manifest(self._settings.deploy_dir, manifest)
