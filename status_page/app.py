"""The Deskmate Admin app (the status page and the Build page).

A separate process from the brain on purpose: when the brain hangs or
crashes, this is the thing you need to still be up. Most pages are
read-only: `state.db` is opened read-only, units are only queried, and logs
are only read. The writing pages are Build (docs/ADR_BUILD_YOUR_LOOK.md), Model
settings (docs/ADR_MODEL_SETTINGS_PAGE.md) and Language settings, plus revoking
saved skill permissions; their routes
are the named set under `WRITE_PREFIXES`, they only ask the brain to preview,
build or save, and the brain validates what they pass on. Nothing
else here changes anything, and a middleware refuses any other non-GET request.
What lives solely in the brain's memory comes from the brain's own
GET /api/status, and a failure to reach it is shown, not hidden.

Everything needs signing in once per browser with the access token (brain/auth.py).

Run: python -m status_page.app   (from the repo root; see deploy/systemd/deskmate-status.service)
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import sqlite3
import time
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode

import httpx
import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles

from brain import auth, config_editor, llm_setup
from brain.appearance.models import animation_matrix
from brain.appearance.viewer_files import (
    accessory_file,
    body_animations,
    body_file,
    library_file,
    outfit_file,
)
from brain.config import Settings, _default_config_path, get_settings
from brain.language import is_rtl
from status_page import resources, resources_setup

logger = logging.getLogger("deskmate.status")

STATIC_DIR = Path(__file__).with_name("static")
PROBE_TIMEOUT_S = 2.0
LOG_BACKLOG_LINES = 200

# "no-cache" still lets the browser keep a copy, but it must revalidate (ETag ->
# cheap 304) on every load, so an edited script or stylesheet is never stale.
NO_CACHE = {"Cache-Control": "no-cache"}


_sampler: resources.Sampler | None = None


def _build_sampler(settings: Settings) -> resources.Sampler:
    """Pulls every `[status.resources.sources.*]` sidecar; the Admin app measures nothing itself."""
    cfg = settings.status.resources
    return resources.Sampler(
        resources.db_path(settings.workspace_dir),
        {
            name: resources.Source(src.url, src.token, src.timeout_s)
            for name, src in cfg.sources.items()
        },
        interval_s=cfg.interval_s,
        retention_s=cfg.retention_days * 86_400,
    )


@contextlib.asynccontextmanager
async def _lifespan(_app: FastAPI):
    """Samples resource use for as long as the app runs (see status_page/resources.py)."""
    global _sampler
    settings = _settings()
    if (
        not settings.status.resources.enabled
        or not settings.status.resources.sources
    ):
        yield
        return
    _sampler = _build_sampler(settings)
    task = asyncio.create_task(_sampler.run())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        _sampler = None


app = FastAPI(
    title="Deskmate Admin",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=_lifespan,
)


def _settings() -> Settings:
    return get_settings()


# Set when the app is told to stop. Uvicorn waits for every open connection before it stops, and
# the event and log streams never end on their own, so they watch this and finish; without it a
# restart waits for systemd's timeout and then kills the process.
_stopping = asyncio.Event()


async def _unless_stopping(awaitable):
    """The awaitable's result, or None (the awaitable is cancelled) if the app is told to stop first."""
    work = asyncio.ensure_future(awaitable)
    stop = asyncio.ensure_future(_stopping.wait())
    try:
        done, _ = await asyncio.wait(
            {work, stop}, return_when=asyncio.FIRST_COMPLETED
        )
        return work.result() if work in done else None
    finally:
        for task in (work, stop):
            if not task.done():
                task.cancel()


# The pages that write. Every route that changes anything lives under one of these,
# and nothing else may be called with a method other than GET/HEAD (see `_only_named_writes`).
WRITE_PREFIXES = (
    "/api/build/",
    "/api/model-settings/",
    "/api/language/",
    "/api/config/",
    "/api/personalities",
    "/api/skill-permissions",
    "/api/skill-import",
    "/api/skill-updates",
    "/api/skill-settings",
    "/api/idle/",
    "/api/agent-tasks/",
    "/api/agent-plans/",
    "/api/llm-setup/",
    "/api/resources-setup/",
)
# A cross-origin page cannot set this header without a CORS preflight, which this app never answers.
WRITE_HEADER = "x-deskmate-admin"
MAX_WRITE_BODY = 16_384
MAX_VOICE_BODY = 12_000_000  # a base64 voice sample of up to 8 MB (brain/personality/profiles.py)
MAX_IMPORT_BODY = 150_000_000  # a base64 personality file with its model files (personality/package.py)
MAX_SETTINGS_BODY = 65_536  # a model's settings file may be this large (blender/model_config.MAX_BYTES)
LOGIN_PATH = "/login"
SESSION_MAX_AGE_S = 365 * 24 * 3600  # signing in is meant to happen once
MAX_LOGIN_BODY = 1024
_PREVIEW_ID = re.compile(r"^[0-9a-f]{32}$")
# "<source>/<name>": nothing that could lead the relay to another of the brain's routes
_SKILL_ID = re.compile(r"^(?!\.)[A-Za-z0-9._-]+/(?!\.)[A-Za-z0-9._-]+$")


@app.middleware("http")
async def _only_named_writes(request: Request, call_next):
    """Refuse any method that could change something unless the path is one of the
    writing pages' routes. A new route cannot become a write by accident."""
    if (
        request.method not in ("GET", "HEAD")
        and request.url.path != LOGIN_PATH  # changes nothing: it sets a cookie
        and not request.url.path.startswith(WRITE_PREFIXES)
    ):
        return JSONResponse({"detail": "read-only"}, status_code=405)
    return await call_next(request)


async def _write_guard(request: Request) -> None:
    """The checks every writing route makes: the page's own Origin (a browser always sends
    one on a POST or DELETE from a page), the custom header a foreign page cannot add, and,
    for a body, JSON of a small size. The Host check is the middleware below."""
    host = request.headers.get("host", "")
    if request.headers.get("origin", "") != f"http://{host}":
        raise HTTPException(403, "bad origin")
    if request.headers.get(WRITE_HEADER) != "1":
        raise HTTPException(403, "missing header")
    if request.method in ("POST", "PUT"):
        if not request.headers.get("content-type", "").startswith(
            "application/json"
        ):
            raise HTTPException(415, "JSON only")
        if request.url.path.startswith("/api/personalities/import"):
            limit = MAX_IMPORT_BODY
        elif request.url.path.startswith(
            "/api/personalities/"
        ) and request.url.path.endswith("/voice"):
            limit = MAX_VOICE_BODY
        elif request.url.path.startswith("/api/model-settings/"):
            limit = MAX_SETTINGS_BODY
        else:
            limit = MAX_WRITE_BODY
        if int(request.headers.get("content-length") or 0) > limit:
            raise HTTPException(413, "too large")


_tokens: auth.TokenSource | None = None


def _token() -> str:
    """The access token as it is now; a changed file takes effect at once."""
    global _tokens
    path = auth.token_path(_settings())
    if _tokens is None:
        _tokens = auth.TokenSource(path)
    _tokens.path = path
    return _tokens.current()


def _cookie_name() -> str:
    # Browsers share cookies between ports, so two installs must not share a name.
    return f"deskmate_admin_{_settings().status.port}"


# Declared before the Host check, which therefore runs first.
@app.middleware("http")
async def _signed_in(request: Request, call_next):
    """Only the sign-in page and the page's own static files are open. Everything else needs
    the cookie signing in sets, or the access token itself (for scripts)."""
    path = request.url.path
    if path == LOGIN_PATH or path.startswith("/static/"):
        return await call_next(request)
    token = _token()
    if auth.matches(
        request.cookies.get(_cookie_name(), ""), auth.session_value(token)
    ) or auth.is_authorized(request.headers.get("authorization", ""), token):
        return await call_next(request)
    if path == "/" and request.method in ("GET", "HEAD"):
        return RedirectResponse(LOGIN_PATH, status_code=303)
    return JSONResponse({"detail": "sign in first"}, status_code=401)


