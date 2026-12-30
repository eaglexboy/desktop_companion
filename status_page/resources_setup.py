"""Backend for the Admin app's "add a sidecar" panel on the Resources page
(docs/SPEC_RESOURCE_SIDECAR.md): add, test and remove a
`[status.resources.sources.<name>]` entry without hand-editing config.toml.

Deliberately separate from brain/config_editor.py's generic field editor,
which can only change a field that already exists in the file -- it has no
"new dict key" or "delete this key" operation, by design (see that module's
own docstring). This is the guided path for the one thing it cannot do:
naming a brand new source, or retiring one, with a real `GET /samples`
request against the candidate first, so "tested" and "saved" can never
quietly disagree about whether the sidecar actually answers. Editing an
existing source's url/token/timeout_s afterward is already covered by the
generic Settings page, once the source exists (brain/config_editor.py
expands `sources` into one group per key).

Runs in the Admin app's own process, same reasoning as config_editor.py and
brain/llm_setup.py: still useful with the brain down.

Also reached from a console, through resources_setup_cli.py.
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import tempfile
import tomllib
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from brain.config import ResourceSource, Settings
from brain.config_editor import (
    ConfigConflict,
    ConfigEditError,
    _problems,
    describe,
    file_hash,
)

from . import resources

_NAME = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_TEST_TIMEOUT_S = 5.0


def _summarize(exc: Exception) -> str:
    """A plain-word failure reason, type-led rather than echoing a server's own
    response text verbatim, in case a misconfigured or hostile sidecar reflects
    request data back in its own error body."""
    text = str(exc).strip()
    if len(text) > 300:
        text = text[:300] + "..."
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


async def test_source(
    *, url: str, token: str = "", timeout_s: float = _TEST_TIMEOUT_S
) -> dict:
    """One real `GET /samples` against the candidate. Saves nothing.
    {"ok": True, "rows": N, "system": bool} or {"ok": False, "error": ...}."""
    try:
        ResourceSource(url=url, token=token, timeout_s=timeout_s)
    except ValidationError as exc:
        return {"ok": False, "error": _problems(exc)}
    try:
        body = await asyncio.to_thread(
            resources.fetch_samples, url, token, timeout_s
        )
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {"ok": False, "error": _summarize(exc)}
    return {
        "ok": True,
        "rows": len(body.get("rows") or []),
        "system": bool(body.get("system")),
    }


def _table(doc: Any, *parts: str) -> Any:
    import tomlkit

    node = doc
    for part in parts:
        if part not in node:
            node[part] = tomlkit.table()
        node = node[part]
    return node


def _write(path: Path, base_hash: str, mutate: Any) -> dict:
    """Shared plumbing for save_source/remove_source: the same conflict check,
    round-trip re-parse, full Settings validation, and atomic write-with-backup
    as config_editor.apply() and brain/llm_setup.py's own `_write` -- just
    without apply()'s per-field lock check, since adding or removing a whole
    source is this module's one deliberate exception to that lock, never
    exposed generically."""
    import tomlkit

    path = path.resolve()
    if file_hash(path) != base_hash:
        raise ConfigConflict(
            "config.toml changed since this page loaded it (edited by hand or by "
            "another page); reload and redo the change"
        )
    text = path.read_text(encoding="utf-8")
    doc = tomlkit.parse(text)
    mutate(doc)
    new_text = tomlkit.dumps(doc)
    try:
        new_raw = tomllib.loads(new_text)
    except tomllib.TOMLDecodeError as exc:  # a writer bug, never a user error
        raise ConfigEditError(
            f"the edited file would not parse ({exc}); nothing was changed"
        ) from None
    try:
        Settings.model_validate(new_raw)
    except ValidationError as exc:
        raise ConfigEditError(_problems(exc)) from None
    except ValueError as exc:
        raise ConfigEditError(str(exc)) from None

    mode = path.stat().st_mode & 0o777
    backup = path.with_name(path.name + ".bak")
    shutil.copy2(path, backup)
    os.chmod(backup, mode)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".config.")
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(new_text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return {"describe": describe(path)}


def save_source(
    path: Path,
    base_hash: str,
    *,
    name: str,
    url: str,
    token: str = "",
    timeout_s: float = _TEST_TIMEOUT_S,
) -> dict:
    """Add a new `[status.resources.sources.<name>]`. Refuses a name already taken."""
    if not _NAME.match(name):
        raise ConfigEditError(
            "that name isn't valid for a [status.resources.sources.<name>] "
            "table (letters, numbers, '_' and '-' only)"
        )

    def mutate(doc: Any) -> None:
        import tomlkit

        sources = _table(doc, "status", "resources", "sources")
        if name in sources:
            raise ConfigEditError(
                f"status.resources.sources.{name} already exists; pick a "
                "different name, edit config.toml directly, or remove it first"
            )
        entry = tomlkit.table()
        entry["url"] = url
        if token:
            entry["token"] = token
        entry["timeout_s"] = timeout_s
        sources[name] = entry

    return _write(path, base_hash, mutate)


def remove_source(path: Path, base_hash: str, *, name: str) -> dict:
    """Delete `[status.resources.sources.<name>]`. Its recorded history in
    resources.db is untouched -- only the config entry goes."""

    def mutate(doc: Any) -> None:
        node: Any = doc
        for part in ("status", "resources", "sources"):
            if part not in node:
                raise ConfigEditError(
                    f"status.resources.sources.{name} does not exist"
                )
            node = node[part]
        if name not in node:
            raise ConfigEditError(
                f"status.resources.sources.{name} does not exist"
            )
        del node[name]

    return _write(path, base_hash, mutate)
