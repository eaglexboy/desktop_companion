"""The LookSpec schema: a constrained, parametric description of how the
agent wants to look. This is deliberately NOT "let the LLM write bpy code" —
arbitrary LLM-authored Blender Python is a code-execution risk worth its own
sandboxing pass. Instead, the LLM (or the user) picks from known catalogs
here; blender/generator.py is the only thing that actually touches bpy, and
it only ever builds what these enums allow.

The LookSpec JSON Schema is deliberately closed and parametric:
base_template, proportions, a 4-color palette, surface_material, wardrobe,
and 8 named accessory sockets -- no free-form body description.

Catalog-driven validation (`validate_against_catalogs`) lets this module
reject an invalid base_template/wardrobe/accessory choice *without invoking
Blender* at all. It deliberately does NOT check proportion support or
template/socket compatibility -- unsupported proportions/sockets are
harmless no-ops for whichever template ignores them, not validation errors.
"""

from __future__ import annotations

import json
import random
import re
from pathlib import Path
from typing import Literal, cast

from pydantic import BaseModel, ConfigDict, Field

_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")

SurfaceMaterial = Literal[
    "matte", "metallic", "glossy", "glass", "emissive_circuit"
]
Footwear = Literal["none", "sneakers", "boots", "sandals"]

_SOCKET_NAMES: tuple[str, ...] = (
    "socket_head_top",
    "socket_eyes",
    "socket_neck",
    "socket_chest",
    "socket_waist",
    "socket_hand_R",
    "socket_hand_L",
    "socket_orbit",
)

CATALOGS_SEED_DIR = Path(__file__).resolve().parent / "catalogs_seed"


class _Strict(BaseModel):
    """additionalProperties: false at every level of the schema -- an
    unknown field is a loud error, not a silent drop."""

    model_config = ConfigDict(extra="forbid")


class ProportionsSpec(_Strict):
    muscularity: float = Field(default=0.5, ge=0.0, le=1.0)
    femininity: float = Field(default=0.5, ge=0.0, le=1.0)
    height: float = Field(default=1.0, ge=0.5, le=1.5)
    build: float = Field(default=1.0, ge=0.5, le=1.5)


class PaletteSpec(_Strict):
    primary: str = Field(pattern=_HEX_COLOR_RE)
    secondary: str = Field(pattern=_HEX_COLOR_RE)
    accent: str = Field(pattern=_HEX_COLOR_RE)
    emissive: str = Field(pattern=_HEX_COLOR_RE)
    # Tints the hair a body's own model has (eyebrows, eyelashes). White leaves it as
    # modelled, so a look made before this existed is unchanged.
    hair: str = Field(default="#ffffff", pattern=_HEX_COLOR_RE)
    # The same for a hair or beard that is added to the body as a model of its own.
    hairstyle: str = Field(default="#ffffff", pattern=_HEX_COLOR_RE)


class WardrobeSpec(_Strict):
    # A procedural garment from the wardrobe catalog, or an outfit model installed for
    # the body (brain/appearance/models.py); validate_against_catalogs checks which.
    outfit: str = "none"
    footwear: Footwear = "none"


class AccessoriesSpec(_Strict):
    socket_head_top: str | None = None
    socket_eyes: str | None = None
    socket_neck: str | None = None
    socket_chest: str | None = None
    socket_waist: str | None = None
    socket_hand_R: str | None = None
    socket_hand_L: str | None = None
    socket_orbit: str | None = None

    def items(self) -> list[tuple[str, str | None]]:
        return [(name, getattr(self, name)) for name in _SOCKET_NAMES]


class LookSpec(_Strict):
    base_template: str
    has_face: bool
    seed: int = 42
    proportions: ProportionsSpec = Field(default_factory=ProportionsSpec)
    palette: PaletteSpec
    surface_material: SurfaceMaterial = "matte"
    wardrobe: WardrobeSpec
    accessories: AccessoriesSpec = Field(default_factory=AccessoriesSpec)


# Reserved for model-written body scripts (docs/ADR_GENERATED_BODIES.md, V2+).
GENERATED_PREFIX = "generated:"