@app.middleware("http")
async def _local_host_only(request: Request, call_next):
    """Reject requests whose Host header isn't this server's own address.
    Browsers can be steered to a localhost service by a hostile page via DNS
    rebinding; the Host header is what gives that away."""
    port = _settings().status.port
    allowed = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
    if request.headers.get(
        "host", ""
    ) not in allowed and _settings().status.host in ("127.0.0.1", "localhost"):
        return JSONResponse({"detail": "bad host"}, status_code=403)
    return await call_next(request)


# --- collectors ----------------------------------------------------------------


async def _run(*args: str, timeout: float = 3.0) -> tuple[int, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        return proc.returncode or 0, out.decode(errors="replace").strip()
    except (TimeoutError, OSError) as exc:
        return -1, str(exc)


def _ps_quote(value: str) -> str:
    """Embeds `value` in a single-quoted PowerShell string literal."""
    return value.replace("'", "''")


async def _run_ps(command: str, timeout: float = 3.0) -> tuple[int, str]:
    return await _run(
        "powershell",
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        command,
        timeout=timeout,
    )


async def _task_state(task: str) -> str:
    """ "Running", "Ready", "Disabled", ... (a real PowerShell enum name, so
    unlike schtasks.exe's table output this isn't locale-dependent text) --
    empty if the task doesn't exist or Task Scheduler can't be reached."""
    _, out = await _run_ps(
        f"(Get-ScheduledTask -TaskName '{_ps_quote(task)}' "
        "-ErrorAction SilentlyContinue).State"
    )
    return out.strip()


async def _unit_state(unit: str) -> dict:
    if os.name == "nt":
        state = await _task_state(unit)
        return {
            "unit": unit,
            "active": (
                "active" if state == "Running" else (state or "not found")
            ),
            # Task Scheduler exposes neither a managed task's PID nor a
            # restart counter the way systemd's MainPID/NRestarts do; the
            # overview page only reads .active and treats a falsy .restarts
            # as "don't show a count" (status_page/static/js/overview.js).
            "pid": 0,
            "restarts": 0,
        }
    _, active = await _run(
        "systemctl", "--user", "is-active", f"{unit}.service"
    )
    _, props = await _run(
        "systemctl",
        "--user",
        "show",
        f"{unit}.service",
        "-p",
        "ActiveEnterTimestampMonotonic",
        "-p",
        "NRestarts",
        "-p",
        "MainPID",
    )
    values = dict(
        line.split("=", 1) for line in props.splitlines() if "=" in line
    )
    return {
        "unit": unit,
        "active": active,
        "pid": int(values.get("MainPID", "0") or 0),
        "restarts": int(values.get("NRestarts", "0") or 0),
    }


async def _probe(
    client: httpx.AsyncClient,
    name: str,
    url: str,
    kind: str,
    enabled: bool = True,
) -> dict:
    result = {
        "name": name,
        "kind": kind,
        "url": url,
        "enabled": enabled,
        "ok": False,
        "ms": None,
        "detail": "",
    }
    if not enabled:
        result["detail"] = "disabled in config"
        return result
    started = time.perf_counter()
    try:
        response = await client.get(url)
        result["ms"] = round((time.perf_counter() - started) * 1000)
        result["ok"] = response.status_code < 500
        result["detail"] = f"HTTP {response.status_code}"
    except httpx.HTTPError as exc:
        result["detail"] = type(exc).__name__
    return result


def _probe_targets(settings: Settings) -> list[tuple[str, str, str, bool]]:
    targets = [
        (
            "llm: local",
            settings.llm.local.base_url.rstrip("/") + "/models",
            "llm",
            True,
        ),
    ]
    classifier = settings.llm.resolved_classifier()
    targets.append(
        (
            "llm: classifier",
            classifier.base_url.rstrip("/") + "/models",
            "llm",
            True,
        )
    )
    for name, entry in settings.voice.tts.remote.items():
        path = getattr(entry, "capabilities_endpoint", None) or "/"
        targets.append(
            (
                f"tts: {name}",
                entry.base_url.rstrip("/") + path,
                "tts",
                entry.enabled,
            )
        )
    return targets


def _db_rows(settings: Settings) -> dict:
    path = settings.personality_db_path
    out: dict = {
        "available": False,
        "interactions": [],
        "memories": [],
        "agent_state": {},
        "traits": {},
        "mood": {},
    }
    if not path.is_file():
        return out
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1.0)
        conn.row_factory = sqlite3.Row
        try:
            try:
                # `raw` is what the model returned before the reply was parsed
                # and cleaned for speech (NULL for older turns and user turns).
                rows = conn.execute(
                    "SELECT i.id, i.ts, i.role, i.text, i.provider, i.escalated, i.language, r.raw "
                    "FROM interactions i LEFT JOIN reply_raw r ON r.interaction_id = i.id "
                    "ORDER BY i.id DESC LIMIT 40"
                )
            except (
                sqlite3.OperationalError
            ):  # a database from before reply_raw / language existed
                try:
                    rows = conn.execute(
                        "SELECT i.id, i.ts, i.role, i.text, i.provider, i.escalated, r.raw "
                        "FROM interactions i LEFT JOIN reply_raw r ON r.interaction_id = i.id "
                        "ORDER BY i.id DESC LIMIT 40"
                    )
                except sqlite3.OperationalError:
                    rows = conn.execute(
                        "SELECT id, ts, role, text, provider, escalated FROM interactions ORDER BY id DESC LIMIT 40"
                    )
            out["interactions"] = [
                {**dict(r), "rtl": is_rtl(dict(r).get("language"))}
                for r in rows
            ][::-1]
            try:
                memories = conn.execute(
                    "SELECT ts, note, pinned FROM memories ORDER BY id DESC LIMIT 12"
                )
            except (
                sqlite3.OperationalError
            ):  # a database from before notes could be pinned
                memories = conn.execute(
                    "SELECT ts, note, 0 AS pinned FROM memories ORDER BY id DESC LIMIT 12"
                )
            out["memories"] = [dict(r) for r in memories]
            out["agent_state"] = {
                r["key"]: r["value"]
                for r in conn.execute("SELECT key, value FROM agent_state")
            }
            out["traits"] = {
                r["name"]: r["value"]
                for r in conn.execute("SELECT name, value FROM traits")
            }
            out["mood"] = {
                r["name"]: r["value"]
                for r in conn.execute("SELECT name, value FROM mood")
            }
            out["available"] = True
        finally:
            conn.close()
    except sqlite3.Error as exc:
        out["error"] = str(exc)
    return out


BACKUP_STALE_AFTER_S = (
    36 * 3600.0
)  # the timer is daily; allow a missed night plus the random delay


