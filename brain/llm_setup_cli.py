"""Command-line front door onto brain/llm_setup.py, for the install scripts.

The Admin app's first-run page (status_page/app.py's /api/llm-setup/* routes)
already wraps test_local/test_cloud/save_local/save_cloud for a browser. This
module wraps the exact same functions for a script that has no browser and no
running brain/status_page process yet -- install.sh/install.ps1/setup_deskmate.ps1
use it to ask for the local LLM (and, optionally, the router/classifier LLM)
during setup, actually test the candidate before accepting it, and write it
into config.toml -- the same validated, conflict-checked write the web page
does, not a second, divergent implementation of "is this config okay".

Every subcommand prints exactly one line of JSON to stdout and exits 0; a
failure is `{"ok": false, "error": "..."}` on stdout, not a traceback on
stderr, so the calling shell script can just parse JSON either way instead of
branching on exit code.

Usage:
    python -m brain.llm_setup_cli test-local --base-url URL --model NAME [--api-key KEY]
    python -m brain.llm_setup_cli test-cloud --provider-type TYPE --base-url URL --model NAME --api-key KEY
    python -m brain.llm_setup_cli save-local --config PATH --base-url URL --model NAME [--api-key KEY]
    python -m brain.llm_setup_cli save-classifier --config PATH --base-url URL --model NAME
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tomllib
from pathlib import Path

from brain import llm_setup
from brain.config_editor import ConfigEditError, file_hash


def _print(result: dict) -> None:
    print(json.dumps(result))


def _cmd_test_local(args: argparse.Namespace) -> None:
    result = asyncio.run(
        llm_setup.test_local(
            base_url=args.base_url, model=args.model, api_key=args.api_key or ""
        )
    )
    _print(result)


def _cmd_test_cloud(args: argparse.Namespace) -> None:
    result = asyncio.run(
        llm_setup.test_cloud(
            provider_type=args.provider_type,
            base_url=args.base_url,
            model=args.model,
            api_key=args.api_key,
        )
    )
    _print(result)


def _cmd_save_local(args: argparse.Namespace) -> None:
    path = Path(args.config)
    try:
        result = llm_setup.save_local(
            path,
            file_hash(path),
            base_url=args.base_url,
            model=args.model,
            api_key=args.api_key or "",
        )
        _print({"ok": True, **result})
    except ConfigEditError as exc:
        _print({"ok": False, "error": str(exc)})


def _cmd_save_classifier(args: argparse.Namespace) -> None:
    """[llm.routing.classifier] isn't llm_setup.py's concern (that module is
    deliberately narrow: [llm.local] and [llm.cloud.<name>] only, see its own
    docstring), so this writes the two plain, non-secret fields directly --
    same tomlkit round-trip/validate/backup-and-replace pattern as
    config_editor.apply(), just inlined rather than stretching that module's
    per-field lock list to cover a table apply() was never meant to touch."""
    import os
    import shutil
    import tempfile

    import tomlkit
    from pydantic import ValidationError

    from brain.config import Settings
    from brain.config_editor import _problems

    path = Path(args.config)
    text = path.read_text(encoding="utf-8")
    doc = tomlkit.parse(text)
    node = doc
    for part in ("llm", "routing", "classifier"):
        if part not in node:
            node[part] = tomlkit.table()
        node = node[part]
    node["base_url"] = args.base_url
    node["model"] = args.model
    new_text = tomlkit.dumps(doc)
    try:
        new_raw = tomllib.loads(new_text)
        Settings.model_validate(new_raw)
    except tomllib.TOMLDecodeError as exc:
        _print({"ok": False, "error": f"would not parse: {exc}"})
        return
    except ValidationError as exc:
        _print({"ok": False, "error": _problems(exc)})
        return

    mode = path.stat().st_mode & 0o777
    backup = path.with_name(path.name + ".bak")
    shutil.copy2(path, backup)
    os.chmod(backup, mode)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".config.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(new_text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    _print({"ok": True})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m brain.llm_setup_cli")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("test-local")
    p.add_argument("--base-url", required=True)
    p.add_argument("--model", required=True)
    p.add_argument("--api-key", default="")
    p.set_defaults(func=_cmd_test_local)

    p = sub.add_parser("test-cloud")
    p.add_argument("--provider-type", required=True)
    p.add_argument("--base-url", required=True)
    p.add_argument("--model", required=True)
    p.add_argument("--api-key", required=True)
    p.set_defaults(func=_cmd_test_cloud)

    p = sub.add_parser("save-local")
    p.add_argument("--config", required=True)
    p.add_argument("--base-url", required=True)
    p.add_argument("--model", required=True)
    p.add_argument("--api-key", default="")
    p.set_defaults(func=_cmd_save_local)

    p = sub.add_parser("save-classifier")
    p.add_argument("--config", required=True)
    p.add_argument("--base-url", required=True)
    p.add_argument("--model", required=True)
    p.set_defaults(func=_cmd_save_classifier)

    args = parser.parse_args(argv)
    args.func(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
