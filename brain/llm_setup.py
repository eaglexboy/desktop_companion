"""Backend for the Admin app's first-run LLM setup page (docs/ADR_WINDOWS_PORT.md
section 2.10): lets a first-run user point deskmate at a local server or a cloud
provider, test that it actually answers, and save it.

Deliberately separate from brain/config_editor.py's generic field editor, which
keeps every secret-named field (api_key, token, ...) locked out of its own patch
mechanism on purpose (see that module's own docstring) -- a user is meant to
hand-edit config.toml for those, except for the one guided path this module is.
This is that one path: narrow (only [llm.local] and a new [llm.cloud.<name>]
table), and it builds the exact same LLMClient the real daemon would from the
candidate, so "tested" and "saved" can never quietly disagree about what was
actually checked.

Runs in the Admin app's own process (status_page), same reasoning as
config_editor.py: still useful with the brain down, which is exactly the state
a fresh install is in before this page is ever used.

Also reached from a console, through brain/llm_setup_cli.py: install.sh,
install.ps1 and setup_deskmate.ps1 all now ask for the local LLM (required;
the install fails without it) and an optional router/classifier LLM during
setup, calling test_local/save_local below rather than a second, divergent
implementation of "is this config okay". This page remains the way to add a
cloud provider, change the model, or fix a mistake afterward -- the CLI only
covers getting a fresh install to a working state in the first place.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
import tomllib
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from brain.config import LLMCloudConfig, LLMLocalConfig, Settings
from brain.config_editor import (
    ConfigConflict,
    ConfigEditError,
    _problems,
    describe,
    file_hash,
)
from brain.llm_pool import EmptyReply, LocalLLMClient, build_cloud_client

# Matches installer_config_template.toml's own seeded placeholder (deploy/windows
# and the Linux config.example.toml both use this exact pair) -- the signal that
# nobody has set up a model yet, not a guess at what "unconfigured" looks like.
PLACEHOLDER_BASE_URL = "http://REPLACE-ME:0/v1"
PLACEHOLDER_MODEL = "REPLACE-ME"

_PROVIDER_NAME = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_TEST_MESSAGES = [{"role": "user", "content": "ping"}]
_TEST_TIMEOUT_S = 15.0
_TEST_MAX_TOKENS = 8


def needs_setup(settings: Settings) -> bool:
    """True while the installer's own seeded placeholder is still in [llm.local]
    and no cloud provider has been turned on -- what the Admin app uses to decide
    whether to offer this page instead of staying out of the way on every later
    visit."""
    local = settings.llm.local
    placeholder = (
        local.base_url == PLACEHOLDER_BASE_URL
        or local.model == PLACEHOLDER_MODEL
    )
    return placeholder and not settings.llm.enabled_cloud_providers()


def _summarize(exc: Exception) -> str:
    """A plain-word failure reason, never the key: nothing a client builds from
    this module's candidates ever puts the key in a URL or an error body it
    constructs itself, so this is safe as a flat type+message -- but it is kept
    short and type-led rather than echoing a server's own response text
    verbatim, in case a misconfigured or hostile endpoint reflects request data
    back in its own error body."""
    text = str(exc).strip()
    if len(text) > 300:
        text = text[:300] + "..."
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


async def test_local(*, base_url: str, model: str, api_key: str = "") -> dict:
    """Builds a real LocalLLMClient from the candidate and sends one minimal,
    throwaway chat request. {"ok": True} or {"ok": False, "error": ...}."""
    try:
        candidate = LLMLocalConfig(
            base_url=base_url,
            model=model,
            api_key=api_key,
            timeout_s=_TEST_TIMEOUT_S,
        )
    except ValidationError as exc:
        return {"ok": False, "error": _problems(exc)}
    client = LocalLLMClient(candidate)
    try:
        await client.chat(_TEST_MESSAGES, max_tokens=_TEST_MAX_TOKENS)
    except EmptyReply:
        pass  # reached the server and it answered this request -- an empty
        # reply to a one-word throwaway prompt doesn't mean the connection,
        # or an api_key it needed, was bad.
    except (
        Exception
    ) as exc:  # noqa: BLE001 -- any failure here is reported, never raised
        return {"ok": False, "error": _summarize(exc)}
    finally:
        await client.aclose()
    return {"ok": True}


async def test_cloud(
    *, provider_type: str, base_url: str, model: str, api_key: str
) -> dict:
    """Same shape as test_local, for a [llm.cloud.<name>] candidate. provider_type
    picks the real client class (build_cloud_client's own registry -- an unknown
    one surfaces that registry's own clear error, listing what it does know)."""
    try:
        candidate = LLMCloudConfig(
            provider_type=provider_type,
            base_url=base_url,
            model=model,
            api_key=api_key,
            timeout_s=_TEST_TIMEOUT_S,
        )
    except ValidationError as exc:
        return {"ok": False, "error": _problems(exc)}
    try:
        client = build_cloud_client(candidate)
    except (
        Exception
    ) as exc:  # noqa: BLE001 -- e.g. an optional SDK not installed
        return {"ok": False, "error": _summarize(exc)}
    try:
        await client.chat(_TEST_MESSAGES, max_tokens=_TEST_MAX_TOKENS)
    except EmptyReply:
        pass
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": _summarize(exc)}
    finally:
        await client.aclose()
    return {"ok": True}


def _table(doc: Any, *parts: str) -> Any:
    import tomlkit

    node = doc
    for part in parts:
        if part not in node:
            node[part] = tomlkit.table()
        node = node[part]
    return node


def _write(path: Path, base_hash: str, mutate: Any) -> dict:
    """Shared plumbing for save_local/save_cloud: the same conflict check,
    round-trip re-parse, full Settings validation, and atomic write-with-backup
    as config_editor.apply() -- just without apply()'s per-field lock check,
    since reaching this function at all is this module's one deliberate
    exception to that lock, never exposed generically."""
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
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(new_text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return {"describe": describe(path)}


def save_local(
    path: Path, base_hash: str, *, base_url: str, model: str, api_key: str = ""
) -> dict:
    def mutate(doc: Any) -> None:
        local = _table(doc, "llm", "local")
        local["base_url"] = base_url
        local["model"] = model
        if api_key:
            local["api_key"] = api_key
        elif "api_key" in local:
            del local["api_key"]

    return _write(path, base_hash, mutate)


def save_cloud(
    path: Path,
    base_hash: str,
    *,
    name: str,
    provider_type: str,
    base_url: str,
    model: str,
    api_key: str,
) -> dict:
    if not _PROVIDER_NAME.match(name):
        raise ConfigEditError(
            "that name isn't valid for a [llm.cloud.<name>] table "
            "(letters, numbers, '_' and '-' only)"
        )

    def mutate(doc: Any) -> None:
        import tomlkit

        cloud = _table(doc, "llm", "cloud")
        if name in cloud:
            raise ConfigEditError(
                f"llm.cloud.{name} already exists; pick a different name or "
                "edit config.toml directly"
            )
        entry = tomlkit.table()
        entry["provider_type"] = provider_type
        entry["base_url"] = base_url
        entry["model"] = model
        entry["api_key"] = api_key
        cloud[name] = entry

    return _write(path, base_hash, mutate)