async def _backup_state(settings: Settings) -> dict:
    """Is the daily backup configured, scheduled, and actually producing copies?
    The evidence is the backup's own state.db (its mtime is the last successful
    snapshot, because backup_state.sh moves it into place only after an
    integrity check), plus the timer's state."""
    path = settings.storage.backup_dir
    out: dict = {
        "configured": bool(path),
        "path": path,
        "last_ts": None,
        "timer": None,
        "next": None,
    }
    if path:
        snapshot = Path(path) / "state.db"
        try:
            out["last_ts"] = snapshot.stat().st_mtime
        except OSError:
            pass
    if os.name == "nt":
        # A daily task sits in "Ready" (armed, waiting for its next trigger)
        # between runs -- that is the Windows equivalent of a systemd timer's
        # own "active" (armed), not "Running" (the backup script executing
        # right now, true only for the few seconds it takes to run).
        state = await _task_state("deskmate-backup")
        out["timer"] = (
            "active"
            if state in ("Ready", "Running", "Queued")
            else (state or "not found")
        )
        _, next_run = await _run_ps(
            "$i = Get-ScheduledTaskInfo -TaskName 'deskmate-backup' "
            "-ErrorAction SilentlyContinue; "
            "if ($i -and $i.NextRunTime) { "
            "[long]($i.NextRunTime.ToUniversalTime() - "
            "[datetime]'1970-01-01').TotalSeconds }"
        )
        next_run = next_run.strip()
        if next_run.lstrip("-").isdigit() and int(next_run) > 0:
            out["next"] = float(next_run)
        out["stale_after_s"] = BACKUP_STALE_AFTER_S
        return out
    _, active = await _run(
        "systemctl", "--user", "is-active", "deskmate-backup.timer"
    )
    out["timer"] = active
    # --timestamp=unix prints "@<epoch seconds>" (empty or "@0" when nothing is scheduled);
    # the default is a locale-formatted date that cannot be parsed reliably.
    _, shown = await _run(
        "systemctl",
        "--user",
        "show",
        "deskmate-backup.timer",
        "--timestamp=unix",
        "-p",
        "NextElapseUSecRealtime",
        "--value",
    )
    shown = shown.strip().removeprefix("@")
    if shown.isdigit() and int(shown) > 0:
        out["next"] = float(shown)
    out["stale_after_s"] = BACKUP_STALE_AFTER_S
    return out


@app.get("/api/overview")
async def overview() -> dict:
    settings = _settings()
    brain_base = f"http://{settings.server.host}:{settings.server.port}"
    async with httpx.AsyncClient(timeout=PROBE_TIMEOUT_S) as client:
        units_task = asyncio.gather(
            *(_unit_state(u) for u in settings.status.units)
        )
        probes_task = asyncio.gather(
            *(
                _probe(client, *t[:3], enabled=t[3])
                for t in _probe_targets(settings)
            )
        )

        async def brain_get(path: str):
            try:
                # Per request: this client also probes other services, which get no token.
                response = await client.get(
                    brain_base + path, headers=auth.bearer_headers(_token())
                )
                response.raise_for_status()
                return response.json()
            except (httpx.HTTPError, ValueError) as exc:
                return {"error": type(exc).__name__}

        health, status, skills = await asyncio.gather(
            brain_get("/health"),
            brain_get("/api/status"),
            brain_get("/api/skills"),
        )
        units, probes = await asyncio.gather(units_task, probes_task)
    db = await asyncio.to_thread(_db_rows, settings)
    backup = await _backup_state(settings)
    return {
        "now": time.time(),
        "units": units,
        "brain": {
            "url": brain_base,
            "health": health,
            "status": status,
            "skills": skills,
        },
        "probes": probes,
        "db": db,
        "backup": backup,
        "resources": await asyncio.to_thread(
            resources.current,
            resources.db_path(settings.workspace_dir),
            None,
            settings.status.resources.interval_s,
        ),
        "resource_sources": {
            name: (_sampler.status.get(name) if _sampler else None)
            or {"ok": None, "error": "not polled yet"}
            for name in settings.status.resources.sources
        },
        "resource_system": await _resource_system(settings),
        "log_sources": list(_log_sources(settings)),
    }


async def _resource_system(settings: Settings) -> dict:
    """Per source that reports them: the machine's latest totals and its recent CPU use."""
    if _sampler is None:
        return {}
    recent = await asyncio.to_thread(
        resources.recent_cpu, resources.db_path(settings.workspace_dir)
    )
    return {
        name: {**system, "recent": recent.get(name, [])}
        for name, system in _sampler.system.items()
    }


# --- logs ------------------------------------------------------------------------


def _tail_argv(path: str) -> list[str]:
    if os.name == "nt":
        return [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            (
                f"Get-Content -Path '{_ps_quote(path)}' -Tail "
                f"{LOG_BACKLOG_LINES} -Wait -ErrorAction SilentlyContinue"
            ),
        ]
    return ["tail", "-F", "-n", str(LOG_BACKLOG_LINES), path]


def _log_sources(settings: Settings) -> dict[str, list[str]]:
    """name -> argv. Fixed by config: the client only ever names a source,
    never a path or a command. On Windows there is no journal a service
    manager fills in (Task Scheduler does not capture a task's output), so
    every unit's log is its own rotating file instead -- the same file
    brain/logsetup.py's configure_logging(name) writes."""
    sources: dict[str, list[str]] = {}
    if os.name == "nt":
        from brain.logsetup import log_path

        for unit in settings.status.units:
            name = unit.removeprefix("deskmate-")
            sources[name] = _tail_argv(str(log_path(name)))
    else:
        for unit in settings.status.units:
            sources[unit.removeprefix("deskmate-")] = [
                "journalctl",
                "--user",
                "-u",
                f"{unit}.service",
                "-o",
                "short-iso",
                "--no-pager",
            ]
    for name, path in settings.status.extra_logs.items():
        sources[name] = _tail_argv(path)
    return sources


def _sse(line: str) -> bytes:
    return f"data: {json.dumps(line)}\n\n".encode()


@app.get("/api/logs/{source}")
async def stream_logs(source: str, request: Request):
    argv = _log_sources(_settings()).get(source)
    if argv is None:
        raise HTTPException(404, "unknown log source")
    if argv[0] == "journalctl":
        argv = [*argv, "-n", str(LOG_BACKLOG_LINES), "-f"]
    if shutil.which(argv[0]) is None:
        raise HTTPException(500, f"{argv[0]} not available")

    token = _token()  # the stream ends if this stops being the token

    async def events():
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        assert proc.stdout is not None
        try:
            written = time.monotonic()
            while _token() == token:
                try:
                    raw = await asyncio.wait_for(
                        _unless_stopping(proc.stdout.readline()),
                        auth.RECHECK_S,
                    )
                except TimeoutError:
                    if time.monotonic() - written >= 15.0:
                        written = time.monotonic()
                        yield b": keepalive\n\n"
                    if await request.is_disconnected():
                        break
                    continue
                if not raw:  # the log ended, or the app is stopping
                    break
                written = time.monotonic()
                yield _sse(raw.decode(errors="replace").rstrip("\n"))
        finally:
            if proc.returncode is None:
                proc.terminate()
                await proc.wait()

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store"},
    )


# --- the brain's live event stream -------------------------------------------------


@app.get("/api/events")
async def proxy_events(request: Request, since: int = 0):
    """Relays the brain's SSE stream (GET /api/events) to the browser. The page
    talks only to this service; if the brain is down the stream simply ends and
    the browser's EventSource retries."""
    settings = _settings()
    url = f"http://{settings.server.host}:{settings.server.port}/api/events"
    token = _token()
    headers = auth.bearer_headers(token)
    if last := request.headers.get("last-event-id"):
        headers["Last-Event-ID"] = last

    async def relay():
        try:
            async with (
                httpx.AsyncClient(
                    timeout=httpx.Timeout(5.0, read=None)
                ) as client,
                client.stream(
                    "GET", url, params={"since": since}, headers=headers
                ) as upstream,
            ):
                upstream.raise_for_status()
                chunks = upstream.aiter_raw().__aiter__()
                while True:
                    try:
                        chunk = await _unless_stopping(chunks.__anext__())
                    except StopAsyncIteration:
                        break
                    # None: the app is stopping. The brain ends its end on a new token too.
                    if chunk is None or _token() != token:
                        break
                    yield chunk
        except httpx.HTTPError:
            yield b"event: brain-down\ndata: {}\n\n"

    return StreamingResponse(
        relay(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store"},
    )


# --- looks -----------------------------------------------------------------------


def _looks(settings: Settings) -> dict:
    """Every look version in the manifest, newest first, with whether its picture
    exists. Read straight from manifest.json; nothing here can change it."""
    path = settings.deploy_dir / "manifest.json"
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"current": None, "locked": False, "looks": []}
    looks = []
    for entry in manifest.get("versions", []):
        version = entry["version"]
        spec = entry.get("look_spec", {})
        looks.append(
            {
                "version": version,
                "created_at": entry.get("created_at"),
                "status": entry.get("status"),
                "has_picture": (
                    settings.deploy_dir / "looks" / f"look-v{version}.png"
                ).is_file(),
                "kept": (
                    settings.assets_dir / entry.get("glb_filename", "")
                ).is_file(),
                "base_template": spec.get("base_template"),
                "summary": _look_summary(spec),
                "palette": spec.get("palette"),
            }
        )
    looks.sort(key=lambda look: look["version"], reverse=True)
    current = next(
        (
            e
            for e in manifest.get("versions", [])
            if e["version"] == manifest.get("current_version")
        ),
        None,
    )
    return {
        "current": manifest.get("current_version"),
        "locked": _look_locked(
            settings,
            (current or {}).get("look_spec", {}).get("base_template", ""),
        ),
        "looks": looks,
    }