class CatalogError(ValueError):
    """Raised when a LookSpec references a base_template/wardrobe/accessory
    value that no catalog or on-disk custom template declares."""


def load_templates_catalog(catalogs_dir: Path) -> dict:
    path = catalogs_dir / "templates_catalog.json"
    if not path.is_file():
        path = CATALOGS_SEED_DIR / "templates_catalog.json"
    return json.loads(path.read_text(encoding="utf-8"))


def load_wardrobe_catalog(catalogs_dir: Path) -> dict:
    path = catalogs_dir / "wardrobe_catalog.json"
    if not path.is_file():
        path = CATALOGS_SEED_DIR / "wardrobe_catalog.json"
    return json.loads(path.read_text(encoding="utf-8"))


def ensure_catalogs_seeded(deploy_dir: Path) -> Path:
    """Copies the repo-committed seed catalogs into <deploy_dir>/assets/catalogs/
    the first time they're needed, so a fresh install works even before the
    install script runs. A no-op if the catalogs are already there -- never
    overwrites a deployment's own (possibly hand-edited) catalog files."""
    catalogs_dir = deploy_dir / "assets" / "catalogs"
    catalogs_dir.mkdir(parents=True, exist_ok=True)
    for name in ("templates_catalog.json", "wardrobe_catalog.json"):
        dest = catalogs_dir / name
        if not dest.is_file():
            dest.write_text(
                (CATALOGS_SEED_DIR / name).read_text(encoding="utf-8")
            )
    return catalogs_dir


def _custom_template_exists(deploy_dir: Path, name: str) -> bool:
    custom_dir = deploy_dir / "assets" / "custom_templates"
    return any(
        (custom_dir / f"{name}{ext}").is_file() for ext in (".glb", ".blend")
    )


def hold_path(deploy_dir: Path, name: str) -> Path:
    """The marker that holds the installed model `name` back (see `hold_reason`)."""
    return deploy_dir / "assets" / "custom_templates" / f"{name}.hold"


def hold_reason(deploy_dir: Path, name: str) -> str | None:
    """Why the installed model `name` is held back, or None if it is not. A held
    model stays installed but is neither offered to the designer nor accepted for a
    look (say, until its licence is checked); `models release` frees it."""
    path = hold_path(deploy_dir, name)
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8").strip() or "held"


def available_custom_templates(deploy_dir: Path) -> list[str]:
    """`custom:<name>` ids for every model file the user has dropped under
    `<deploy_dir>/assets/custom_templates/` -- offered to the designer
    alongside the catalog templates. Models that are held back are left out."""
    custom_dir = deploy_dir / "assets" / "custom_templates"
    if not custom_dir.is_dir():
        return []
    names = {
        p.stem for p in custom_dir.iterdir() if p.suffix in (".glb", ".blend")
    }
    return [
        f"custom:{name}"
        for name in sorted(names)
        if hold_reason(deploy_dir, name) is None
    ]


