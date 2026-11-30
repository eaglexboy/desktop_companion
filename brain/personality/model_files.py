"""The model that travels with an exported personality (docs/ADR_PERSONALITY_PROFILES.md, "Export and
import"): the base body its look names, with the files beside it that describe it (face, rig,
capabilities, settings, credits) and, for a body converted from another rig, the copies of the
animation packs refitted to it. Nothing else: no other model, no outfits or accessories, and not the
shared animation packs, which are for the importer to have.

Only that body's files are ever installed from an import: a file under any other name is refused,
and a model already installed is left exactly as it is (refitted copies it lacks are added when the
file's model is the same one). A model or pack whose recorded licence forbids passing it on is named
in the export but left out. `.blend` files are not carried: a Blender file can hold scripts, and this
one may come from someone else.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from blender.animation_library import is_retargeted
from brain.appearance.bundle import safe_member
from brain.appearance.manifest import atomic_write
from brain.appearance.spec import LookSpec

CUSTOM_PREFIX = "custom:"
SHARED_PACKS = "assets/animation_library"
REFITTED = "assets/animation_library_body"  # <this>/<model name>/<pack>.glb
# What may sit beside a model, named after it (".hold" is this install's state, so not here).
SIDECARS = (
    ".caps.json",
    ".config.json",
    ".credits.json",
    ".face.json",
    ".pose.json",
    ".rig.json",
)
_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,79}$")
_FORBIDS = ("personal use", "do not share", "no redistribution")


@dataclass
class ModelFiles:
    files: dict[str, Path] = field(default_factory=dict)  # rel path -> file
    notes: list[str] = field(default_factory=list)  # what to tell the owner


def _model_of(spec: LookSpec) -> tuple[str, str] | None:
    """(the folder under the deploy directory, the name) of the look's body."""
    template = spec.base_template
    name = template.removeprefix(CUSTOM_PREFIX)
    if not _NAME.match(name):
        return None
    kind = (
        "custom_templates"
        if template.startswith(CUSTOM_PREFIX)
        else "base_templates"
    )
    return f"assets/{kind}", name


def model_path(spec: LookSpec) -> str | None:
    """Where the look's model file is, under the deploy directory."""
    found = _model_of(spec)
    return None if found is None else f"{found[0]}/{found[1]}.glb"


def _credits(data: bytes) -> tuple[bool, str]:
    """(may the files be passed on, the licence as recorded)."""
    try:
        doc = json.loads(data)
        licence = str(doc.get("license") or "")
        said = " ".join([licence, *map(str, doc.get("notes") or [])]).lower()
    except (ValueError, AttributeError, TypeError):
        return False, "unreadable"
    return not any(word in said for word in _FORBIDS), licence


def gather(deploy_dir: Path, spec: LookSpec) -> ModelFiles:
    """The files to send for this look's body, and what the owner should know about them."""
    out = ModelFiles()
    found = _model_of(spec)
    if found is None:
        return out
    folder, name = deploy_dir / found[0], found[1]
    label = f"the model “{name.replace('_', ' ')}”"
    model = folder / f"{name}.glb"
    if not model.is_file():
        if (folder / f"{name}.blend").is_file():
            out.notes.append(f"{label} is a .blend file, which is not carried")
        return out  # made by the program itself: there is nothing to send
    credits = folder / f"{name}.credits.json"
    if credits.is_file():
        allowed, licence = _credits(credits.read_bytes())
        if not allowed:
            out.notes.append(
                f"{label} is not included: its licence ({licence}) does not allow passing it on"
            )
            return out
    else:
        out.notes.append(
            f"{label} has no licence recorded: check you may share it"
        )
    paths = [model, *(folder / (name + s) for s in SIDECARS)]
    if is_retargeted(model):
        paths += _refitted(deploy_dir, name, out.notes)
    for path in paths:
        if path.is_file():
            out.files[path.relative_to(deploy_dir).as_posix()] = path
    return out


def _refitted(deploy_dir: Path, name: str, notes: list[str]) -> list[Path]:
    """The animation packs refitted to a converted body that may be passed on. A copy is under
    its pack's licence, which is recorded beside the shared pack."""
    found: list[Path] = []
    unrecorded: list[str] = []
    for copy in sorted((deploy_dir / REFITTED / name).glob("*.glb")):
        credits = deploy_dir / SHARED_PACKS / f"{copy.stem}.credits.json"
        if not credits.is_file():
            unrecorded.append(copy.stem)
        else:
            allowed, licence = _credits(credits.read_bytes())
            if not allowed:
                notes.append(
                    f"the animations “{copy.stem}” are not included: their licence ({licence}) "
                    "does not allow passing them on"
                )
                continue
        found.append(copy)
    if unrecorded:
        notes.append(
            f"the animations {', '.join(unrecorded)} have no licence recorded: check you may share them"
        )
    return found


def belongs(rel: str, spec: LookSpec) -> bool:
    """Whether an import may install a file under this name for this look."""
    found = _model_of(spec)
    if found is None or safe_member(rel) is not None:
        return False
    folder, _, last = rel.rpartition("/")
    if folder == f"{REFITTED}/{found[1]}":
        pack = last.removesuffix(".glb")
        return pack != last and bool(_NAME.match(pack))
    return folder == found[0] and last in {
        found[1] + s for s in (".glb", *SIDECARS)
    }


@dataclass
class InstallReport:
    added: list[Path] = field(default_factory=list)
    kept: str = ""  # the name of a model that is installed and differs


def install(
    deploy_dir: Path, spec: LookSpec, files: dict[str, bytes]
) -> InstallReport:
    """Put the model in place if it is not installed. One that is stays exactly as it is, so a
    model is never a mix of this machine's files and the sender's; if it is the very same model,
    the refitted animations it lacks are added.
    """
    report = InstallReport()
    model = model_path(spec)
    if model is None or model not in files:
        return report
    here = deploy_dir / model
    if here.is_file() or here.with_suffix(".blend").is_file():
        if not here.is_file() or here.read_bytes() != files[model]:
            report.kept = here.stem
            return report
        files = {r: d for r, d in files.items() if r.startswith(f"{REFITTED}/")}
    # the model last: it is what makes it show
    for rel in sorted(files, key=lambda r: r == model):
        dest = deploy_dir / rel
        if dest.exists() or not belongs(rel, spec):
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(dest, files[rel])
        report.added.append(dest)
    return report