def _look_locked(settings: Settings, base_template: str) -> bool:
    """The companion keeps an imported model until the user frees it (see
    brain/evolution.py): locked while the current base is a custom model other
    than the one `agent_state.look_unlocked_for` names. Read-only."""
    custom = base_template.startswith("custom:")
    try:
        conn = sqlite3.connect(
            f"file:{settings.personality_db_path}?mode=ro",
            uri=True,
            timeout=1.0,
        )
        try:
            state = dict(
                conn.execute(
                    "SELECT key, value FROM agent_state WHERE key IN "
                    "('look_unlocked_for', 'look_policy')"
                ).fetchall()
            )
        finally:
            conn.close()
    except sqlite3.Error:
        return custom
    # The personality's own rule comes first ("locked" / "unlocked"); otherwise an imported
    # model is kept until the user frees that model.
    if state.get("look_policy") in ("locked", "unlocked"):
        return state["look_policy"] == "locked"
    return custom and state.get("look_unlocked_for") != base_template


def _look_summary(spec: dict) -> str:
    """A short human line: template, outfit, footwear and worn accessories.
    Tolerant of missing fields, since this is display only."""
    wardrobe = spec.get("wardrobe") or {}
    parts = [
        spec.get("base_template"),
        wardrobe.get("outfit"),
        wardrobe.get("footwear"),
    ]
    parts.extend((spec.get("accessories") or {}).values())
    return ", ".join(
        str(p).replace("_", " ") for p in parts if p and p != "none"
    )


@app.get("/api/looks")
async def looks() -> dict:
    return await asyncio.to_thread(_looks, _settings())


@app.get("/api/animations")
async def animations() -> dict:
    """Which animations each installed body gets from each installed library. Read-only:
    computed from the files under the deploy directory."""
    try:
        return await asyncio.to_thread(animation_matrix, _settings().deploy_dir)
    except (OSError, ValueError, KeyError):
        return {"libraries": [], "bodies": []}


@app.get("/api/looks/{version}.png")
async def look_picture(version: int):
    path = _settings().deploy_dir / "looks" / f"look-v{version}.png"
    if not path.is_file():
        raise HTTPException(404, "no picture for that version")
    return FileResponse(path, media_type="image/png", headers=NO_CACHE)


# --- build (the one writing page; docs/ADR_BUILD_YOUR_LOOK.md) ---------------------

GLB_TYPE = "model/gltf-binary"
BUILD_TIMEOUT_S = (
    10.0  # a call to the brain; the build itself runs there, in the background
)


def _brain_base(settings: Settings) -> str:
    return f"http://{settings.server.host}:{settings.server.port}"


async def _brain(
    method: str,
    path: str,
    body: dict | None = None,
    *,
    timeout: float = BUILD_TIMEOUT_S,
) -> httpx.Response:
    """One call to the brain, with its failure turned into an error the page can show."""
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            return await client.request(
                method,
                _brain_base(_settings()) + path,
                json=body,
                headers=auth.bearer_headers(_token()),
            )
    except httpx.HTTPError as exc:
        raise HTTPException(
            502, f"the brain is not reachable ({type(exc).__name__})"
        ) from None


def _relay(response: httpx.Response) -> JSONResponse:
    """The brain's answer as it is, including its reason for a 4xx (a spec it refused)."""
    try:
        content = response.json()
    except ValueError:
        content = {"detail": response.text[:300]}
    return JSONResponse(
        content,
        status_code=response.status_code,
        headers={"Cache-Control": "no-store"},
    )


async def _json_body(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, "not JSON") from None
    if not isinstance(body, dict):
        raise HTTPException(400, "a JSON object is expected")
    return body


@app.get("/api/build/options")
async def build_options_route() -> JSONResponse:
    """What each body can use, from the brain (read-only there too)."""
    return _relay(await _brain("GET", "/appearance/options"))


