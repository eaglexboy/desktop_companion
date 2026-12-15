"""Tests for brain.llm_setup: the Admin app's first-run LLM setup page backend."""

from __future__ import annotations

import os
import tomllib

import pytest

from brain import llm_setup
from brain.config import Settings
from brain.config_editor import ConfigConflict, ConfigEditError, file_hash
from brain.llm_pool import EmptyReply

CONFIG = """\
# must survive every save
[general]
log_level = "INFO"

[storage]
workspace_dir = "/tmp/ws"
deploy_dir = "/tmp/deploy"

[llm.local]
base_url = "{base_url}"
model = "{model}"

[voice.tts]
volume = 1.0

[presence]
dbus_service_name = ""
"""


@pytest.fixture
def cfg(tmp_path):
    def make(
        base_url=llm_setup.PLACEHOLDER_BASE_URL,
        model=llm_setup.PLACEHOLDER_MODEL,
    ):
        path = tmp_path / "config.toml"
        path.write_text(CONFIG.format(base_url=base_url, model=model))
        os.chmod(path, 0o600)
        return path

    return make


# --- needs_setup --------------------------------------------------------------------------


def _settings(**llm_local_overrides) -> Settings:
    raw: dict = {
        "storage": {"workspace_dir": "/tmp/ws", "deploy_dir": "/tmp/deploy"},
        "llm": {
            "local": {
                "base_url": llm_setup.PLACEHOLDER_BASE_URL,
                "model": llm_setup.PLACEHOLDER_MODEL,
                **llm_local_overrides,
            }
        },
    }
    return Settings.model_validate(raw)


def test_needs_setup_true_for_the_installers_own_placeholder() -> None:
    assert llm_setup.needs_setup(_settings()) is True


def test_needs_setup_false_once_a_real_local_server_is_set() -> None:
    settings = _settings(
        base_url="http://127.0.0.1:11434/v1", model="qwen2.5-14b"
    )
    assert llm_setup.needs_setup(settings) is False


def test_needs_setup_false_with_an_enabled_cloud_provider_even_if_local_is_blank() -> (
    None
):
    raw = {
        "storage": {"workspace_dir": "/tmp/ws", "deploy_dir": "/tmp/deploy"},
        "llm": {
            "local": {
                "base_url": llm_setup.PLACEHOLDER_BASE_URL,
                "model": llm_setup.PLACEHOLDER_MODEL,
            },
            "cloud": {
                "claude": {
                    "provider_type": "anthropic",
                    "base_url": "https://api.anthropic.com",
                    "model": "claude-x",
                    "api_key": "sk-test",
                    "enabled": True,
                }
            },
        },
    }
    assert llm_setup.needs_setup(Settings.model_validate(raw)) is False


# --- test_local / test_cloud ---------------------------------------------------------------


class _FakeLLMClient:
    def __init__(self, outcome) -> None:
        self._outcome = outcome
        self.closed = False

    async def chat(self, messages, *, max_tokens=1024, **kwargs):
        if isinstance(self._outcome, Exception):
            raise self._outcome
        return self._outcome

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_test_local_reports_ok_on_a_real_reply(monkeypatch) -> None:
    fake = _FakeLLMClient("pong")
    monkeypatch.setattr(llm_setup, "LocalLLMClient", lambda cfg: fake)
    result = await llm_setup.test_local(
        base_url="http://127.0.0.1:11434/v1", model="test-model"
    )
    assert result == {"ok": True}
    assert fake.closed


@pytest.mark.asyncio
async def test_test_local_treats_empty_reply_as_reachable(monkeypatch) -> None:
    fake = _FakeLLMClient(EmptyReply("spent the whole budget thinking"))
    monkeypatch.setattr(llm_setup, "LocalLLMClient", lambda cfg: fake)
    result = await llm_setup.test_local(
        base_url="http://127.0.0.1:11434/v1", model="test-model"
    )
    assert result == {"ok": True}
    assert fake.closed


@pytest.mark.asyncio
async def test_test_local_reports_the_failure_without_raising(
    monkeypatch,
) -> None:
    fake = _FakeLLMClient(ConnectionError("refused"))
    monkeypatch.setattr(llm_setup, "LocalLLMClient", lambda cfg: fake)
    result = await llm_setup.test_local(
        base_url="http://127.0.0.1:11434/v1", model="test-model"
    )
    assert result["ok"] is False
    assert "refused" in result["error"]
    assert fake.closed


@pytest.mark.asyncio
async def test_test_local_an_unresolvable_env_key_is_reported_not_raised() -> (
    None
):
    result = await llm_setup.test_local(
        base_url="http://127.0.0.1:11434/v1",
        model="test-model",
        api_key="env:DESKMATE_TEST_LLM_SETUP_NOT_SET",
    )
    assert result["ok"] is False
    assert "DESKMATE_TEST_LLM_SETUP_NOT_SET" in result["error"]


