"""Tests for status_page.resources_setup: the Admin app's "add a sidecar" panel backend."""

from __future__ import annotations

import os
import tomllib

import pytest

from brain.config import Settings
from brain.config_editor import ConfigConflict, ConfigEditError, file_hash
from status_page import resources, resources_setup

CONFIG = """\
# must survive every save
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
def cfg(tmp_path):
    def make():
        path = tmp_path / "config.toml"
        path.write_text(CONFIG)
        os.chmod(path, 0o600)
        return path

    return make


# --- test_source ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_test_source_reports_ok_with_the_row_and_system_counts(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        resources,
        "fetch_samples",
        lambda url, token, timeout_s: {
            "rows": [{"proc": "llm"}, {"proc": "gpu card"}],
            "system": {"cpu_pct": 1.0},
        },
    )
    result = await resources_setup.test_source(url="http://127.0.0.1:8781")
    assert result == {"ok": True, "rows": 2, "system": True}


@pytest.mark.asyncio
async def test_test_source_reports_the_failure_without_raising(
    monkeypatch,
) -> None:
    def fetch(url, token, timeout_s):
        raise OSError("refused")

    monkeypatch.setattr(resources, "fetch_samples", fetch)
    result = await resources_setup.test_source(url="http://127.0.0.1:8781")
    assert result["ok"] is False
    assert "refused" in result["error"]


@pytest.mark.asyncio
async def test_test_source_refuses_a_bad_candidate_without_asking_the_network(
    monkeypatch,
) -> None:
    def fetch(url, token, timeout_s):
        raise AssertionError("must not be called for an invalid candidate")

    monkeypatch.setattr(resources, "fetch_samples", fetch)
    result = await resources_setup.test_source(url="not-a-url", timeout_s=0)
    assert result["ok"] is False


# --- save_source -----------------------------------------------------------------------------


def test_save_source_adds_a_new_table(cfg) -> None:
    path = cfg()
    resources_setup.save_source(
        path,
        file_hash(path),
        name="llm-box",
        url="http://10.0.0.5:8781",
        token="t",
        timeout_s=5.0,
    )
    raw = tomllib.loads(path.read_text())
    entry = raw["status"]["resources"]["sources"]["llm-box"]
    assert entry["url"] == "http://10.0.0.5:8781"
    assert entry["token"] == "t"
    assert "existing" in raw["status"]["resources"]["sources"]  # untouched
    assert "must survive every save" in path.read_text()
    Settings.model_validate(raw)  # the saved file is a real, valid Settings


def test_save_source_omits_an_empty_token(cfg) -> None:
    path = cfg()
    resources_setup.save_source(
        path, file_hash(path), name="loopback", url="http://127.0.0.1:8781"
    )
    raw = tomllib.loads(path.read_text())
    assert "token" not in raw["status"]["resources"]["sources"]["loopback"]


def test_save_source_refuses_an_invalid_name(cfg) -> None:
    path = cfg()
    with pytest.raises(ConfigEditError):
        resources_setup.save_source(
            path,
            file_hash(path),
            name="not a valid name!",
            url="http://127.0.0.1:8781",
        )


def test_save_source_refuses_a_name_that_already_exists(cfg) -> None:
    path = cfg()
    with pytest.raises(ConfigEditError):
        resources_setup.save_source(
            path,
            file_hash(path),
            name="existing",
            url="http://127.0.0.1:9999",
        )
    # nothing was written
    raw = tomllib.loads(path.read_text())
    assert raw["status"]["resources"]["sources"]["existing"]["url"] == (
        "http://127.0.0.1:8781"
    )


def test_save_source_refuses_on_a_stale_hash(cfg) -> None:
    path = cfg()
    with pytest.raises(ConfigConflict):
        resources_setup.save_source(
            path, "not-the-real-hash", name="new", url="http://x:8781"
        )


# --- remove_source ---------------------------------------------------------------------------


def test_remove_source_deletes_the_table(cfg) -> None:
    path = cfg()
    resources_setup.remove_source(path, file_hash(path), name="existing")
    raw = tomllib.loads(path.read_text())
    assert raw.get("status", {}).get("resources", {}).get("sources", {}) == {}
    assert "must survive every save" in path.read_text()


def test_remove_source_refuses_a_name_that_does_not_exist(cfg) -> None:
    path = cfg()
    with pytest.raises(ConfigEditError):
        resources_setup.remove_source(path, file_hash(path), name="nope")
    # nothing was written
    raw = tomllib.loads(path.read_text())
    assert "existing" in raw["status"]["resources"]["sources"]


def test_remove_source_refuses_on_a_stale_hash(cfg) -> None:
    path = cfg()
    with pytest.raises(ConfigConflict):
        resources_setup.remove_source(
            path, "not-the-real-hash", name="existing"
        )