def _look_spec(settings: Settings, version: int | None) -> dict | None:
    try:
        manifest = json.loads(
            (settings.deploy_dir / "manifest.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return None
    wanted = manifest.get("current_version") if version is None else version
    for entry in manifest.get("versions", []):
        if entry.get("version") == wanted:
            return {"version": wanted, "look_spec": entry.get("look_spec")}
    return None


@app.get("/api/build/spec")
async def build_spec(version: int | None = None) -> dict:
    """The stored spec of a version (the current one by default), for Build's "start from"."""
    found = await asyncio.to_thread(_look_spec, _settings(), version)
    if found is None:
        raise HTTPException(404, "no such version")
    return found


@app.get("/api/build/animations")
async def build_animations(body: str) -> dict:
    """The clips the viewer can play for a body, with the roles each fills."""
    return await asyncio.to_thread(
        body_animations, _settings().deploy_dir, body
    )


def _model_response(path: Path | None) -> FileResponse:
    if path is None or not path.is_file():
        raise HTTPException(404, "no such model")
    return FileResponse(path, media_type=GLB_TYPE, headers=NO_CACHE)


@app.get("/api/build/model/body")
async def build_model_body(body: str) -> FileResponse:
    """A body's .glb for the viewer. Named by id; never a path (see viewer_files)."""
    return _model_response(
        await asyncio.to_thread(body_file, _settings().deploy_dir, body)
    )


@app.get("/api/build/model/outfit")
async def build_model_outfit(body: str, outfit: str) -> FileResponse:
    return _model_response(
        await asyncio.to_thread(
            outfit_file, _settings().deploy_dir, body, outfit
        )
    )


@app.get("/api/build/model/library")
async def build_model_library(body: str, library: str) -> FileResponse:
    return _model_response(
        await asyncio.to_thread(
            library_file, _settings().deploy_dir, body, library
        )
    )


@app.get("/api/build/model/accessory")
async def build_model_accessory(socket: str, item: str) -> FileResponse:
    """An accessory that is a model file, for the viewer."""
    return _model_response(
        await asyncio.to_thread(
            accessory_file, _settings().deploy_dir, socket, item
        )
    )


@app.post("/api/build/preview", dependencies=[Depends(_write_guard)])
async def build_preview_start(request: Request) -> JSONResponse:
    """Ask the brain for a throwaway build of a spec. Nothing is published."""
    return _relay(
        await _brain("POST", "/appearance/preview", await _json_body(request))
    )


def _preview_id(preview_id: str) -> str:
    if not _PREVIEW_ID.match(preview_id):
        raise HTTPException(404, "no such preview")
    return preview_id


@app.get("/api/build/preview/{preview_id}")
async def build_preview_status(preview_id: str) -> JSONResponse:
    return _relay(
        await _brain("GET", f"/appearance/preview/{_preview_id(preview_id)}")
    )


@app.get("/api/build/preview/{preview_id}/picture")
async def build_preview_picture(preview_id: str) -> Response:
    response = await _brain(
        "GET", f"/appearance/preview/{_preview_id(preview_id)}/picture"
    )
    if response.status_code != 200:
        raise HTTPException(404, "no picture for that preview")
    return Response(
        response.content,
        media_type="image/png",
        headers={"Cache-Control": "no-store"},
    )


@app.delete(
    "/api/build/preview/{preview_id}", dependencies=[Depends(_write_guard)]
)
async def build_preview_discard(preview_id: str) -> JSONResponse:
    return _relay(
        await _brain("DELETE", f"/appearance/preview/{_preview_id(preview_id)}")
    )


@app.post("/api/build/apply", dependencies=[Depends(_write_guard)])
async def build_apply(request: Request) -> JSONResponse:
    """Make a spec the companion's next look: the brain's own generate path, so it is a
    normal new version. The brain validates the spec; the imported-look lock is not a
    reason to refuse (the user is acting directly)."""
    return _relay(
        await _brain("POST", "/appearance/generate", await _json_body(request))
    )


# --- saved skill permissions: seen and taken back here, never given -------------------------------


@app.get("/api/skill-permissions")
async def skill_permissions() -> JSONResponse:
    return _relay(await _brain("GET", "/api/skills/permissions"))


@app.delete("/api/skill-permissions", dependencies=[Depends(_write_guard)])
async def skill_permissions_forget_all() -> JSONResponse:
    return _relay(await _brain("DELETE", "/api/skills/permissions"))


@app.delete(
    "/api/skill-permissions/{skill_id:path}",
    dependencies=[Depends(_write_guard)],
)
async def skill_permissions_forget(
    skill_id: str, tool: str | None = None, target: str | None = None
) -> JSONResponse:
    # "*": the programs allowed for any skill
    if skill_id != "*" and not _SKILL_ID.match(skill_id):
        raise HTTPException(404, "no such skill")
    query = urlencode(
        {k: v for k, v in (("tool", tool), ("target", target)) if v is not None}
    )
    path = f"/api/skills/{skill_id}/permissions"
    return _relay(await _brain("DELETE", f"{path}?{query}" if query else path))


# --- the companion's own time: what it refused for want of an approval, for you to approve for idle use ----


@app.get("/api/idle")
async def idle_overview() -> JSONResponse:
    return _relay(await _brain("GET", "/api/idle"))


@app.get("/api/idle/runs/{task_id}")
async def idle_run(task_id: str) -> JSONResponse:
    if not _TASK_ID.match(task_id):
        raise HTTPException(404, "no such run")
    return _relay(await _brain("GET", f"/api/idle/runs/{task_id}"))


@app.get("/api/idle/home")
async def idle_home() -> JSONResponse:
    return _relay(await _brain("GET", "/api/idle/home"))


@app.get("/api/idle/home/file")
async def idle_home_file(path: str) -> JSONResponse:
    if len(path) > 300:
        raise HTTPException(404, "no such file")
    return _relay(
        await _brain("GET", "/api/idle/home/file?path=" + quote(path, safe=""))
    )


@app.post("/api/idle/wishes/{wish_id}", dependencies=[Depends(_write_guard)])
async def idle_decide(wish_id: int, request: Request) -> JSONResponse:
    return _relay(
        await _brain(
            "POST",
            f"/api/idle/wishes/{wish_id}",
            await _json_body(request),
        )
    )


@app.post(
    "/api/idle/suggestions/{suggestion_id}",
    dependencies=[Depends(_write_guard)],
)
async def idle_suggestion(suggestion_id: int, request: Request) -> JSONResponse:
    return _relay(
        await _brain(
            "POST",
            f"/api/idle/suggestions/{suggestion_id}",
            await _json_body(request),
        )
    )


@app.delete("/api/idle/wishes/{wish_id}", dependencies=[Depends(_write_guard)])
async def idle_forget(wish_id: int) -> JSONResponse:
    return _relay(await _brain("DELETE", f"/api/idle/wishes/{wish_id}"))


@app.post("/api/idle/stop", dependencies=[Depends(_write_guard)])
async def idle_stop() -> JSONResponse:
    return _relay(await _brain("POST", "/api/idle/stop"))


# --- importing skills from a git address: look first, then install the ones chosen ---------------------

SKILL_IMPORT_TIMEOUT_S = (
    240.0  # a clone may take 3 minutes (the brain gives up at 180 s)
)
_IMPORT_ID = re.compile(r"^[a-z0-9_]{6,16}$")


@app.post("/api/skill-import/preview", dependencies=[Depends(_write_guard)])
async def skill_import_preview(request: Request) -> JSONResponse:
    return _relay(
        await _brain(
            "POST",
            "/api/skills/import/preview",
            await _json_body(request),
            timeout=SKILL_IMPORT_TIMEOUT_S,
        )
    )


@app.post("/api/skill-import/install", dependencies=[Depends(_write_guard)])
async def skill_import_install(request: Request) -> JSONResponse:
    return _relay(
        await _brain(
            "POST",
            "/api/skills/import",
            await _json_body(request),
            timeout=SKILL_IMPORT_TIMEOUT_S,
        )
    )


@app.post("/api/skill-updates/check", dependencies=[Depends(_write_guard)])
async def skill_updates_check() -> JSONResponse:
    return _relay(
        await _brain(
            "POST",
            "/api/skills/updates/check",
            {},
            timeout=SKILL_IMPORT_TIMEOUT_S,
        )
    )


@app.post("/api/skill-updates/preview", dependencies=[Depends(_write_guard)])
async def skill_updates_preview(request: Request) -> JSONResponse:
    return _relay(
        await _brain(
            "POST",
            "/api/skills/updates/preview",
            await _json_body(request),
            timeout=SKILL_IMPORT_TIMEOUT_S,
        )
    )


@app.get("/api/skill-settings")
async def skill_settings(skill: str) -> JSONResponse:
    if not 0 < len(skill) <= 200:
        raise HTTPException(400, "no such skill")
    return _relay(
        await _brain(
            "GET", f"/api/skills/settings?{urlencode({'skill': skill})}"
        )
    )


@app.post("/api/skill-settings", dependencies=[Depends(_write_guard)])
async def skill_setting(request: Request) -> JSONResponse:
    return _relay(
        await _brain("POST", "/api/skills/settings", await _json_body(request))
    )


@app.get("/api/skill-hub/search")
async def skill_hub_search(
    q: str = "", cursor: str = "", safe: bool = True
) -> JSONResponse:
    if len(q) > 200 or len(cursor) > 2000:
        raise HTTPException(400, "too long")
    query = urlencode(
        {"hub": "clawhub", "q": q, "cursor": cursor, "safe": str(safe).lower()}
    )
    return _relay(
        await _brain("GET", f"/api/skills/hub/search?{query}", timeout=60.0)
    )


@app.get("/api/skill-import/{preview_id}/detail")
async def skill_import_detail(preview_id: str, skill: str) -> JSONResponse:
    if not _IMPORT_ID.match(preview_id):
        raise HTTPException(404, "no such list")
    if not 0 < len(skill) <= 300:
        raise HTTPException(400, "no such skill")
    return _relay(
        await _brain(
            "GET",
            f"/api/skills/import/{preview_id}/detail?{urlencode({'skill': skill})}",
        )
    )


@app.delete(
    "/api/skill-import/{preview_id}", dependencies=[Depends(_write_guard)]
)
async def skill_import_discard(preview_id: str) -> JSONResponse:
    if not _IMPORT_ID.match(preview_id):
        raise HTTPException(404, "no such list")
    return _relay(await _brain("DELETE", f"/api/skills/import/{preview_id}"))


# --- agent tasks: seen here, and stopped; never started from this page -----------------------------

_TASK_ID = re.compile(r"^task_[0-9a-f]{8}$")


@app.get("/api/agent-tasks")
async def agent_tasks() -> JSONResponse:
    return _relay(await _brain("GET", "/api/tasks"))


@app.get("/api/agent-tasks/{task_id}")
async def agent_task(task_id: str) -> JSONResponse:
    if not _TASK_ID.match(task_id):
        raise HTTPException(404, "no such task")
    return _relay(await _brain("GET", f"/api/tasks/{task_id}"))


@app.post(
    "/api/agent-tasks/{task_id}/cancel", dependencies=[Depends(_write_guard)]
)
async def agent_task_cancel(task_id: str) -> JSONResponse:
    if not _TASK_ID.match(task_id):
        raise HTTPException(404, "no such task")
    return _relay(await _brain("POST", f"/api/tasks/{task_id}/cancel"))


_PLAN_ID = re.compile(r"^plan_[0-9a-f]{8}$")


@app.get("/api/agent-plans")
async def agent_plans() -> JSONResponse:
    return _relay(await _brain("GET", "/api/plans"))


@app.get("/api/agent-plans/{plan_id}")
async def agent_plan(plan_id: str) -> JSONResponse:
    if not _PLAN_ID.match(plan_id):
        raise HTTPException(404, "no such plan")
    return _relay(await _brain("GET", f"/api/plans/{plan_id}"))


@app.post(
    "/api/agent-plans/{plan_id}/cancel", dependencies=[Depends(_write_guard)]
)
async def agent_plan_cancel(plan_id: str) -> JSONResponse:
    if not _PLAN_ID.match(plan_id):
        raise HTTPException(404, "no such plan")
    return _relay(await _brain("POST", f"/api/plans/{plan_id}/cancel"))


# --- settings (brain/config_editor.py): the graphical alternative to editing config.toml -----------
# These routes read and write the config file themselves, not through the brain, so they still
# work when the brain is down (a broken config is when this page is most needed). The brain's
# own config watcher picks the new file up. Secrets are never returned.

BRAIN_UNIT = "deskmate-brain.service"
BRAIN_TASK = "deskmate-brain"  # Windows Task Scheduler task name (no suffix)


def _config_path() -> Path:
    return _default_config_path()


def _config_error(exc: config_editor.ConfigEditError) -> HTTPException:
    return HTTPException(
        409 if isinstance(exc, config_editor.ConfigConflict) else 422, str(exc)
    )


@app.get("/api/config/get")
async def config_get() -> dict:
    try:
        return await asyncio.to_thread(config_editor.describe, _config_path())
    except config_editor.ConfigEditError as exc:
        raise _config_error(exc) from None


@app.put("/api/config/save", dependencies=[Depends(_write_guard)])
async def config_save(request: Request) -> dict:
    body = await _json_body(request)
    changes, base = body.get("changes"), body.get("hash")
    if not isinstance(changes, list) or not isinstance(base, str):
        raise HTTPException(400, "changes (a list) and hash are needed")
    try:
        return await asyncio.to_thread(
            config_editor.apply, _config_path(), changes, base
        )
    except config_editor.ConfigEditError as exc:
        raise _config_error(exc) from None


@app.post("/api/config/restore", dependencies=[Depends(_write_guard)])
async def config_restore() -> dict:
    try:
        return await asyncio.to_thread(
            config_editor.restore_backup, _config_path()
        )
    except config_editor.ConfigEditError as exc:
        raise _config_error(exc) from None


# --- first-run LLM setup (brain/llm_setup.py) --------------------------------------------------
# A guided, narrower counterpart to the settings page above: the one place allowed to accept a
# real local-server or cloud key from the browser, since config_editor.py deliberately keeps
# every secret-named field out of its own generic patch mechanism (see its own docstring).


@app.get("/api/llm-setup/status")
async def llm_setup_status() -> dict:
    return {"needs_setup": llm_setup.needs_setup(_settings())}


@app.post("/api/llm-setup/test", dependencies=[Depends(_write_guard)])
async def llm_setup_test(request: Request) -> dict:
    """Builds the real client and sends one throwaway request; saves nothing."""
    body = await _json_body(request)
    mode = body.get("mode")
    if mode == "local":
        return await llm_setup.test_local(
            base_url=str(body.get("base_url", "")),
            model=str(body.get("model", "")),
            api_key=str(body.get("api_key", "")),
        )
    if mode == "cloud":
        return await llm_setup.test_cloud(
            provider_type=str(body.get("provider_type", "")),
            base_url=str(body.get("base_url", "")),
            model=str(body.get("model", "")),
            api_key=str(body.get("api_key", "")),
        )
    raise HTTPException(400, "mode must be 'local' or 'cloud'")


@app.put("/api/llm-setup/save", dependencies=[Depends(_write_guard)])
async def llm_setup_save(request: Request) -> dict:
    body = await _json_body(request)
    mode, base = body.get("mode"), body.get("hash")
    if not isinstance(base, str):
        raise HTTPException(400, "hash is needed")
    try:
        if mode == "local":
            return await asyncio.to_thread(
                llm_setup.save_local,
                _config_path(),
                base,
                base_url=str(body.get("base_url", "")),
                model=str(body.get("model", "")),
                api_key=str(body.get("api_key", "")),
            )
        if mode == "cloud":
            return await asyncio.to_thread(
                llm_setup.save_cloud,
                _config_path(),
                base,
                name=str(body.get("name", "")),
                provider_type=str(body.get("provider_type", "")),
                base_url=str(body.get("base_url", "")),
                model=str(body.get("model", "")),
                api_key=str(body.get("api_key", "")),
            )
    except config_editor.ConfigEditError as exc:
        raise _config_error(exc) from None
    raise HTTPException(400, "mode must be 'local' or 'cloud'")


# --- sidecar setup (status_page/resources_setup.py) -----------------------------------------------
# A guided counterpart to the Settings page for the one thing its generic editor cannot do: adding
# a brand-new [status.resources.sources.<name>] or retiring one. Once a source exists, the Settings
# page already edits its url/token/timeout_s (brain/config_editor.py expands the dict into groups).

_RESOURCE_SOURCE_NAME = re.compile(r"^[A-Za-z0-9_-]{1,40}$")


@app.post("/api/resources-setup/test", dependencies=[Depends(_write_guard)])
async def resources_setup_test(request: Request) -> dict:
    """One real GET /samples against the candidate; saves nothing."""
    body = await _json_body(request)
    return await resources_setup.test_source(
        url=str(body.get("url", "")),
        token=str(body.get("token", "")),
        timeout_s=float(body.get("timeout_s") or 5.0),
    )


@app.put("/api/resources-setup/save", dependencies=[Depends(_write_guard)])
async def resources_setup_save(request: Request) -> dict:
    body = await _json_body(request)
    base = body.get("hash")
    if not isinstance(base, str):
        raise HTTPException(400, "hash is needed")
    try:
        return await asyncio.to_thread(
            resources_setup.save_source,
            _config_path(),
            base,
            name=str(body.get("name", "")),
            url=str(body.get("url", "")),
            token=str(body.get("token", "")),
            timeout_s=float(body.get("timeout_s") or 5.0),
        )
    except config_editor.ConfigEditError as exc:
        raise _config_error(exc) from None


@app.delete("/api/resources-setup/{name}", dependencies=[Depends(_write_guard)])
async def resources_setup_remove(name: str, config_hash: str) -> dict:
    if not _RESOURCE_SOURCE_NAME.match(name):
        raise HTTPException(404, "no such source")
    try:
        return await asyncio.to_thread(
            resources_setup.remove_source,
            _config_path(),
            config_hash,
            name=name,
        )
    except config_editor.ConfigEditError as exc:
        raise _config_error(exc) from None


@app.post("/api/config/restart-brain", dependencies=[Depends(_write_guard)])
async def config_restart_brain() -> dict:
    """Restarts the brain so settings read at startup apply. The unit is fixed, nothing from the
    request reaches the command."""
    if os.name == "nt":
        code, out = await _run_ps(
            f"Stop-ScheduledTask -TaskName '{BRAIN_TASK}' -ErrorAction SilentlyContinue; "
            "Start-Sleep -Milliseconds 500; "
            f"Start-ScheduledTask -TaskName '{BRAIN_TASK}'",
            timeout=60.0,
        )
    else:
        code, out = await _run(
            "systemctl", "--user", "restart", BRAIN_UNIT, timeout=60.0
        )
    if code != 0:
        raise HTTPException(500, f"the brain did not restart: {out or code}")
    return {"restarted": True}


# --- language settings (brain/language_settings.py) ---------------------------------------------
# Relays to the brain, which validates, saves to the deploy directory (never config.toml) and
# applies the change live.


@app.get("/api/language/settings")
async def language_settings_get() -> JSONResponse:
    return _relay(await _brain("GET", "/language/settings"))


@app.put("/api/language/settings", dependencies=[Depends(_write_guard)])
async def language_settings_save(request: Request) -> JSONResponse:
    return _relay(
        await _brain("PUT", "/language/settings", await _json_body(request))
    )


@app.delete("/api/language/settings", dependencies=[Depends(_write_guard)])
async def language_settings_reset() -> JSONResponse:
    return _relay(await _brain("DELETE", "/language/settings"))


@app.put("/api/language/pin", dependencies=[Depends(_write_guard)])
async def language_pin(request: Request) -> JSONResponse:
    return _relay(
        await _brain("PUT", "/language/pin", await _json_body(request))
    )


# --- personalities (docs/ADR_PERSONALITY_PROFILES.md) ---------------------------------------------
# Relays to the brain, which owns the profiles (validates, saves, loads). The page reads the saved
# picture straight from the deploy directory, like the Looks pictures.

_PROFILE_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")


def _profile_id(profile_id: str) -> str:
    if not _PROFILE_ID.match(profile_id):
        raise HTTPException(404, "no such personality")
    return profile_id


@app.get("/api/personalities")
async def personalities_list() -> JSONResponse:
    return _relay(await _brain("GET", "/personalities"))


@app.get("/api/personalities/engines")
async def personalities_engines() -> JSONResponse:
    return _relay(await _brain("GET", "/personalities/engines"))


_ENGINE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


@app.get("/api/personalities/engines/{name}/settings")
async def personalities_engine_settings(name: str) -> JSONResponse:
    """What one engine says it accepts, for the Voice section's controls."""
    if not _ENGINE_NAME.match(name):
        raise HTTPException(404, "no such engine")
    return _relay(
        await _brain("GET", f"/personalities/engines/{name}/settings")
    )


VOICE_PREVIEW_TIMEOUT_S = 90.0  # a CPU engine can take a while for one sentence


@app.post(
    "/api/personalities/voice/preview", dependencies=[Depends(_write_guard)]
)
async def personalities_voice_preview(request: Request) -> Response:
    """Speak a line with the draft voice; the audio comes back for the page to play. It only
    asks the brain to synthesize: nothing is saved."""
    body = await _json_body(request)
    _profile_id(str(body.get("id", "")))
    response = await _brain(
        "POST",
        "/personalities/voice/preview",
        body,
        timeout=VOICE_PREVIEW_TIMEOUT_S,
    )
    if response.status_code != 200:
        return _relay(response)
    return Response(
        response.content,
        media_type="audio/wav",
        headers={
            "Cache-Control": "no-store",
            "X-Voice-Engine": response.headers.get("X-Voice-Engine", ""),
        },
    )


@app.get("/api/personalities/{profile_id}/picture.png")
async def personality_picture(profile_id: str):
    path = (
        _settings().deploy_dir
        / "personalities"
        / _profile_id(profile_id)
        / "thumbnail.png"
    )
    if not path.is_file():
        raise HTTPException(404, "no picture")
    return FileResponse(path, media_type="image/png", headers=NO_CACHE)


@app.post(
    "/api/personalities/{profile_id}/animations",
    dependencies=[Depends(_write_guard)],
)
async def personality_animations(profile_id: str) -> JSONResponse:
    return _relay(
        await _brain(
            "POST", f"/personalities/{_profile_id(profile_id)}/animations"
        )
    )


@app.get("/api/personalities/{profile_id}/voice.wav")
async def personality_voice_sample(profile_id: str):
    """The saved reference voice, for the page to play."""
    path = (
        _settings().deploy_dir
        / "personalities"
        / _profile_id(profile_id)
        / "voice"
        / "reference.wav"
    )
    if not path.is_file():
        raise HTTPException(404, "no voice sample")
    return FileResponse(path, media_type="audio/wav", headers=NO_CACHE)


@app.get("/api/personalities/{profile_id}/export")
async def personality_export(profile_id: str) -> Response:
    """A personality as a file to keep or share: the brain builds it, this hands it over."""
    response = await _brain(
        "GET", f"/personalities/{_profile_id(profile_id)}/export"
    )
    if response.status_code != 200:
        return _relay(response)
    return Response(
        response.content,
        media_type="application/zip",
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": response.headers.get(
                "Content-Disposition", 'attachment; filename="personality.zip"'
            ),
        },
    )