def validate_against_catalogs(look_spec: LookSpec, deploy_dir: Path) -> None:
    """Rejects a base_template/wardrobe/accessory value that no catalog (or,
    for Tier 1, no on-disk custom template file) declares -- entirely
    without invoking Blender. Does not check proportion support or
    template/socket compatibility; see this module's docstring."""
    templates = load_templates_catalog(deploy_dir / "assets" / "catalogs")[
        "templates"
    ]
    wardrobe_catalog = load_wardrobe_catalog(deploy_dir / "assets" / "catalogs")

    base_template = look_spec.base_template
    if base_template.startswith(GENERATED_PREFIX):
        raise CatalogError(
            f"base_template {base_template!r} uses the reserved {GENERATED_PREFIX!r} prefix, "
            "which is not available yet"
        )
    if base_template.startswith("custom:"):
        custom_name = base_template[len("custom:") :]
        held = hold_reason(deploy_dir, custom_name)
        if held is not None:
            raise CatalogError(
                f"custom base_template {base_template!r} is held back ({held}); "
                f"release it with: python -m brain.appearance.models release {base_template}"
            )
        if not _custom_template_exists(deploy_dir, custom_name):
            raise CatalogError(
                f"custom base_template {base_template!r} has no file under "
                f"{deploy_dir / 'assets' / 'custom_templates'} (expected {custom_name}.glb or .blend)"
            )
    elif base_template not in templates:
        raise CatalogError(
            f"base_template {base_template!r} is not in templates_catalog.json: {sorted(templates)}"
        )

    # What this body can actually wear: the catalog plus accessory models on
    # disk, minus sockets its rig lacks (brain/appearance/models.py).
    from brain.appearance.models import effective_wardrobe_catalog

    effective = effective_wardrobe_catalog(deploy_dir, base_template)
    # A generic garment on an installed body is harmless (the generator says it was not
    # layered, as before); an id that is neither a catalog garment nor a model made for
    # this body is a mistake.
    for field, key, value in (
        ("outfit", "outfits", look_spec.wardrobe.outfit),
        ("footwear", "footwear", look_spec.wardrobe.footwear),
    ):
        if value not in effective[key] and value not in wardrobe_catalog[key]:
            raise CatalogError(
                f"wardrobe.{field} {value!r} is not available for {base_template!r}; options: {effective[key]}"
            )
    wearable = effective["accessories"]
    for socket_name, item in look_spec.accessories.items():
        if item is None:
            continue
        allowed = wearable.get(socket_name, [])
        if item not in allowed:
            raise CatalogError(
                f"accessories.{socket_name} {item!r} is not available for {base_template!r}; "
                f"options for {socket_name} on this body: {allowed or 'none'}"
            )


def fit_to_body(
    look_spec: LookSpec, base_template: str, deploy_dir: Path
) -> tuple[LookSpec, list[str]]:
    """`look_spec` on another body: (the look, what had to be taken off it). Whatever
    validate_against_catalogs would refuse there is removed. `has_face` becomes an installed
    body's own; a built-in body that has a face gets it, and one that does not keeps what
    the look asked for. Colors, material, seed and proportions are kept."""
    from brain.appearance.models import (
        _model_file,
        body_profile,
        effective_wardrobe_catalog,
        model_has_face,
    )

    catalogs = deploy_dir / "assets" / "catalogs"
    effective = effective_wardrobe_catalog(deploy_dir, base_template)
    wardrobe_catalog = load_wardrobe_catalog(catalogs)
    removed: list[str] = []
    wardrobe: dict[str, str] = {}
    for field, key in (("outfit", "outfits"), ("footwear", "footwear")):
        value = getattr(look_spec.wardrobe, field)
        if value not in effective[key] and value not in wardrobe_catalog[key]:
            removed.append(value.replace("_", " "))
            value = "none"
        wardrobe[field] = value
    accessories: dict[str, str | None] = {}
    for socket, item in look_spec.accessories.items():
        if item is not None and item not in effective["accessories"].get(
            socket, []
        ):
            removed.append(item.replace("_", " "))
            item = None
        accessories[socket] = item
    model = _model_file(deploy_dir, base_template)
    templates = load_templates_catalog(catalogs)["templates"]
    if model is None:
        has_face = look_spec.has_face or bool(
            templates.get(base_template, {}).get("has_face", False)
        )
    else:
        profile = body_profile(deploy_dir, base_template, templates)
        has_face = model_has_face(model, profile.capabilities)
    fitted = look_spec.model_copy(
        update={
            "base_template": base_template,
            "has_face": has_face,
            "wardrobe": WardrobeSpec.model_validate(wardrobe),
            "accessories": AccessoriesSpec.model_validate(accessories),
        }
    )
    return fitted, removed


def _deep_merge(base: dict, delta: dict) -> dict:
    result = dict(base)
    for key, value in delta.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def merge_delta(current: LookSpec, delta: dict) -> LookSpec:
    """Applies a (possibly partial/nested) delta dict against the active
    LookSpec, used by the delta-synthesis appearance-change flow -- the LLM
    emits only the fields it wants to change, not a full LookSpec."""
    merged = _deep_merge(current.model_dump(mode="json"), delta)
    return LookSpec.model_validate(merged)


