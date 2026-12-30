"""The access token (brain/auth.py), and that the brain and the Admin app insist on it."""

from __future__ import annotations

import os
import stat

import pytest
from fastapi.routing import APIRoute, APIWebSocketRoute
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from brain import auth
from brain.config import Settings
from brain.main import app as brain_app
from status_page import app as status_app

ADMIN = "http://127.0.0.1:8780"


def _settings(tmp_path, **server) -> Settings:
    return Settings.model_validate(
        {
            "storage": {
                "workspace_dir": str(tmp_path / "ws"),
                "deploy_dir": str(tmp_path),
            },
            "llm": {
                "local": {"base_url": "http://127.0.0.1:1/v1", "model": "m"}
            },
            "server": server,
        }
    )


# --- the token file --------------------------------------------------------------


def test_the_token_is_made_once_and_readable_only_by_the_user(tmp_path):
    settings = _settings(tmp_path)
    first = auth.load_or_create_token(settings)
    path = auth.token_path(settings)
    assert len(first) >= auth.MIN_TOKEN_CHARS
    if (
        os.name != "nt"
    ):  # Windows has no POSIX mode bits to check (ADR_WINDOWS_PORT.md 2.6)
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert auth.load_or_create_token(settings) == first
    assert list(path.parent.iterdir()) == [path]  # no scratch file left


@pytest.mark.skipif(
    os.name == "nt",
    reason="Windows has no POSIX mode bits to loosen or tighten",
)
def test_loose_permissions_are_tightened_and_a_useless_file_is_refused(
    tmp_path,
):
    settings = _settings(tmp_path)
    auth.load_or_create_token(settings)
    path = auth.token_path(settings)
    path.chmod(0o644)
    auth.load_or_create_token(settings)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    path.write_text("short\n")
    with pytest.raises(auth.AuthError, match="delete it"):
        auth.load_or_create_token(settings)


def test_where_the_token_is_kept(tmp_path, monkeypatch):
    monkeypatch.delenv(auth.TOKEN_FILE_ENV)
    if (
        os.name != "nt"
    ):  # XDG_CONFIG_HOME is a Linux-only override (ADR_WINDOWS_PORT.md 2.6)
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
        assert (
            auth.token_path(_settings(tmp_path))
            == tmp_path / "xdg/deskmate/auth_token"
        )
    configured = _settings(tmp_path, auth_token_file=str(tmp_path / "mine"))
    assert auth.token_path(configured) == tmp_path / "mine"
    monkeypatch.setenv(auth.TOKEN_FILE_ENV, str(tmp_path / "env"))
    assert auth.token_path(configured) == tmp_path / "env"


@pytest.mark.parametrize(
    "header", ["", "Bearer", "Bearer wrong", "Basic right", "right", "Bearer é"]
)
def test_only_the_right_bearer_token_is_accepted(header):
    assert not auth.is_authorized(header, "right")
    assert auth.is_authorized("Bearer right", "right")
    assert not auth.is_authorized("Bearer ", "")


def test_a_changed_file_takes_effect_at_once_and_a_bad_one_is_ignored(tmp_path):
    path = tmp_path / "token"
    source = auth.TokenSource(path)
    first = source.current()
    path.write_text("n" * 40 + "\n")
    assert source.current() == "n" * 40 != first
    for useless in ("", "short\n"):
        path.write_text(useless)
        assert source.current() == "n" * 40
    path.write_text("m" * 40)
    assert source.current() == "m" * 40
    path.unlink()
    made = source.current()
    assert (
        made not in (first, "m" * 40)
        and path.read_text(encoding="utf-8").strip() == made
    )
    other = tmp_path / "other"
    other.write_text("o" * 40)
    source.path = other  # config.toml now names another file
    assert source.current() == "o" * 40


def test_a_bad_file_at_start_up_is_an_error(tmp_path):
    (tmp_path / "token").write_text("short")
    with pytest.raises(auth.AuthError):
        auth.TokenSource(tmp_path / "token")


def test_the_command_works_where_the_services_variables_are_not_set(
    tmp_path, monkeypatch, capsys
):
    config = tmp_path / "config.toml"
    config.write_text(
        "[status]\nport = 9123\n"
        '[status.resources.sources.box]\nurl = "http://x"\ntoken = "env:NOT_SET_HERE"\n'
    )
    monkeypatch.setenv("DESKMATE_CONFIG_FILE", str(config))
    auth.main()
    out = capsys.readouterr().out
    assert auth.load_or_create_token(_settings(tmp_path)) in out
    assert "http://127.0.0.1:9123/login" in out