@app.post(
    "/api/personalities/import/inspect", dependencies=[Depends(_write_guard)]
)
async def personalities_import_inspect(request: Request) -> JSONResponse:
    """What importing a file would make; nothing is written."""
    return _relay(
        await _brain(
            "POST", "/personalities/import/inspect", await _json_body(request)
        )
    )


@app.post("/api/personalities/import", dependencies=[Depends(_write_guard)])
async def personalities_import(request: Request) -> JSONResponse:
    """Clone a personality from a file, with the speech engines the user chose for it."""
    return _relay(
        await _brain("POST", "/personalities/import", await _json_body(request))
    )


@app.get("/api/personalities/{profile_id}")
async def personalities_get(profile_id: str) -> JSONResponse:
    return _relay(
        await _brain("GET", f"/personalities/{_profile_id(profile_id)}")
    )


@app.post("/api/personalities", dependencies=[Depends(_write_guard)])
async def personalities_create(request: Request) -> JSONResponse:
    return _relay(
        await _brain("POST", "/personalities", await _json_body(request))
    )


@app.post("/api/personalities/save", dependencies=[Depends(_write_guard)])
async def personalities_save_active() -> JSONResponse:
    return _relay(await _brain("POST", "/personalities/save"))


@app.put(
    "/api/personalities/{profile_id}", dependencies=[Depends(_write_guard)]
)
async def personalities_update(
    profile_id: str, request: Request
) -> JSONResponse:
    return _relay(
        await _brain(
            "PUT",
            f"/personalities/{_profile_id(profile_id)}",
            await _json_body(request),
        )
    )


