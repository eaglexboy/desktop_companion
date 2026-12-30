"""Who may talk to the brain and the Admin app: whoever holds the access token.

    python -m brain.auth      # shows the token (creating it if needed) and where it is kept

One random token in a file only the user can read. The brain wants it on every
request and WebSocket connection (`Authorization: Bearer <token>`); the overlay
and the Admin app read the file themselves. The user types it into the Admin
app's sign-in page in each browser, which then keeps a cookie derived from it.

A changed file takes effect without a restart: browsers must sign in again and
open connections are closed. Write your own token into the file (at least 32
characters), or delete the file to have a new one made.

This keeps out web pages, other users of the machine and sandboxed skills. It
does not keep out an unsandboxed program running as the same user, which can
read the file.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
import stat
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

from brain.config import (
    ServerConfig,
    Settings,
    StatusConfig,
    _default_config_path,
    deskmate_config_dir,
)

# Read by the overlay as well (overlay/src/ipc_client.cpp), as is the default below.
TOKEN_FILE_ENV = "DESKMATE_AUTH_TOKEN_FILE"
TOKEN_BYTES = 32
MIN_TOKEN_CHARS = 32
_SESSION_LABEL = b"deskmate-admin-session"
RECHECK_S = 2.0  # how soon open connections notice a changed token

logger = logging.getLogger("deskmate.auth")


class AuthError(RuntimeError):
    """The token file cannot be used."""


def _token_file(server: ServerConfig) -> Path:
    chosen = os.environ.get(TOKEN_FILE_ENV) or server.auth_token_file
    if chosen:
        return Path(chosen).expanduser()
    return deskmate_config_dir() / "auth_token"


def token_path(settings: Settings) -> Path:
    """$DESKMATE_AUTH_TOKEN_FILE, else `[server] auth_token_file`, else
    `auth_token` in the user's deskmate config directory."""
    return _token_file(settings.server)


def _create(path: Path) -> None:
    """Writes a new token unless someone else just has: the services start together."""
    path.parent.mkdir(parents=True, exist_ok=True)
    scratch = path.with_name(f".{path.name}.{secrets.token_hex(8)}")
    fd = os.open(scratch, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(secrets.token_urlsafe(TOKEN_BYTES) + "\n")
        try:
            os.link(scratch, path)  # appears complete or not at all
        except FileExistsError:
            pass
    finally:
        scratch.unlink()


def load_or_create_token(settings: Settings) -> str:
    return _read_or_create(token_path(settings))


def _read_or_create(path: Path) -> str:
    try:
        if not path.exists():
            _create(path)
        if stat.S_IMODE(path.stat().st_mode) & 0o077:
            path.chmod(0o600)
        token = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise AuthError(
            f"cannot use the access token file {path}: {exc}"
        ) from exc
    if len(token) < MIN_TOKEN_CHARS or not token.isascii():
        raise AuthError(
            f"the access token file {path} is not usable; delete it to make a new one"
        )
    return token


class TokenSource:
    """The token as it is now: the file is read again whenever it changes.

    As with config.toml, a change that cannot be used (an empty or short file) is
    logged and the last good token stays in force. A deleted file gets a new one.
    """

    def __init__(self, path: Path) -> None:
        self.path = path  # may be reassigned when the config names another file
        self._token = _read_or_create(
            path
        )  # a bad file at start-up is an error
        self._seen = self._stamp()

    def _stamp(self) -> tuple[Any, ...] | None:
        try:
            st = self.path.stat()
        except OSError:
            return None
        return (self.path, st.st_ino, st.st_mtime_ns, st.st_size, st.st_mode)

    def current(self) -> str:
        stamp = self._stamp()
        if stamp is None or stamp != self._seen:
            try:
                self._token = _read_or_create(self.path)
                self._seen = self._stamp()
            except AuthError as exc:
                self._seen = stamp  # complain once for each change
                logger.warning("%s; still using the previous token", exc)
        return self._token


def matches(offered: str, expected: str) -> bool:
    """Constant-time comparison; false for anything empty."""
    return bool(offered and expected) and hmac.compare_digest(
        offered.encode(), expected.encode()
    )


def bearer_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def is_authorized(authorization: str, token: str) -> bool:
    scheme, _, offered = authorization.partition(" ")
    return scheme.lower() == "bearer" and matches(offered.strip(), token)


def session_value(token: str) -> str:
    """The Admin app's cookie: proof of the token, without being it."""
    return hmac.new(token.encode(), _SESSION_LABEL, hashlib.sha256).hexdigest()


class RequireToken:
    """ASGI middleware: no HTTP request or WebSocket reaches the app without the
    token, apart from the paths in `open_paths`. `get_token` returning "" (not
    ready) lets nothing through."""

    def __init__(
        self,
        app: Any,
        *,
        get_token: Callable[[Any], str],
        open_paths: frozenset[str] = frozenset(),
    ) -> None:
        self._app = app
        self._get_token = get_token
        self._open = open_paths

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan" or (
            scope["type"] == "http" and scope["path"] in self._open
        ):
            await self._app(scope, receive, send)
            return
        headers = dict(scope.get("headers") or [])
        offered = headers.get(b"authorization", b"").decode("latin-1")
        if is_authorized(offered, self._get_token(scope)):
            await self._app(scope, receive, send)
        elif scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
        else:
            body = b'{"detail":"an access token is required"}'
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode()),
                        (b"www-authenticate", b"Bearer"),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})


def main() -> None:
    """Reads only the two settings it needs: the whole config does not validate in
    a plain shell when it refers to variables that only the services are given.
    """
    path = _default_config_path()
    try:
        raw = (
            tomllib.loads(path.read_text(encoding="utf-8"))
            if path.is_file()
            else {}
        )
        server = ServerConfig.model_validate(raw.get("server", {}))
        token_file = _token_file(server)
        token = _read_or_create(token_file)
    except (OSError, ValueError, AuthError) as exc:
        raise SystemExit(
            f"cannot show the access token ({path}): {exc}"
        ) from None
    port = raw.get("status", {}).get("port", StatusConfig().port)
    print(f"Access token (kept in {token_file}):\n\n    {token}\n")
    print(f"Sign in to the Admin app with it at http://127.0.0.1:{port}/login")


if __name__ == "__main__":
    main()
