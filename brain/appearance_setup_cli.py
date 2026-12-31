"""Command-line front door for giving a fresh install its first look, for the install
scripts (same pattern as brain/llm_setup_cli.py).

Before this existed, a fresh install had no manifest.json and no built .glb at all --
nothing for the overlay to show -- until the user asked for a look, or the companion's
own reflection cycle got around to it (which needs a real LLM answering real JSON, not
true from the moment the overlay first starts). This builds one random-but-valid
LookSpec (brain.appearance.spec.random_look_spec) and publishes it directly via the
same compile_and_publish() path every other build uses -- `is_user_present=True`, not
staged: staging is for replacing a look that already exists while no one should see
the swap happen; there is no such look yet here, nothing to protect from the change,
and brain/the overlay are not even running yet to reveal a staged one. (A staged build
also needs `agent_state.staged_version` set by its caller, which only Trigger B's own
code does -- calling compile_and_publish() directly, as this does, would otherwise
leave a built-but-unreferenced .glb nothing ever reveals.)

Prints exactly one line of JSON to stdout and exits 0, same convention as
llm_setup_cli.py: a failure is `{"ok": false, "error": "..."}`, never a bare traceback.

Usage:
    python -m brain.appearance_setup_cli build-default --config PATH
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tomllib
from pathlib import Path


def _print(result: dict) -> None:
    print(json.dumps(result))


def _cmd_build_default(args: argparse.Namespace) -> None:
    from brain.appearance.blender_gen import compile_and_publish
    from brain.appearance.manifest import load_manifest
    from brain.appearance.spec import (
        ensure_catalogs_seeded,
        random_look_spec,
        validate_against_catalogs,
    )
    from brain.config import Settings

    path = Path(args.config)
    try:
        settings = Settings.model_validate(
            tomllib.loads(path.read_text(encoding="utf-8"))
        )
    except Exception as exc:  # noqa: BLE001 -- any failure is reported as JSON
        _print({"ok": False, "error": f"could not load {path}: {exc}"})
        return

    settings.ensure_dirs()
    if load_manifest(settings.deploy_dir) is not None:
        _print(
            {"ok": True, "skipped": "a look already exists for this install"}
        )
        return

    ensure_catalogs_seeded(settings.deploy_dir)
    try:
        spec = random_look_spec(settings.deploy_dir)
        validate_against_catalogs(spec, settings.deploy_dir)
        result = asyncio.run(
            compile_and_publish(settings, spec, is_user_present=lambda: True)
        )
    except Exception as exc:  # noqa: BLE001 -- any failure is reported as JSON
        _print({"ok": False, "error": str(exc)[:500]})
        return

    _print(
        {
            "ok": True,
            "base_template": spec.base_template,
            "outcome": result.outcome,
        }
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m brain.appearance_setup_cli"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("build-default")
    p.add_argument("--config", required=True)
    p.set_defaults(func=_cmd_build_default)

    args = parser.parse_args(argv)
    args.func(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
