"""Command-line front door onto resources_setup.py, for a console with no
browser (setting up a headless machine, or scripting several sidecars at once).

The Admin app's Resources page (status_page/app.py's /api/resources-setup/*
routes) already wraps test_source/save_source/remove_source for a browser.
This module wraps the exact same functions for a script -- the same
validated, conflict-checked write the page does, not a second, divergent
implementation of "is this config okay". See docs/SPEC_RESOURCE_SIDECAR.md
for what a sidecar is and how to run one.

Every subcommand prints exactly one line of JSON to stdout and exits 0; a
failure is `{"ok": false, "error": "..."}` on stdout, not a traceback on
stderr, so a calling script can just parse JSON either way instead of
branching on exit code.

Usage:
    python -m status_page.resources_setup_cli test --url URL [--token TOKEN] [--timeout-s N]
    python -m status_page.resources_setup_cli save --config PATH --name NAME --url URL [--token TOKEN] [--timeout-s N]
    python -m status_page.resources_setup_cli remove --config PATH --name NAME
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from brain.config_editor import ConfigEditError, file_hash
from status_page import resources_setup


def _print(result: dict) -> None:
    print(json.dumps(result))


def _cmd_test(args: argparse.Namespace) -> None:
    result = asyncio.run(
        resources_setup.test_source(
            url=args.url, token=args.token or "", timeout_s=args.timeout_s
        )
    )
    _print(result)


def _cmd_save(args: argparse.Namespace) -> None:
    path = Path(args.config)
    try:
        result = resources_setup.save_source(
            path,
            file_hash(path),
            name=args.name,
            url=args.url,
            token=args.token or "",
            timeout_s=args.timeout_s,
        )
        _print({"ok": True, **result})
    except ConfigEditError as exc:
        _print({"ok": False, "error": str(exc)})


def _cmd_remove(args: argparse.Namespace) -> None:
    path = Path(args.config)
    try:
        result = resources_setup.remove_source(
            path, file_hash(path), name=args.name
        )
        _print({"ok": True, **result})
    except ConfigEditError as exc:
        _print({"ok": False, "error": str(exc)})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m status_page.resources_setup_cli"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("test")
    p.add_argument("--url", required=True)
    p.add_argument("--token", default="")
    p.add_argument("--timeout-s", type=float, default=5.0)
    p.set_defaults(func=_cmd_test)

    p = sub.add_parser("save")
    p.add_argument("--config", required=True)
    p.add_argument("--name", required=True)
    p.add_argument("--url", required=True)
    p.add_argument("--token", default="")
    p.add_argument("--timeout-s", type=float, default=5.0)
    p.set_defaults(func=_cmd_save)

    p = sub.add_parser("remove")
    p.add_argument("--config", required=True)
    p.add_argument("--name", required=True)
    p.set_defaults(func=_cmd_remove)

    args = parser.parse_args(argv)
    args.func(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