@app.put(
    "/api/personalities/{profile_id}/voice",
    dependencies=[Depends(_write_guard)],
)
async def personalities_voice(
    profile_id: str, request: Request
) -> JSONResponse:
    return _relay(
        await _brain(
            "PUT",
            f"/personalities/{_profile_id(profile_id)}/voice",
            await _json_body(request),
        )
    )


@app.post(
    "/api/personalities/{profile_id}/load", dependencies=[Depends(_write_guard)]
)
async def personalities_load(profile_id: str) -> JSONResponse:
    return _relay(
        await _brain("POST", f"/personalities/{_profile_id(profile_id)}/load")
    )


@app.delete(
    "/api/personalities/{profile_id}", dependencies=[Depends(_write_guard)]
)
async def personalities_delete(profile_id: str) -> JSONResponse:
    return _relay(
        await _brain("DELETE", f"/personalities/{_profile_id(profile_id)}")
    )


# --- model settings (the second writing page; docs/ADR_MODEL_SETTINGS_PAGE.md) ------
# Every route is a relay to the brain, which validates and writes. A body is named by id; the
# brain turns it into files, so no path is accepted here. The preview routes of Build serve the
# alignment sheet's picture.


@app.get("/api/model-settings/models")
async def model_settings_models() -> JSONResponse:
    return _relay(await _brain("GET", "/appearance/model-settings/models"))


