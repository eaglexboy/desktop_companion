"""Tests for brain.llm_setup_cli: the install scripts' front door onto
brain/llm_setup.py's test_local/test_cloud/save_local, plus save-classifier
for [llm.routing.classifier] (outside llm_setup.py's own, deliberately
narrow scope)."""

from __future__ import annotations

import json
import os
import tomllib

import pytest

from brain import llm_setup_cli
from brain.config import Settings

CONFIG = """\
[general]
log_level = "INFO"

[storage]
workspace_dir = "/tmp/ws"
deploy_dir = "/tmp/deploy"

[llm.local]
base_url = "http://REPLACE-ME:0/v1"
model = "REPLACE-ME"

[llm.routing.classifier]
base_url = ""
model = ""

[voice.tts]
volume = 1.0

[presence]
dbus_service_name = ""
"""


@pytest.fixture
def config_file(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(CONFIG)
    os.chmod(path, 0o600)
    return path


def _run(argv: list[str], capsys) -> dict:
    assert llm_setup_cli.main(argv) == 0
    return json.loads(capsys.readouterr().out)


# --- test-local / test-cloud: argument plumbing into llm_setup's real functions ---


def test_test_local_relays_an_ok_verdict(monkeypatch, capsys):
    async def fake_test_local(*, base_url, model, api_key=""):
        assert base_url == "http://127.0.0.1:8000/v1"
        assert model == "my-model"
        return {"ok": True}

    monkeypatch.setattr(llm_setup_cli.llm_setup, "test_local", fake_test_local)
    result = _run(
        [
            "test-local",
            "--base-url",
            "http://127.0.0.1:8000/v1",
            "--model",
            "my-model",
        ],
        capsys,
    )
    assert result == {"ok": True}


def test_test_local_relays_a_failure_verdict_not_a_traceback(
    monkeypatch, capsys
):
    async def fake_test_local(*, base_url, model, api_key=""):
        return {"ok": False, "error": "ConnectError: refused"}

    monkeypatch.setattr(llm_setup_cli.llm_setup, "test_local", fake_test_local)
    result = _run(
        ["test-local", "--base-url", "http://nope:1/v1", "--model", "x"], capsys
    )
    assert result == {"ok": False, "error": "ConnectError: refused"}


def test_test_cloud_relays_provider_type_through(monkeypatch, capsys):
    async def fake_test_cloud(*, provider_type, base_url, model, api_key):
        assert provider_type == "generic_openai"
        assert api_key == "sk-test"
        return {"ok": True}

    monkeypatch.setattr(llm_setup_cli.llm_setup, "test_cloud", fake_test_cloud)
    result = _run(
        [
            "test-cloud",
            "--provider-type",
            "generic_openai",
            "--base-url",
            "https://api.example.com/v1",
            "--model",
            "m",
            "--api-key",
            "sk-test",
        ],
        capsys,
    )
    assert result == {"ok": True}


# --- save-local: a real write, not mocked -------------------------------------


def test_save_local_writes_real_values(config_file, capsys):
    result = _run(
        [
            "save-local",
            "--config",
            str(config_file),
            "--base-url",
            "http://127.0.0.1:8000/v1",
            "--model",
            "real-model",
        ],
        capsys,
    )
    assert result["ok"] is True
    raw = tomllib.loads(config_file.read_text())
    assert raw["llm"]["local"]["base_url"] == "http://127.0.0.1:8000/v1"
    assert raw["llm"]["local"]["model"] == "real-model"
    Settings.model_validate(raw)  # still a valid config


def test_save_local_reports_a_refusal_cleanly(config_file, monkeypatch, capsys):
    # save_local's own ConfigEditError/ConfigConflict (a stale hash, or an
    # edit that leaves Settings invalid) must come back as {"ok": false},
    # not a traceback the calling shell script can't parse.
    from brain.config_editor import ConfigEditError

    def fake_save_local(path, base_hash, *, base_url, model, api_key=""):
        raise ConfigEditError("config.toml changed since this page loaded it")

    monkeypatch.setattr(llm_setup_cli.llm_setup, "save_local", fake_save_local)
    result = _run(
        [
            "save-local",
            "--config",
            str(config_file),
            "--base-url",
            "http://127.0.0.1:8000/v1",
            "--model",
            "m",
        ],
        capsys,
    )
    assert result == {
        "ok": False,
        "error": "config.toml changed since this page loaded it",
    }


# --- save-classifier: outside llm_setup.py's own scope, tested here ----------


def test_save_classifier_writes_both_fields(config_file, capsys):
    result = _run(
        [
            "save-classifier",
            "--config",
            str(config_file),
            "--base-url",
            "http://127.0.0.1:9000/v1",
            "--model",
            "router-model",
        ],
        capsys,
    )
    assert result == {"ok": True}
    raw = tomllib.loads(config_file.read_text())
    assert (
        raw["llm"]["routing"]["classifier"]["base_url"]
        == "http://127.0.0.1:9000/v1"
    )
    assert raw["llm"]["routing"]["classifier"]["model"] == "router-model"
    Settings.model_validate(raw)


def test_save_classifier_leaves_llm_local_untouched(config_file, capsys):
    _run(
        [
            "save-classifier",
            "--config",
            str(config_file),
            "--base-url",
            "http://127.0.0.1:9000/v1",
            "--model",
            "router-model",
        ],
        capsys,
    )
    raw = tomllib.loads(config_file.read_text())
    assert raw["llm"]["local"]["base_url"] == "http://REPLACE-ME:0/v1"
