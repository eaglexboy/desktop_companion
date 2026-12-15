"""Tests for status_page.resources_setup_cli: the console front door onto
status_page/resources_setup.py's test_source/save_source/remove_source, for
a machine with no browser."""

from __future__ import annotations

import json
import os
import tomllib

import pytest

from brain.config import Settings
from status_page import resources_setup_cli

CONFIG = """\
[general]
log_level = "INFO"

[storage]
workspace_dir = "/tmp/ws"
deploy_dir = "/tmp/deploy"

[llm.local]
base_url = "http://127.0.0.1:11434/v1"
model = "qwen2.5-14b"

[voice.tts]
volume = 1.0

[presence]
dbus_service_name = ""

[status.resources.sources.existing]
url = "http://127.0.0.1:8781"
"""


@pytest.fixture
def config_file(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(CONFIG)
    os.chmod(path, 0o600)
    return path


def _run(argv: list[str], capsys) -> dict:
    assert resources_setup_cli.main(argv) == 0
    return json.loads(capsys.readouterr().out)


# --- test: argument plumbing into resources_setup's real function --------------------------


def test_test_relays_an_ok_verdict(monkeypatch, capsys):
    async def fake_test_source(*, url, token="", timeout_s=5.0):
        assert url == "http://127.0.0.1:8781"
        assert token == "tok"
        return {"ok": True, "rows": 3, "system": True}

    monkeypatch.setattr(
        resources_setup_cli.resources_setup, "test_source", fake_test_source
    )
    result = _run(
        [
            "test",
            "--url",
            "http://127.0.0.1:8781",
            "--token",
            "tok",
        ],
        capsys,
    )
    assert result == {"ok": True, "rows": 3, "system": True}


def test_test_relays_a_failure_verdict_not_a_traceback(monkeypatch, capsys):
    async def fake_test_source(*, url, token="", timeout_s=5.0):
        return {"ok": False, "error": "URLError: refused"}

    monkeypatch.setattr(
        resources_setup_cli.resources_setup, "test_source", fake_test_source
    )
    result = _run(["test", "--url", "http://nope:1"], capsys)
    assert result == {"ok": False, "error": "URLError: refused"}


# --- save: a real write, not mocked ----------------------------------------------------------


def test_save_writes_real_values(config_file, capsys):
    result = _run(
        [
            "save",
            "--config",
            str(config_file),
            "--name",
            "llm-box",
            "--url",
            "http://10.0.0.5:8781",
            "--token",
            "sk-test",
        ],
        capsys,
    )
    assert result["ok"] is True
    raw = tomllib.loads(config_file.read_text())
    entry = raw["status"]["resources"]["sources"]["llm-box"]
    assert entry["url"] == "http://10.0.0.5:8781"
    assert entry["token"] == "sk-test"
    assert "existing" in raw["status"]["resources"]["sources"]  # untouched
    Settings.model_validate(raw)  # still a valid config


def test_save_reports_a_refusal_cleanly(config_file, monkeypatch, capsys):
    from brain.config_editor import ConfigEditError

    def fake_save_source(
        path, base_hash, *, name, url, token="", timeout_s=5.0
    ):
        raise ConfigEditError(f"status.resources.sources.{name} already exists")

    monkeypatch.setattr(
        resources_setup_cli.resources_setup, "save_source", fake_save_source
    )
    result = _run(
        [
            "save",
            "--config",
            str(config_file),
            "--name",
            "existing",
            "--url",
            "http://127.0.0.1:8781",
        ],
        capsys,
    )
    assert result == {
        "ok": False,
        "error": "status.resources.sources.existing already exists",
    }


# --- remove: a real write, not mocked --------------------------------------------------------


def test_remove_deletes_the_source(config_file, capsys):
    result = _run(
        ["remove", "--config", str(config_file), "--name", "existing"],
        capsys,
    )
    assert result["ok"] is True
    raw = tomllib.loads(config_file.read_text())
    # tomlkit drops a table once it (and everything under it) is empty
    assert raw.get("status", {}).get("resources", {}).get("sources", {}) == {}


def test_remove_reports_a_refusal_cleanly(config_file, capsys):
    result = _run(
        ["remove", "--config", str(config_file), "--name", "nope"], capsys
    )
    assert result == {
        "ok": False,
        "error": "status.resources.sources.nope does not exist",
    }