@app.get("/api/model-settings/get")
async def model_settings_get(body: str) -> JSONResponse:
    return _relay(
        await _brain(
            "GET", "/appearance/model-settings?" + urlencode({"body": body})
        )
    )


@app.post("/api/model-settings/validate", dependencies=[Depends(_write_guard)])
async def model_settings_validate(request: Request) -> JSONResponse:
    return _relay(
        await _brain(
            "POST",
            "/appearance/model-settings/validate",
            await _json_body(request),
        )
    )


@app.put("/api/model-settings/save", dependencies=[Depends(_write_guard)])
async def model_settings_save(request: Request) -> JSONResponse:
    return _relay(
        await _brain(
            "PUT", "/appearance/model-settings", await _json_body(request)
        )
    )


@app.delete("/api/model-settings/stale", dependencies=[Depends(_write_guard)])
async def model_settings_stale(body: str) -> JSONResponse:
    return _relay(
        await _brain(
            "DELETE",
            "/appearance/model-settings/stale?" + urlencode({"body": body}),
        )
    )


@app.put("/api/model-settings/hold", dependencies=[Depends(_write_guard)])
async def model_settings_hold(request: Request) -> JSONResponse:
    return _relay(
        await _brain(
            "PUT", "/appearance/model-settings/hold", await _json_body(request)
        )
    )


@app.put("/api/model-settings/credits", dependencies=[Depends(_write_guard)])
async def model_settings_credits(request: Request) -> JSONResponse:
    return _relay(
        await _brain(
            "PUT",
            "/appearance/model-settings/credits",
            await _json_body(request),
        )
    )


@app.put("/api/model-settings/face", dependencies=[Depends(_write_guard)])
async def model_settings_face(request: Request) -> JSONResponse:
    return _relay(
        await _brain(
            "PUT", "/appearance/model-settings/face", await _json_body(request)
        )
    )


@app.post("/api/model-settings/alignment", dependencies=[Depends(_write_guard)])
async def model_settings_alignment(request: Request) -> JSONResponse:
    """A throwaway build with one item in every socket, using settings that are not saved."""
    return _relay(
        await _brain(
            "POST",
            "/appearance/model-settings/alignment",
            await _json_body(request),
        )
    )


@app.post("/api/model-settings/rebuild", dependencies=[Depends(_write_guard)])
async def model_settings_rebuild(request: Request) -> JSONResponse:
    """Rebuild the current look so a saved change reaches it (a new version)."""
    return _relay(
        await _brain(
            "POST",
            "/appearance/model-settings/rebuild",
            await _json_body(request),
        )
    )


# --- mood / trait history ----------------------------------------------------------

MAX_POINTS_PER_SERIES = 600


def _history(settings: Settings, kind: str, hours: float) -> dict:
    path = settings.personality_db_path
    since = time.time() - hours * 3600.0
    series: dict[str, list[list[float]]] = {}
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1.0)
        try:
            rows = conn.execute(
                "SELECT ts, name, value FROM personality_history WHERE kind = ? AND ts >= ? ORDER BY ts",
                (kind, since),
            ).fetchall()
            # The newest point *before* the window anchors the left edge so a
            # quiet stretch still draws a line instead of nothing.
            anchors = conn.execute(
                "SELECT name, value FROM personality_history WHERE kind = ? AND ts < ? AND ts = "
                "(SELECT MAX(ts) FROM personality_history h WHERE h.kind = ? AND h.name = personality_history.name AND h.ts < ?)",
                (kind, since, kind, since),
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return {"kind": kind, "since": since, "series": {}}
    for name, value in anchors:
        series.setdefault(name, []).append([since, value])
    for ts, name, value in rows:
        series.setdefault(name, []).append([ts, value])
    for name, points in series.items():
        if len(points) > MAX_POINTS_PER_SERIES:
            step = len(points) / MAX_POINTS_PER_SERIES
            series[name] = [
                points[int(i * step)] for i in range(MAX_POINTS_PER_SERIES)
            ] + [points[-1]]
    return {"kind": kind, "since": since, "now": time.time(), "series": series}


@app.get("/api/history")
async def history(kind: str = "mood", hours: float = 24.0) -> dict:
    if kind not in ("mood", "traits"):
        raise HTTPException(400, "kind must be mood or traits")
    return await asyncio.to_thread(
        _history, _settings(), kind, min(max(hours, 0.1), 24 * 30)
    )


@app.get("/api/resources")
async def resource_history(metric: str = "anon", hours: float = 6.0) -> dict:
    if metric not in resources.METRICS:
        raise HTTPException(
            400, "metric must be one of " + ", ".join(resources.METRICS)
        )
    settings = _settings()
    return await asyncio.to_thread(
        resources.history,
        resources.db_path(settings.workspace_dir),
        metric,
        min(max(hours, 0.1), settings.status.resources.retention_days * 24),
    )


class _RevalidatingStaticFiles(StaticFiles):
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


def _login_page(error: str = "", status_code: int = 200) -> HTMLResponse:
    page = (STATIC_DIR / "login.html").read_text(encoding="utf-8")
    if error:
        page = page.replace("<!-- error -->", f'<p role="alert">{error}</p>')
    return HTMLResponse(page, status_code=status_code, headers=NO_CACHE)


@app.get(LOGIN_PATH, response_class=HTMLResponse)
async def login_form() -> HTMLResponse:
    return _login_page()


@app.post(LOGIN_PATH)
async def login(request: Request) -> Response:
    """Swaps the access token, typed once, for a long-lived cookie."""
    if (
        request.headers.get("origin", "")
        != f"http://{request.headers.get('host', '')}"
    ):
        raise HTTPException(403, "bad origin")
    if (
        not 0
        < int(request.headers.get("content-length") or 0)
        <= MAX_LOGIN_BODY
    ):
        raise HTTPException(413, "bad size")
    form = parse_qs((await request.body()).decode(errors="replace"))
    token = _token()
    if not auth.matches(form.get("token", [""])[0].strip(), token):
        return _login_page("That is not the access token.", 401)
    response = RedirectResponse("/", status_code=303)
    response.set_cookie(
        _cookie_name(),
        auth.session_value(token),
        max_age=SESSION_MAX_AGE_S,
        httponly=True,
        samesite="strict",
    )
    return response


@app.get("/", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    return HTMLResponse(
        (STATIC_DIR / "index.html").read_text(encoding="utf-8"),
        headers=NO_CACHE,
    )


# css/ and js/ (ES modules). Mounted last so it never shadows an /api route; the
# Host-header middleware above covers it too.
app.mount(
    "/static", _RevalidatingStaticFiles(directory=STATIC_DIR), name="static"
)


def main() -> None:
    from brain.logsetup import configure_logging

    settings = _settings()
    configure_logging("status")

    class _Server(uvicorn.Server):
        async def shutdown(self, sockets=None) -> None:
            _stopping.set()  # lets the open streams finish, so that uvicorn can stop at once
            await super().shutdown(sockets=sockets)

    _Server(
        uvicorn.Config(
            app,
            host=settings.status.host,
            port=settings.status.port,
            log_level="warning",
            timeout_graceful_shutdown=5,  # whatever is still open after this is closed
        )
    ).run()


if __name__ == "__main__":
    main()
