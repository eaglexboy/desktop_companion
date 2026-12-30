"""The animations of a body converted from another rig (docs/ADR_PERSONALITY_PROFILES.md, "Export and
import"). Such a body plays only the copies of the animation packs refitted to it
(`assets/animation_library_body/<name>/`). An export brings the copies it has; this says which of the
installed packs have no copy yet and makes them, which needs Blender.
"""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from typing import Any

from blender import pack_profiles
from blender.animation_library import (
    REQUIRED_BONES,
    is_retargeted,
    library_contents,
    library_folder,
    wanted_clips,
)
from brain.appearance import models
from brain.appearance.blender_locate import find_blender
from brain.appearance.spec import LookSpec
from brain.personality.model_files import CUSTOM_PREFIX, SHARED_PACKS

logger = logging.getLogger(__name__)


def _fits(pack: Path) -> bool:
    """Whether the pack has clips that can be refitted to a converted body."""
    try:
        joints, clips = library_contents(pack)
    except (OSError, ValueError):
        return False
    return REQUIRED_BONES <= joints and bool(wanted_clips(clips))


def animation_status(deploy_dir: Path, spec: LookSpec) -> dict[str, Any] | None:
    """{ready: packs refitted to the body, missing: installed packs that could be, blender:
    whether they can be made here}. None if the body is not a converted one installed here.
    """
    if not spec.base_template.startswith(CUSTOM_PREFIX):
        return None
    name = spec.base_template.removeprefix(CUSTOM_PREFIX)
    model = deploy_dir / "assets" / "custom_templates" / f"{name}.glb"
    if not model.is_file() or not is_retargeted(model):
        return None
    pack_profiles.configure(deploy_dir)  # they say which clips are wanted
    ready = sorted(
        p.stem for p in library_folder(deploy_dir, model).glob("*.glb")
    )
    missing = [
        p.stem
        for p in sorted((deploy_dir / SHARED_PACKS).glob("*.glb"))
        if p.stem not in ready and _fits(p)
    ]
    return {
        "ready": ready,
        "missing": missing,
        "blender": find_blender("blender") is not None,
    }


def make_animations(
    deploy_dir: Path, name: str, packs: list[str]
) -> tuple[list[str], str]:
    """Refit `packs` to the installed body `name`, one after the other (slow: Blender runs for
    each). Returns (the packs made, why the others were not or ""). Never raises: it runs in
    the background."""
    made: list[str] = []
    failed: list[str] = []
    model = deploy_dir / "assets" / "custom_templates" / f"{name}.glb"
    for pack in packs:
        copy = library_folder(deploy_dir, model) / f"{pack}.glb"
        try:
            if models.retarget_library_onto(
                deploy_dir, name, deploy_dir / SHARED_PACKS / f"{pack}.glb"
            ):
                made.append(pack)
        # the model tools end a command with SystemExit
        except (
            SystemExit,
            OSError,
            ValueError,
            subprocess.SubprocessError,
        ) as exc:
            logger.warning("refitting %s to %s failed: %s", pack, name, exc)
            copy.unlink(missing_ok=True)  # half a file would pass for done
            last = str(exc).strip().splitlines()
            failed.append(
                f"{pack} ({last[-1][:200] if last else type(exc).__name__})"
            )
    return made, f"could not make {'; '.join(failed)}" if failed else ""