@pytest.mark.asyncio
async def test_test_cloud_reports_ok_on_a_real_reply(monkeypatch) -> None:
    fake = _FakeLLMClient("pong")
    monkeypatch.setattr(llm_setup, "build_cloud_client", lambda cfg: fake)
    result = await llm_setup.test_cloud(
        provider_type="anthropic",
        base_url="https://api.anthropic.com",
        model="claude-x",
        api_key="sk-test",
    )
    assert result == {"ok": True}
    assert fake.closed


@pytest.mark.asyncio
async def test_test_cloud_unknown_provider_type_is_reported_not_raised() -> (
    None
):
    result = await llm_setup.test_cloud(
        provider_type="totally_unknown",
        base_url="https://api.example.com",
        model="x",
        api_key="sk-test",
    )
    assert result["ok"] is False
    assert "totally_unknown" in result["error"]


# --- save_local ----------------------------------------------------------------------------


def test_save_local_sets_base_url_and_model(cfg) -> None:
    path = cfg()
    llm_setup.save_local(
        path,
        file_hash(path),
        base_url="http://127.0.0.1:11434/v1",
        model="qwen2.5-14b",
    )
    raw = tomllib.loads(path.read_text())
    assert raw["llm"]["local"]["base_url"] == "http://127.0.0.1:11434/v1"
    assert raw["llm"]["local"]["model"] == "qwen2.5-14b"
    assert "api_key" not in raw["llm"]["local"]
    assert "must survive every save" in path.read_text()


def test_save_local_sets_and_then_clears_the_key(cfg) -> None:
    path = cfg()
    llm_setup.save_local(
        path,
        file_hash(path),
        base_url="http://127.0.0.1:11434/v1",
        model="m",
        api_key="sk-local-test",
    )
    raw = tomllib.loads(path.read_text())
    assert raw["llm"]["local"]["api_key"] == "sk-local-test"

    llm_setup.save_local(
        path, file_hash(path), base_url="http://127.0.0.1:11434/v1", model="m"
    )
    raw = tomllib.loads(path.read_text())
    assert "api_key" not in raw["llm"]["local"]


def test_save_local_refuses_on_a_stale_hash(cfg) -> None:
    path = cfg()
    with pytest.raises(ConfigConflict):
        llm_setup.save_local(
            path, "not-the-real-hash", base_url="http://x/v1", model="m"
        )


def test_save_local_refuses_a_candidate_that_fails_settings_validation(
    cfg,
) -> None:
    path = cfg()
    with pytest.raises(ConfigEditError):
        llm_setup.save_local(
            path,
            file_hash(path),
            base_url="http://127.0.0.1:11434/v1",
            model="m",
            api_key="env:DESKMATE_TEST_LLM_SETUP_NOT_SET",
        )
    # nothing was written
    raw = tomllib.loads(path.read_text())
    assert raw["llm"]["local"]["base_url"] == llm_setup.PLACEHOLDER_BASE_URL


# --- save_cloud ----------------------------------------------------------------------------


def test_save_cloud_adds_a_new_provider_table(cfg) -> None:
    path = cfg(base_url="http://127.0.0.1:11434/v1", model="local-model")
    llm_setup.save_cloud(
        path,
        file_hash(path),
        name="claude",
        provider_type="anthropic",
        base_url="https://api.anthropic.com",
        model="claude-x",
        api_key="sk-cloud-test",
    )
    raw = tomllib.loads(path.read_text())
    entry = raw["llm"]["cloud"]["claude"]
    assert entry["provider_type"] == "anthropic"
    assert entry["api_key"] == "sk-cloud-test"
    Settings.model_validate(raw)  # the saved file is a real, valid Settings


def test_save_cloud_refuses_an_invalid_name(cfg) -> None:
    path = cfg(base_url="http://127.0.0.1:11434/v1", model="local-model")
    with pytest.raises(ConfigEditError):
        llm_setup.save_cloud(
            path,
            file_hash(path),
            name="not a valid name!",
            provider_type="anthropic",
            base_url="https://api.anthropic.com",
            model="claude-x",
            api_key="sk-cloud-test",
        )


def test_save_cloud_refuses_a_name_that_already_exists(cfg) -> None:
    path = cfg(base_url="http://127.0.0.1:11434/v1", model="local-model")
    llm_setup.save_cloud(
        path,
        file_hash(path),
        name="claude",
        provider_type="anthropic",
        base_url="https://api.anthropic.com",
        model="claude-x",
        api_key="sk-cloud-test",
    )
    with pytest.raises(ConfigEditError):
        llm_setup.save_cloud(
            path,
            file_hash(path),
            name="claude",
            provider_type="anthropic",
            base_url="https://api.anthropic.com",
            model="claude-y",
            api_key="sk-other",
        )