def example_look_spec() -> LookSpec:
    """A ready-to-use spec for manual smoke tests -- mirrors examples/sample_look.json."""
    return LookSpec(
        base_template="primitive_blob",
        has_face=True,
        seed=42,
        palette=PaletteSpec(
            primary="#4A90D9",
            secondary="#FFFFFF",
            accent="#F5A623",
            emissive="#7FD1FF",
        ),
        wardrobe=WardrobeSpec(),
    )


def _random_hex_color(rng: random.Random) -> str:
    return f"#{rng.randrange(0x1000000):06X}"


def random_look_spec(
    deploy_dir: Path, rng: random.Random | None = None
) -> LookSpec:
    """A LookSpec built from random, but always catalog-valid, choices -- for a fresh
    install, so there is something to look at and build on before the companion's own
    reflection cycle or the user ever asks for a specific look (docs/ADR_WINDOWS_PORT.md).
    Only picks among the catalog's own built-in templates (never `custom:`/`generated:`,
    which need a model file or capability a fresh install does not have yet)."""
    from brain.appearance.models import effective_wardrobe_catalog

    rng = rng or random.Random()
    templates = load_templates_catalog(deploy_dir / "assets" / "catalogs")[
        "templates"
    ]
    base_template = rng.choice(sorted(templates))
    info = templates[base_template]
    effective = effective_wardrobe_catalog(deploy_dir, base_template)

    outfit_options = sorted(set(effective["outfits"]) | {"none"})
    footwear_options = sorted(set(effective["footwear"]) | {"none"})
    accessories = {}
    for socket in _SOCKET_NAMES:
        options = effective["accessories"].get(socket, [])
        # Leave most sockets empty -- a body wearing every accessory it can is noisier
        # than a believable first look, not a better demonstration of the feature.
        if options and rng.random() < 0.3:
            accessories[socket] = rng.choice(options)

    return LookSpec(
        base_template=base_template,
        has_face=bool(info.get("has_face", False)),
        seed=rng.randrange(1, 2**31),
        proportions=ProportionsSpec(
            muscularity=round(rng.uniform(0.0, 1.0), 2),
            femininity=round(rng.uniform(0.0, 1.0), 2),
            height=round(rng.uniform(0.5, 1.5), 2),
            build=round(rng.uniform(0.5, 1.5), 2),
        ),
        palette=PaletteSpec(
            primary=_random_hex_color(rng),
            secondary=_random_hex_color(rng),
            accent=_random_hex_color(rng),
            emissive=_random_hex_color(rng),
        ),
        surface_material=rng.choice(
            ["matte", "metallic", "glossy", "glass", "emissive_circuit"]
        ),
        wardrobe=WardrobeSpec(
            outfit=rng.choice(outfit_options),
            footwear=cast(Footwear, rng.choice(footwear_options)),
        ),
        accessories=AccessoriesSpec.model_validate(accessories),
    )


def look_summary(look_spec: LookSpec) -> str:
    """Builds the one-line `[Appearance: ...]` system-prompt injection, e.g.
    "[Appearance: standard_humanoid_female, wearing wizard_robe, glasses,
    pointy_hat, palette #1E1E2E/#F38BA8]". Pure LookSpec -> str; prompts.py
    deliberately knows nothing about LookSpec internals (see its own
    docstring), so this lives here instead."""
    parts = [look_spec.base_template]
    if look_spec.wardrobe.outfit != "none":
        parts.append(f"wearing {look_spec.wardrobe.outfit}")
    if look_spec.wardrobe.footwear != "none":
        parts.append(look_spec.wardrobe.footwear)
    accessories = [
        item
        for _socket, item in look_spec.accessories.items()
        if item is not None
    ]
    parts.extend(accessories)
    parts.append(
        f"palette {look_spec.palette.primary}/{look_spec.palette.accent}"
    )
    return f"[Appearance: {', '.join(parts)}]"