# --- the brain -------------------------------------------------------------------


def _brain_client(monkeypatch, token: str = "t" * 43) -> TestClient:
    """The real app without its start-up: the token check comes before anything else."""
    state = type("State", (), {"auth_token": token})()
    monkeypatch.setattr(brain_app.state, "deskmate", state, raising=False)
    return TestClient(brain_app)


def test_every_brain_route_but_health_needs_the_token(monkeypatch):
    client = _brain_client(monkeypatch)
    checked = 0
    for route in brain_app.routes:
        path = getattr(route, "path", "")
        if isinstance(route, APIWebSocketRoute):
            for headers in ({}, auth.bearer_headers("wrong")):
                with (
                    pytest.raises(WebSocketDisconnect),
                    client.websocket_connect(path, headers=headers),
                ):
                    pass
        elif path != "/health":
            methods = getattr(route, "methods", None) or {"GET"}
            for method in methods:
                url = path.replace("{", "").replace("}", "")
                assert client.request(method, url).status_code == 401, (
                    method,
                    path,
                )
        checked += isinstance(route, (APIRoute, APIWebSocketRoute))
    assert checked > 30


def test_health_without_the_token_says_only_that_the_brain_is_up(monkeypatch):
    r = _brain_client(monkeypatch).get("/health")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


def test_nothing_is_let_through_before_the_brain_is_ready(monkeypatch):
    client = _brain_client(monkeypatch, token="")
    assert (
        client.get(
            "/api/status", headers={"Authorization": "Bearer "}
        ).status_code
        == 401
    )


# --- the Admin app ---------------------------------------------------------------


@pytest.fixture
def admin(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    monkeypatch.setattr(status_app, "_settings", lambda: settings)
    return TestClient(
        status_app.app, base_url=ADMIN
    ), auth.load_or_create_token(settings)


def _sign_in(client, token, origin=ADMIN):
    return client.post(
        "/login",
        data={"token": token},
        headers={"origin": origin},
        follow_redirects=False,
    )


def test_a_visitor_is_sent_to_sign_in_and_can_read_nothing(admin):
    client, _ = admin
    r = client.get("/", follow_redirects=False)
    assert (r.status_code, r.headers["location"]) == (303, "/login")
    assert "Access token" in client.get("/login").text
    assert client.get("/static/css/base.css").status_code == 200
    for route in status_app.app.routes:
        if isinstance(route, APIRoute) and route.path not in ("/", "/login"):
            url = route.path.replace("{", "").replace("}", "")
            for method in route.methods or ():
                assert client.request(method, url).status_code == 401, (
                    method,
                    route.path,
                )


def test_signing_in_once_is_enough(admin):
    client, token = admin
    r = _sign_in(client, f"  {token}\n")
    assert (r.status_code, r.headers["location"]) == (303, "/")
    cookie = r.headers["set-cookie"].lower()
    assert (
        "httponly" in cookie
        and "samesite=strict" in cookie
        and "max-age=" in cookie
    )
    assert token.lower() not in cookie
    assert "Deskmate Admin" in client.get("/").text
    assert client.get("/api/looks").status_code == 200


def test_a_wrong_token_or_a_foreign_page_signs_nobody_in(admin):
    client, token = admin
    r = _sign_in(client, "wrong")
    assert r.status_code == 401 and "set-cookie" not in r.headers
    assert (
        _sign_in(client, token, origin="http://evil.example").status_code == 403
    )
    assert client.get("/", follow_redirects=False).status_code == 303


@pytest.mark.parametrize("change", ["delete", "write"])
def test_a_new_token_signs_every_browser_out_without_a_restart(admin, change):
    client, token = admin
    _sign_in(client, token)
    assert client.get("/", follow_redirects=False).status_code == 200
    path = auth.token_path(status_app._settings())
    if change == "delete":
        path.unlink()
    else:
        path.write_text("w" * 40)
    assert client.get("/", follow_redirects=False).status_code == 303
    assert _sign_in(client, token).status_code == 401
    assert _sign_in(client, path.read_text(encoding="utf-8")).status_code == 303
