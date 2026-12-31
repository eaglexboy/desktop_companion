"""Deskmate brain configuration: TOML schema, loading, and hot-reload.

No machine-specific values live in this repository. Every path, host, and
secret comes from an external TOML file, by default
`$XDG_CONFIG_HOME/deskmate/config.toml` (on Windows, under %LOCALAPPDATA%;
see `deskmate_config_dir()`), overridable via `DESKMATE_CONFIG_FILE`.
`config.example.toml` is the template; copy it there and fill it in.
"""

from __future__ import annotations

import logging
import os
import threading
import tomllib
from collections.abc import Callable
from enum import StrEnum
from pathlib import Path
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer
from watchdog.observers.api import BaseObserver

from brain.constants import deskmate_config_dir
from brain.language import normalize_language

logger = logging.getLogger(__name__)


class ConfigError(Exception):
    """Raised when config.toml is missing, malformed, or fails validation."""


def _resolve_secret(value: str) -> str:
    """Resolve an "env:VAR_NAME" indirection to the real environment value.

    A plain string (including an empty one, or an obvious placeholder like
    "REPLACE_ME_sk-ant-...") passes through unchanged -- only the "env:"
    prefix triggers a lookup. Raises ValueError (not ConfigError) so pydantic
    collects it into the surrounding ValidationError.
    """
    if value.startswith("env:"):
        var_name = value[len("env:") :]
        resolved = os.environ.get(var_name)
        if resolved is None:
            raise ValueError(
                f"environment variable '{var_name}' referenced by config is not set"
            )
        return resolved
    return value


class StrictModel(BaseModel):
    """Base for every config table: unknown keys are a loud error, not a silent drop."""

    model_config = ConfigDict(extra="forbid")


class LogLevel(StrEnum):
    """Matches the standard library's named logging levels exactly, so
    LogLevel.INFO.value is always a valid argument to logging.getLogger(...).setLevel().
    """

    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"


class GeneralConfig(StrictModel):
    log_level: LogLevel = LogLevel.INFO
    log_to_stdout: bool = True


class ServerConfig(StrictModel):
    host: str = "127.0.0.1"
    port: int = 8765
    allowed_origins: list[str] = Field(default_factory=list)
    # The access token every client presents (brain/auth.py); blank = auth_token in the user's config directory.
    auth_token_file: str = ""
    # Reserved for a future network/remote-access feature -- not consumed yet.
    tls_cert: str = ""
    tls_key: str = ""


class StorageConfig(StrictModel):
    workspace_dir: str
    deploy_dir: str
    # Where deploy/backup_state.sh mirrors deploy_dir (a path on a different disk or remote mount). Read by that
    # script, not by the daemon; blank = the script's same-machine fallback, with a warning.
    backup_dir: str = ""


# config.example.toml's own deliberate placeholders for storage.workspace_dir/
# deploy_dir ("fill these in yourself"). Deliberately not a StorageConfig
# model_validator: Settings.model_validate() is also how
# test_repo_config_example_toml_round_trips (and CI generally) checks that
# the example file is still *structurally* valid TOML, placeholders and all --
# conflating that with "are these real values" would make the example file
# itself fail its own schema. This check belongs only at a real startup,
# checked explicitly below by check_storage_dirs_are_real().
_PLACEHOLDER_PATH_MARKER = "/path/to/"


def check_storage_dirs_are_real(storage: StorageConfig) -> None:
    """Refuses to start against config.example.toml's own unedited
    placeholders. Both install.ps1 and install.sh just copy that file
    verbatim and print a warning to edit it before running the daemon,
    which is easy to miss -- left unedited, these are still perfectly
    valid strings as far as Path() is concerned, so without this check
    the daemon starts "successfully" and silently bootstraps real state
    at a nonsense location instead of failing where the mistake actually
    is. Confirmed live on Windows: the literal string resolves
    drive-relative to a real `C:\\path\\to\\...`, and the daemon just...
    runs there, with no model, no real storage, and no hint anything is
    wrong."""
    for name, value in (
        ("workspace_dir", storage.workspace_dir),
        ("deploy_dir", storage.deploy_dir),
    ):
        if _PLACEHOLDER_PATH_MARKER in value.replace("\\", "/"):
            raise ConfigError(
                f"storage.{name} is still config.example.toml's own placeholder "
                f"({value!r}) -- set it to a real path in config.toml before running the daemon."
            )


class LLMLocalConfig(StrictModel):
    base_url: str
    model: str
    # Most local OpenAI-compatible servers need no key at all; blank (the
    # default) sends no Authorization header. Set only for a server that
    # gates itself behind one (e.g. vLLM started with --api-key). Same
    # "env:VAR_NAME" indirection as LLMCloudConfig.api_key, resolved below.
    api_key: str = ""
    timeout_s: float = 30.0
    # How many requests the local server really handles at once (brain/capacity.py). One is always the
    # companion's; agents share the rest, so with 1 no agent runs beside the companion.
    max_parallel_slots: int = Field(default=1, ge=1)
    # While the companion is idle (no turn, nobody typing or talking, no speech) an agent may borrow its slot.
    # The moment the companion is needed the agent's request is cut off and repeated later, so the companion
    # never waits; what the agent loses is that one request.
    lend_companion_slot: bool = True
    # The model's context window in tokens. Skills (and, later, session compaction) size themselves from it,
    # so set it to the real value for the loaded/selected model. The same field exists on every backend.
    context_tokens: int = Field(default=8192, ge=512)
    extra_body: dict = Field(default_factory=dict)
    # Let the model think before it answers. Turns thinking back on (overriding
    # an `enable_thinking = false` in extra_body) and adds `reasoning_extra_tokens`
    # to each call's max_tokens, since thinking spends from that budget. The
    # reasoning is never spoken or stored as chat; it is only streamed to the
    # status page's Thinking tab. Replies get slower -- off by default.
    reasoning: bool = False
    reasoning_extra_tokens: int = Field(default=2048, ge=0, le=32768)

    @model_validator(mode="after")
    def _resolve_api_key_if_set(self) -> LLMLocalConfig:
        # Mirrors LLMCloudConfig's/STTRemoteConfig's own fix: only resolve
        # (and require) a real secret when one is actually configured --
        # the common blank case must never be able to block the daemon
        # from starting over an unset "env:..." indirection nobody uses.
        if self.api_key:
            self.api_key = _resolve_secret(self.api_key)
        return self


class LLMCloudConfig(StrictModel):
    """One entry of the keyed [llm.cloud.<provider_name>] table."""

    provider_type: str
    base_url: str
    model: str
    api_key: str
    timeout_s: float = 60.0
    # Requests at once (brain/capacity.py): one is kept for the companion, agents share the rest.
    max_concurrency: int = Field(default=4, ge=1)
    # Agents wait when more than this many requests, or tokens, went to this provider in the last minute. 0 = no limit.
    requests_per_minute: int = Field(default=0, ge=0)
    tokens_per_minute: int = Field(default=0, ge=0)
    # The model's context window in tokens. Skills (and, later, session compaction) size themselves from it,
    # so set it to the real value for the loaded/selected model. The same field exists on every backend.
    context_tokens: int = Field(default=8192, ge=512)
    capabilities: list[str] = Field(default_factory=list)
    priority: int = 100
    enabled: bool = True

    @model_validator(mode="after")
    def _resolve_api_key_if_enabled(self) -> LLMCloudConfig:
        # Only resolve (and require) a real secret for providers actually in
        # use -- a disabled provider's placeholder "env:..." value must not
        # block the whole daemon from starting.
        if self.enabled:
            self.api_key = _resolve_secret(self.api_key)
        return self


class ClassifierConfig(StrictModel):
    """[llm.routing.classifier]. Blank fields cascade to [llm.local]'s values --
    see LLMConfig.resolved_classifier()."""

    base_url: str = ""
    model: str = ""
    timeout_s: float = 0.0
    api_key: str = ""
    extra_body: dict = Field(default_factory=dict)


class LLMRoutingConfig(StrictModel):
    escalation_threshold: Literal["auto", "always_local", "always_cloud"] = (
        "auto"
    )
    classification_timeout_s: float = 3.0
    classifier: ClassifierConfig = Field(default_factory=ClassifierConfig)


class LLMConfig(StrictModel):
    local: LLMLocalConfig
    cloud: dict[str, LLMCloudConfig] = Field(default_factory=dict)
    routing: LLMRoutingConfig = Field(default_factory=LLMRoutingConfig)

    def smallest_context_tokens(self) -> int:
        """The smallest window among the backends that may answer (local and enabled cloud). Prompt parts that
        must fit wherever the router sends the turn are sized to this."""
        return min(
            [
                self.local.context_tokens,
                *(p.context_tokens for p in self.enabled_cloud_providers()),
            ]
        )

    def enabled_cloud_providers(self) -> list[LLMCloudConfig]:
        """Enabled cloud providers, highest priority first."""
        return sorted(
            (p for p in self.cloud.values() if p.enabled),
            key=lambda p: -p.priority,
        )

    def resolved_classifier(self) -> ClassifierConfig:
        """Classifier settings with blank fields cascaded from [llm.local]."""
        c = self.routing.classifier
        return ClassifierConfig(
            base_url=c.base_url or self.local.base_url,
            model=c.model or self.local.model,
            timeout_s=c.timeout_s
            or self.routing.classification_timeout_s
            or self.local.timeout_s,
            api_key=c.api_key or self.local.api_key,
            extra_body=c.extra_body or self.local.extra_body,
        )


class STTLocalConfig(StrictModel):
    # Only faster-whisper is currently implemented (brain/voice/stt_local.py
    # wraps it directly) -- a named field rather than removed since more
    # local engines may be added later, same pattern as TTSLocalConfig.engine
    # below. Literal (not bare str) so a typo is a loud config error rather
    # than an unrecognized-engine error surfacing deep in the STT code path.
    engine: Literal["faster-whisper"] = "faster-whisper"
    model_size: str = "base"
    device: str = "auto"
    compute_type: str = "int8"


class STTRemoteConfig(StrictModel):
    base_url: str = ""
    endpoint: str = "/v1/audio/transcriptions"
    model: str = "whisper-1"
    timeout_s: float = 10.0
    api_key: str = ""
    params: dict = Field(default_factory=dict)


class STTConfig(StrictModel):
    active_backend: Literal["local", "remote"] = "local"
    silence_threshold_ms: int = 800
    local: STTLocalConfig = Field(default_factory=STTLocalConfig)
    remote: STTRemoteConfig = Field(default_factory=STTRemoteConfig)

    @model_validator(mode="after")
    def _resolve_remote_api_key_if_active(self) -> STTConfig:
        # Mirrors LLMCloudConfig's same fix: only resolve (and require) a
        # real secret when the remote STT backend is actually selected --
        # an unused "env:..." placeholder in [voice.stt.remote] while
        # active_backend is "local" must not be able to block the whole
        # daemon from starting. A field-level validator can't see
        # active_backend at all, since that lives on this parent model,
        # not on STTRemoteConfig itself.
        if self.active_backend == "remote" and self.remote.api_key:
            self.remote.api_key = _resolve_secret(self.remote.api_key)
        return self


class TTSLocalConfig(StrictModel):
    # Only Piper is currently implemented (brain/voice/tts_local.py wraps
    # it directly) -- same reasoning as STTLocalConfig.engine above.
    engine: Literal["piper"] = "piper"
    # `pip install piper-tts` puts `piper` in the *venv's* bin/ dir, which
    # is only on PATH in an activated shell -- a systemd unit invoking
    # `<venv>/bin/python -m brain.main` directly won't have it on PATH
    # (subprocess exec doesn't search next to the running interpreter).
    # Same override pattern as AppearanceConfig.blender_bin/VoiceConfig.rhubarb_bin;
    # point this at an absolute path if PATH isn't set up for the daemon's
    # actual runtime environment.
    piper_bin: str = "piper"
    # Relative to TTSConfig.voices_dir, not a standalone path -- voices are
    # expected to be downloaded (e.g. via `python -m piper.download_voices`)
    # straight into voices_dir, so these names join onto that directory
    # rather than carrying their own "voices/" prefix.
    voice_model_path: str = "default.onnx"
    voice_config_path: str = "default.onnx.json"
    # Language -> voice model file (relative to voices_dir), for Piper's
    # one-voice-per-language models, e.g. { es-mx = "es_MX-claude-high.onnx" }.
    # `voice_model_path` is the entry for the default language. A turn in a
    # language with no entry is not spoken by Piper.
    voice_models: dict[str, str] = Field(default_factory=dict)


class SeedVoices(StrictModel):
    """Seed pools for engines whose voice is chosen by a numeric seed (e.g.
    tts-serve's VoxCPM, which has no reference voice unless one is supplied,
    so each seed yields a different but repeatable voice). The companion
    picks one seed from the group matching its current look and keeps it
    until a redesign moves it to a different group -- see
    brain/voice/voice_select.py. Seeds are only meaningful for the one
    engine/model this remote entry points at, which is why the pools live
    on the entry rather than at [voice] level. Empty groups are skipped."""

    male: list[int] = Field(default_factory=list)
    female: list[int] = Field(default_factory=list)
    male_robot: list[int] = Field(default_factory=list)
    female_robot: list[int] = Field(default_factory=list)
    # Seed used (instead of a random pick) while the companion's look still
    # has the default femininity, i.e. before any customization -- so a fresh
    # install always starts with the same, known-good voice. Applied only if
    # it is in the matching pool; omitted = always pick at random.
    default_seed: int | None = None

    def is_empty(self) -> bool:
        return not (
            self.male or self.female or self.male_robot or self.female_robot
        )


class TTSRemoteEntry(StrictModel):
    """One remote TTS instance. Keyed table: [voice.tts.remote.<name>] --
    mirrors [llm.cloud.<provider_name>]'s own pattern, so multiple remote
    instances (different engines, different hosts, brought online
    opportunistically) can coexist with automatic priority-ordered failover.

    provider_type names the wire contract this instance speaks, mirroring
    LLMCloudConfig.provider_type's role exactly:
      - "tts_serve": https://github.com/scorbo2/tts-serve -- POST <endpoint>
        {text, audio_base64?, reference_text?, language?, seed?, **params}
        -> {audio_base64, sample_rate, seed, time_used, rtf} JSON.
        capabilities_endpoint is meaningful (GET /capabilities discovery).
      - "generic_openai": the OpenAI /v1/audio/speech contract --
        POST <endpoint> {model, input, voice, response_format, **params} ->
        raw audio bytes directly in the response body (no JSON wrapper, no
        capabilities discovery -- set capabilities_endpoint = "").

    Voice precedence, per request, limited to what the engine supports:
    1. `voice_sample` (this entry's reference WAV; its transcript goes along only to an
    engine whose capabilities list `reference_text`), 2. a seed (only from this
    entry's `seed_voices`), 3. the engine's own default voice. A sample
    therefore suppresses seed selection for this entry.
    brain/voice/tts_remote.py dispatches on this field the same way
    brain/llm_pool.py's build_cloud_client() dispatches on provider_type.

    capabilities_endpoint is a plain str (not str | None): TOML has no null
    literal, so a field a user can only omit (never explicitly "unset") must
    use a sentinel value instead, matching this file's existing convention
    for optional endpoints (e.g. ServerConfig.auth_token_file,
    STTRemoteConfig.base_url) -- "" means "not available," not the default.
    """

    provider_type: Literal["tts_serve", "generic_openai"] = "tts_serve"
    base_url: str
    endpoint: str = "/synthesize"
    capabilities_endpoint: str = "/capabilities"
    priority: int = 100
    enabled: bool = True
    timeout_s: float = 10.0
    api_key: str = ""
    params: dict = Field(default_factory=dict)
    seed_voices: SeedVoices = Field(default_factory=SeedVoices)
    # Path to a reference-voice WAV, sent to tts_serve as audio_base64.
    # Empty = none. "~" is expanded.
    voice_sample: str = ""
    # Transcript of voice_sample; tts_serve only (sent as reference_text).
    voice_sample_text: str = ""
    # Language capability (docs/ADR_MULTI_LANGUAGE_CHAT.md 2.5.1). Defaults
    # read an entry as English-only, one language per instance.
    languages: list[str] = Field(default_factory=lambda: ["en"])
    selection: Literal["fixed", "per_request", "inferred"] = "fixed"
    # True only after listening: the engine reads text outside `languages`
    # with its own phonetics (this is what makes accented speech possible).
    foreign_text: bool = False
    cloning: bool = False

    @field_validator("languages")
    @classmethod
    def _normalize_languages(cls, v: list[str]) -> list[str]:
        out = []
        for item in v:
            tag = "*" if item == "*" else normalize_language(item)
            if tag is None:
                raise ValueError(f"not a language tag: {item!r}")
            out.append(tag)
        return out

    @model_validator(mode="after")
    def _check_voice_sample_if_enabled(self) -> TTSRemoteEntry:
        if self.enabled and self.voice_sample:
            if self.provider_type == "generic_openai":
                raise ValueError(
                    "voice_sample is not supported by provider_type 'generic_openai'"
                )
            if not Path(self.voice_sample).expanduser().is_file():
                raise ValueError(
                    f"voice_sample file not found: {self.voice_sample}"
                )
        return self

    @model_validator(mode="after")
    def _resolve_api_key_if_enabled(self) -> TTSRemoteEntry:
        # Same gating as LLMCloudConfig: a disabled instance's placeholder
        # env:... value must never be able to block daemon startup.
        if self.enabled and self.api_key:
            self.api_key = _resolve_secret(self.api_key)
        return self


class TTSConfig(StrictModel):
    active_backend: Literal["local", "remote"] = "local"
    voices_dir: str = ""
    # Companion voice level, 0.0 (silent) to 1.0 (full): a linear amplitude
    # multiplier the overlay applies to its audio output. It stacks with the
    # system mixer's volume for the overlay's stream. Applied live on config
    # reload (brain pushes `config_update`), and in every `welcome`.
    volume: float = Field(default=1.0, ge=0.0, le=1.0)
    rate: float = 1.0
    # Seconds of silence after which the brain sends each remote speech engine a
    # throwaway one-word request, so a cloning engine does not go cold between
    # sentences (the first sentence after a long gap otherwise times out and falls
    # back to Piper). Skipped while the user is away and while speech is in use.
    # 0 turns it off. Applied live on config reload.
    keep_warm_s: int = Field(default=180, ge=0, le=3600)
    local: TTSLocalConfig = Field(default_factory=TTSLocalConfig)
    remote: dict[str, TTSRemoteEntry] = Field(default_factory=dict)

    def enabled_remote_instances(self) -> list[TTSRemoteEntry]:
        """Enabled remote TTS instances, highest priority number tried first --
        matches [llm.cloud.<provider_name>]'s convention exactly, since this
        keyed table was explicitly designed to mirror it."""
        return sorted(
            (r for r in self.remote.values() if r.enabled),
            key=lambda r: -r.priority,
        )


class VoiceConfig(StrictModel):
    stt: STTConfig = Field(default_factory=STTConfig)
    tts: TTSConfig = Field(default_factory=TTSConfig)
    # No system package typically provides Rhubarb Lip Sync -- it's usually
    # a manual binary install, so unlike blender_bin's bare "blender" (a
    # commonly packaged binary, reliably on PATH), this needs an explicit
    # default a fresh install is expected to override. Same "bin path,
    # string not Path" convention as AppearanceConfig.blender_bin.
    rhubarb_bin: str = "rhubarb"
    # Rhubarb's two recognizers trade accuracy for speed. "pocketSphinx" is
    # tuned for English speech but ran at roughly real time (6.4s for a 5.8s
    # clip), and it runs once per sentence before that sentence can play --
    # adding seconds of delay and a gap between sentences. "phonetic" took
    # ~1.3s for the same clip with a similar spread of mouth shapes, which is
    # plenty for a small stylized mouth, so it is the default.
    lipsync_recognizer: Literal["phonetic", "pocketSphinx"] = "phonetic"


Gender = Literal["neutral", "feminine", "masculine"]


class LanguageProfileConfig(StrictModel):
    """The active character's language fields (ADR_MULTI_LANGUAGE_CHAT 2.6).
    They live here until personality profiles ship; a profile file will carry
    the same keys under `language` / `voice.languages`. With none set the
    character is fully fluent in every language, home = the default language."""

    home: str = ""  # "" = the configured default language
    fluency: int = Field(
        default=100, ge=0, le=100
    )  # level in any non-home language
    fluency_by_language: dict[str, int] = Field(default_factory=dict)
    code_switching: int | None = Field(
        default=None, ge=0, le=100
    )  # None = global
    voice_languages: list[str] = Field(default_factory=list)  # informational
    # The companion's grammatical gender, for languages that mark one.
    gender: Gender = "neutral"

    @field_validator("home")
    @classmethod
    def _normalize_home(cls, v: str) -> str:
        if not v:
            return ""
        tag = normalize_language(v)
        if tag is None:
            raise ValueError(f"not a language tag: {v!r}")
        return tag

    @field_validator("fluency_by_language")
    @classmethod
    def _normalize_fluency_keys(cls, v: dict[str, int]) -> dict[str, int]:
        out: dict[str, int] = {}
        for key, level in v.items():
            tag = normalize_language(key)
            if tag is None:
                raise ValueError(f"not a language tag: {key!r}")
            if not 0 <= level <= 100:
                raise ValueError("fluency must be 0-100")
            out[tag] = level
        return out


class LanguageConfig(StrictModel):
    """docs/ADR_MULTI_LANGUAGE_CHAT.md. Defaults keep an English-only install
    behaving as before."""

    default: str = "en"
    # Detection: recency-weighted score over the last `window` user messages;
    # another language must lead by `margin` to take over.
    window: int = Field(default=5, ge=1)
    margin: float = Field(default=0.25, ge=0.0)
    # Languages the companion is expected to handle, so a detected `es` can
    # resolve to the configured regional `es-mx`.
    enabled: list[str] = Field(default_factory=list)
    # Fluency at or above this speaks natively; below it speaks with the home
    # language's accent. Below `wording_floor` the character answers mainly in
    # its home language. Starting values, tuned by ear.
    native_threshold: int = Field(default=80, ge=0, le=100)
    wording_floor: int = Field(default=20, ge=0, le=100)
    # 0 = one language per reply; higher lets the character mix languages the
    # way the user does (a profile can override it).
    code_switching: int = Field(default=0, ge=0, le=100)
    profile: LanguageProfileConfig = Field(
        default_factory=LanguageProfileConfig
    )

    @property
    def home(self) -> str:
        return self.profile.home or self.default

    @field_validator("default")
    @classmethod
    def _normalize_default(cls, v: str) -> str:
        tag = normalize_language(v)
        if tag is None:
            raise ValueError(f"not a language tag: {v!r}")
        return tag

    @field_validator("enabled")
    @classmethod
    def _normalize_enabled(cls, v: list[str]) -> list[str]:
        out = []
        for item in v:
            tag = normalize_language(item)
            if tag is None:
                raise ValueError(f"not a language tag: {item!r}")
            out.append(tag)
        return out


class PresenceConfig(StrictModel):
    # The neutral on/off switch (ADR_WINDOWS_PORT.md 2.4): the one most
    # users and both platforms' installers should set. dbus_service_name is
    # Linux-only (it names the D-Bus service the KWin script calls into) but
    # its old meaning of "" == presence off keeps working on every platform,
    # so an existing Linux config that disabled presence that way still does.
    enabled: bool = True
    dbus_service_name: str = "org.deskmate.Presence"
    dbus_object_path: str = "/org/deskmate/Presence"
    # Avatar footprint in px. Used by the daemon for corner placement AND sent
    # to the overlay in `welcome`, which sizes its window from the same
    # values -- the single source of truth for how big the companion is.
    # Bounds guard against a typo producing an unusable (or screen-filling) window.
    avatar_width_px: int = Field(default=240, ge=96, le=1024)
    avatar_height_px: int = Field(default=240, ge=96, le=1024)
    # Show the sentence being spoken in a bubble next to the avatar.
    show_speech_bubble: bool = True
    margin_px: int = 24
    display_affinity: Literal["primary", "secondary", "auto"] = "secondary"
    idle_after_s: int = 600
    # Greet the user when they come back from User_Away (unlock / screensaver
    # off / login). Idle -> Active is deliberately not a "return".
    greet_on_return: bool = True
    # Minimum gap between greetings, so a quick lock/unlock isn't greeted twice.
    greet_cooldown_s: int = Field(default=1800, ge=0)

    @property
    def active(self) -> bool:
        """`enabled` is the neutral switch; an old config's
        `dbus_service_name = ""` is still honored as "off" too, on either
        platform, since that was the only switch before this field existed."""
        return self.enabled and self.dbus_service_name != ""


def _default_toggle_interaction() -> str:
    # Meta+Alt+D/M (below) are already Windows' and the Game Bar's own
    # shortcuts there (ADR_WINDOWS_PORT.md 2.3) -- Ctrl+Alt+D/M instead,
    # still overridable via [shortcuts] like any other platform's default.
    return "Ctrl+Alt+D" if os.name == "nt" else "Meta+Alt+D"


def _default_push_to_talk() -> str:
    return "Ctrl+Alt+M" if os.name == "nt" else "Meta+Alt+M"


class ShortcutsConfig(StrictModel):
    toggle_interaction: str = Field(default_factory=_default_toggle_interaction)
    push_to_talk: str = Field(default_factory=_default_push_to_talk)
    push_to_talk_mode: Literal["hold", "toggle"] = "hold"


# Internal constants, NOT config -- deliberately not a [personality] TOML
# field: brain/personality/prompts.py pairs each of these *exact* names
# with a hand-written low/high descriptive phrase (e.g. "sarcasm" -> ("earnest and
# literal", "biting and sardonic")) and brain/personality/state.py seeds one
# SQLite row per name -- neither is generic over an arbitrary user-supplied
# list. Making this "configurable" would only ever safely support reordering
# or dropping entries; adding a genuinely new trait name would silently have
# no phrase mapping and no seed-row handling, passing Settings validation
# (it's just list[str]) while quietly breaking prompt construction. Keeping
# it an internal constant next to the code that's actually coupled to it
# avoids that exact class of footgun. identity_name stays in config below --
# it's the one genuinely user-customizable value here, with nothing else
# hardcoding "Deskmate" to match against.
TRAIT_NAMES: tuple[str, ...] = (
    "openness",
    "conscientiousness",
    "extraversion",
    "agreeableness",
    "neuroticism",
    "honesty_humility",
    "humor",
    "formality",
    "boldness",
    "affection",
    "patience",
    "sarcasm",
    "loyalty",
)
MOOD_NAMES: tuple[str, ...] = ("energy", "valence", "stress")


class PersonalityConfig(StrictModel):
    identity_name: str = "Deskmate"
    reflection_interval_s: float = 3600.0
    mood_decay_interval_s: float = 60.0
    mood_half_life_s: float = 1800.0


class AppearanceConfig(StrictModel):
    blender_bin: str = "blender"
    default_look_spec: str = "examples/sample_look.json"
    keep_recent_versions: int = 3
    redesign_cooldown_hours_min: float = 12.0
    redesign_cooldown_hours_max: float = 24.0
    autonomous_redesign_probability: float = 0.5

    @model_validator(mode="after")
    def _check_cooldown_range(self) -> AppearanceConfig:
        if self.redesign_cooldown_hours_min > self.redesign_cooldown_hours_max:
            raise ValueError(
                "redesign_cooldown_hours_min must be <= redesign_cooldown_hours_max"
            )
        return self


FileAudit = Literal["full", "reduced", "off"]


class SkillsConfig(StrictModel):
    """What the companion may *do* (brain/skills/). With `enabled = false` the
    model just talks and every reply is plain dialogue."""

    enabled: bool = True
    disabled: list[str] = Field(
        default_factory=list
    )  # skill names to switch off individually
    max_actions_per_reply: int = Field(default=3, ge=1, le=10)
    # Where Agent Skills (SKILL.md packages, see brain/skills/agentskills.py) are installed.
    # Blank = <deploy_dir>/skills. Installed skills are catalogued but inert until the agent runtime exists.
    dir: str = ""
    # Context budget for third-party skills (docs/ADR_SKILLS_AND_AGENT_ORCHESTRATION.md, "Skill Activation &
    # Context Budget"): stubs may use min(catalog_token_cap, catalog_fraction * context window).
    catalog_fraction: float = Field(default=0.03, gt=0, le=0.5)
    catalog_token_cap: int = Field(default=400, ge=50)
    activation_fraction: float = Field(default=0.25, gt=0, le=0.8)
    max_pinned: int = Field(default=8, ge=0, le=50)
    max_active_skills: int = Field(default=1, ge=1, le=5)
    search_top_k: int = Field(default=5, ge=1, le=20)
    winner_margin: float = Field(default=1.5, ge=1.0)
    max_hint_categories: int = Field(default=12, ge=0, le=50)
    # File and network access the user grants inside a request ("you may search the web"): off = the companion shows
    # what it understood and waits for a click or typed answer; on = a typed request is itself the approval. A spoken
    # request is always confirmed. Used by PermissionBroker.approve_in_advance; it applies once requests start tasks (Phase 2).
    typed_counts_as_approved: bool = False
    # How much of what a sandboxed skill does with files and programs goes into the audit log (brain/skills/trace.py):
    # "full" everything; "reduced" without reads of the system's own files; "off" nothing. Runs, grants and network
    # traffic are always recorded. `file_audit_by_skill` overrides it for skills you have come to trust.
    file_audit: FileAudit = "full"
    file_audit_by_skill: dict[str, FileAudit] = Field(default_factory=dict)
    # Reserved for the Track 1 script pipelines in docs/ADR_SKILLS_AND_AGENT_ORCHESTRATION.md
    # -- parsed now, not consumed yet.
    max_script_workers: int = Field(default=4, ge=1)
    # A command whose program the system does not have (one installed with nvm, cargo, pipx, Homebrew or in /opt)
    # is looked up as the user's own shell would, and the user is asked before the sandbox can see it
    # (brain/skills/programs.py). false = only the system's own programs run.
    find_programs: bool = True
    # More folders to look in, besides the user's PATH. Absolute paths.
    program_dirs: list[str] = Field(default_factory=list)
    # Windows only (docs/ADR_WINDOWS_PORT.md §2.5, "WSL2 for Linux skills,
    # optional, phase 9): never required, and never used until set here, from
    # the Admin app -- deskmate does not install WSL2 itself. Off by default,
    # and still blocked even when on if WSL2 or the Linux sandbox inside it
    # turns out not to be ready (brain/skills/sandbox_wsl2.py's own check).
    wsl2_allowed: bool = False
    # Blank = WSL's own default distribution. Set when the user's default is
    # not the one with the Linux sandbox's own requirements (bwrap) installed.
    wsl2_distribution: str = ""

    def file_audit_for(self, skill: str | None) -> FileAudit:
        """The level for a run of `skill`; None (no skill) gets the general one."""
        return self.file_audit_by_skill.get(skill or "", self.file_audit)


class ResourceSource(StrictModel):
    """A resource sidecar (status_page/resources_agent.py, docs/SPEC_RESOURCE_SIDECAR.md) to pull from."""

    url: str
    # This status page's own token for that sidecar: an env:NAME reference, like every secret here.
    # Blank only for a sidecar on this machine that has no clients configured.
    token: str = ""
    timeout_s: float = Field(default=5.0, gt=0, le=60)


class ResourcesConfig(StrictModel):
    """Resource use over time. The Admin app measures nothing itself: every machine to chart, this one
    included, runs a sidecar that reads its own processes and GPU, and each is a source here.
    """

    enabled: bool = True
    interval_s: float = Field(default=30.0, ge=5, le=3600)
    retention_days: float = Field(default=14.0, ge=0.1, le=365)
    # name -> sidecar. The name prefixes that machine's series, "<name>/<process>".
    sources: dict[str, ResourceSource] = Field(default_factory=dict)

    @field_validator("sources")
    @classmethod
    def _plain_names(
        cls, value: dict[str, ResourceSource]
    ) -> dict[str, ResourceSource]:
        for name in value:
            if "/" in name or not name:
                raise ValueError("a source name cannot be empty or contain '/'")
        return value

    @model_validator(mode="after")
    def _resolve_tokens(self) -> ResourcesConfig:
        if self.enabled:
            for source in self.sources.values():
                source.token = (
                    _resolve_secret(source.token) if source.token else ""
                )
        return self


class StatusConfig(StrictModel):
    """The standalone status page (status_page/), a separate process from the
    brain so it stays up when the brain is down. Read by that service only."""

    host: str = "127.0.0.1"
    port: int = Field(default=8780, ge=1, le=65535)
    # journalctl --user units shown as log panes.
    units: list[str] = Field(
        default_factory=lambda: ["deskmate-brain", "deskmate-overlay"]
    )
    # name -> file path, shown as extra log panes (e.g. tts-serve's server.log).
    extra_logs: dict[str, str] = Field(default_factory=dict)
    # Resource use over time (docs/SPEC_OVERVIEW.md, the Resources page).
    resources: ResourcesConfig = Field(default_factory=ResourcesConfig)


class AgentsConfig(StrictModel):
    """Tasks the companion hands to an agent (brain/agents/). Each task has its
    own budgets; an agent runs a skill's commands only through the sandbox and
    the permission questions."""

    enabled: bool = True
    max_turns: int = Field(default=25, ge=1, le=100)  # model requests per task
    max_tokens: int = Field(
        default=200_000, ge=1_000
    )  # for the whole task, estimated: every request's prompt plus reply
    # The longest reply one model request may give. A final answer is the long one.
    reply_tokens: int = Field(default=3_000, ge=500, le=16_000)
    timeout_s: float = Field(
        default=300.0, ge=10.0
    )  # per task; time waiting for the user's answer does not count
    # How long one of a task's model requests may take, instead of the provider's `timeout_s`: its
    # conversation and answers are far longer than a chat reply's, which that limit is set for.
    request_timeout_s: float = Field(default=180.0, ge=10.0)
    # Where an agent's model requests go: "auto" is the best cloud provider if routing allows it, else the
    # local server; "local" never leaves this machine; "cloud" needs a cloud provider (else the local one).
    backend: Literal["auto", "local", "cloud"] = "auto"
    max_running: int = Field(
        default=2, ge=1, le=16
    )  # tasks at once (they also share the model's slots)
    # A task may split a job that is clearly several jobs into a plan of tasks that wait for each other.
    plans: bool = True
    # Tasks waiting for one of those places. They are rows in the task store, not suspended coroutines, so a
    # long queue costs no memory; past this many a new task is refused.
    max_queued: int = Field(default=16, ge=0, le=256)
    # When a task is expected to take longer than this the companion says so as it starts it (0 = never).
    notify_over_s: float = Field(default=60.0, ge=0.0)
    # What one plan of several tasks may add up to. `timeout_s` above still limits each task by itself.
    plan_max_tasks: int = Field(default=8, ge=1, le=32)
    plan_max_turns: int = Field(default=150, ge=1)
    plan_max_tokens: int = Field(default=1_200_000, ge=1_000)
    plan_max_chain_s: float = Field(
        default=1_800.0, ge=0.0
    )  # longest chain of tasks; 0 = no limit
    plan_timeout_s: float = Field(
        default=0.0, ge=0.0
    )  # the whole plan, likewise; 0 = only the tasks' own limits


class IdleConfig(StrictModel):
    """What the companion may do on its own while nobody is using it (brain/idle/). Off by default.

    It only ever uses skills that are enabled, and only with access the user already allowed, or has approved
    for idle use. Anything else it would have needed is listed for the user to approve (Admin, Skills) and is
    refused until then: nobody is there to ask. It never speaks about it unprompted.
    """

    enabled: bool = False
    # Quiet time (no chat, voice or interaction mode) before it may start something.
    min_idle_s: int = Field(default=900, ge=30)
    # Also require the desktop to be idle or away (presence), not just the companion.
    require_user_away: bool = True
    check_interval_s: int = Field(default=60, ge=5)
    # Minimum gap between two things it starts.
    cooldown_s: int = Field(default=1800, ge=0)
    max_runs_per_day: int = Field(default=0, ge=0)  # 0 = no limit
    # Where its model requests go: "local" (never leaves this machine), "auto" (as [agents] backend) or "cloud".
    backend: Literal["local", "auto", "cloud"] = "local"
    # Tokens per rolling 24 hours, estimated like a task's. None = unlimited. 0 = none allowed.
    local_token_budget_per_day: int | None = Field(default=None, ge=0)
    cloud_token_budget_per_day: int | None = Field(default=20_000, ge=0)
    # Limits of one thing it starts, as for a task.
    max_turns: int = Field(default=15, ge=1, le=100)
    # 0 = no cap per run (the daily budget still applies).
    max_tokens: int = Field(default=60_000, ge=0)
    timeout_s: float = Field(default=600.0, ge=10.0)
    # It keeps a private log of what it thought and did (never spoken).
    monologue: bool = True
    wish_limit: int = Field(default=200, ge=10)  # wishes kept in the list
    # Let the local model think while it works on its own, whatever `[llm.local] reasoning` says, and keep what
    # it thought with the run (Admin app, Skills, "On its own"). `think_token_limit` caps thinking and answer
    # together for each request; unset = no cap, so nothing is cut short (the model's own context is the limit).
    # Only for the local model: a cloud model is never given an uncapped request.
    think: bool = True
    think_token_limit: int | None = Field(default=None, ge=256)
    # How long one of its model requests may take while it thinks, in seconds (instead of [agents] request_timeout_s).
    request_timeout_s: float = Field(default=1800.0, ge=10.0)
    # The companion's own folder for files it makes and keeps (seen by its commands as /home/companion). Empty:
    # `companion_home` inside `storage.workspace_dir`. Each personality gets its own folder inside it. A file it wrote there is never run without your approval.
    home_dir: str = ""
    home_max_mb: int = Field(default=200, ge=1)
    # When it wants to do something and no installed skill fits, it may search the public skill hub (ClawHub; only
    # its search words leave this machine) and leave a link for you to review in Admin, Skills, "On its own".
    # It never downloads or installs anything: you do, for the next run.
    suggest_skills: bool = True
    # When it has been refused access it wanted and you are at the computer but have not talked to it for
    # `min_idle_s`, it may ask you, once, to approve that skill for idle use: a question on screen, spoken
    # aloud unless `ask_aloud` is off. These are the only times it speaks; what it thinks stays private.
    ask_user: bool = True
    ask_aloud: bool = True
    # The spoken line: "fixed" wording, or "model" (written by the local model, and only while
    # `local_token_budget_per_day` is unset, so it costs nothing; otherwise the fixed wording is used).
    ask_wording: Literal["fixed", "model"] = "model"
    ask_cooldown_s: int = Field(default=3600, ge=0)  # between any two questions
    ask_max_per_day: int = Field(default=3, ge=0)
    ask_reask_s: int = Field(
        default=604_800, ge=0
    )  # before asking again about a skill you declined
    ask_timeout_s: int = Field(
        default=600, ge=10
    )  # an unanswered question is withdrawn


class Settings(StrictModel):
    general: GeneralConfig = Field(default_factory=GeneralConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)
    storage: StorageConfig
    llm: LLMConfig
    voice: VoiceConfig = Field(default_factory=VoiceConfig)
    presence: PresenceConfig = Field(default_factory=PresenceConfig)
    shortcuts: ShortcutsConfig = Field(default_factory=ShortcutsConfig)
    personality: PersonalityConfig = Field(default_factory=PersonalityConfig)
    appearance: AppearanceConfig = Field(default_factory=AppearanceConfig)
    status: StatusConfig = Field(default_factory=StatusConfig)
    skills: SkillsConfig = Field(default_factory=SkillsConfig)
    agents: AgentsConfig = Field(default_factory=AgentsConfig)
    idle: IdleConfig = Field(default_factory=IdleConfig)
    language: LanguageConfig = Field(default_factory=LanguageConfig)

    # --- Derived paths (storage.workspace_dir = ephemeral scratch,
    # storage.deploy_dir = persistent state -- true siblings, not nested,
    # so clearing workspace_dir can never touch persistent state; keep
    # deploy_dir off slow or network-mounted storage -- besides the latency
    # hit on every state write, SQLite's advisory locking and WAL mode are
    # both unreliable over network filesystems). ---
    @property
    def workspace_dir(self) -> Path:
        return Path(self.storage.workspace_dir)

    @property
    def deploy_dir(self) -> Path:
        return Path(self.storage.deploy_dir)

    @property
    def data_dir(self) -> Path:
        return self.deploy_dir / "data"

    @property
    def current_dir(self) -> Path:
        return self.data_dir / "current"

    @property
    def assets_dir(self) -> Path:
        return self.deploy_dir / "assets"

    @property
    def catalogs_dir(self) -> Path:
        return self.assets_dir / "catalogs"

    @property
    def staged_dir(self) -> Path:
        return self.assets_dir / "staged"

    @property
    def voice_cache_dir(self) -> Path:
        return self.workspace_dir / "voice_cache"

    @property
    def blender_build_dir(self) -> Path:
        return self.workspace_dir / "blender_build"

    @property
    def personality_db_path(self) -> Path:
        return self.deploy_dir / "state.db"

    @property
    def logs_dir(self) -> Path:
        return self.deploy_dir / "logs"

    @property
    def skill_audit_dir(self) -> Path:
        return self.logs_dir / "skill_audit"

    @property
    def skill_env_path(self) -> Path:
        """The values given to skills (keys, addresses): private, outside config.toml."""
        return self.deploy_dir / "skill_env.json"

    @property
    def skills_dir(self) -> Path:
        return (
            Path(self.skills.dir).expanduser()
            if self.skills.dir
            else self.deploy_dir / "skills"
        )

    def ensure_dirs(self) -> None:
        check_storage_dirs_are_real(self.storage)
        for d in (
            self.workspace_dir,
            self.deploy_dir,
            self.data_dir,
            self.current_dir,
            self.assets_dir,
            self.catalogs_dir,
            self.staged_dir,
            self.voice_cache_dir,
            self.blender_build_dir,
            self.logs_dir,
            self.skills_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)


def _default_config_path() -> Path:
    env_path = os.environ.get("DESKMATE_CONFIG_FILE")
    if env_path:
        return Path(env_path)
    return deskmate_config_dir() / "config.toml"


def load_service_environment() -> list[str]:
    """Gives a command run by hand the variables the services get from
    `status.env` in the user's deskmate config directory (the unit files'
    EnvironmentFile), so that a config with `env:` references validates in a
    plain shell too. Variables already set win. Returns the names added; the
    services never call this, systemd does the same for them."""
    try:
        lines = (deskmate_config_dir() / "status.env").read_text(
            encoding="utf-8"
        )
    except OSError:
        return []
    added = []
    for line in lines.splitlines():
        name, found, value = line.strip().partition("=")
        name, value = name.strip(), value.strip()
        if not found or not name.isidentifier() or name in os.environ:
            continue  # blank, comment, malformed, or already set
        if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ[name] = value
        added.append(name)
    return added


def _load_and_validate(path: Path) -> Settings:
    if not path.is_file():
        raise ConfigError(
            f"No config file at {path}.\n"
            f"Copy config.example.toml there and fill it in, e.g.:\n"
            f"  mkdir -p {path.parent}\n"
            f"  cp config.example.toml {path}\n"
            f"  chmod 600 {path}\n"
            f"  $EDITOR {path}"
        )
    try:
        with path.open("rb") as f:
            raw = tomllib.load(f)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Invalid TOML syntax in {path}: {exc}") from exc
    try:
        return Settings.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"Invalid configuration in {path}:\n{exc}") from exc


class _ReloadHandler(FileSystemEventHandler):
    """Watches one specific file by resolved path, inside a watched directory.

    Watching the *directory* (not the file) rather than the file directly is
    deliberate: editors that save via write-to-tempfile-then-rename replace
    the inode watchdog would otherwise be watching, which can silently stop
    delivering events for some backends.
    """

    def __init__(self, path: Path, on_change: Callable[[], None]) -> None:
        self._path = path.resolve()
        self._on_change = on_change

    def _matches(self, raw_path: str | bytes) -> bool:
        # watchdog types event paths as `bytes | str`; some backends hand over bytes.
        return Path(os.fsdecode(raw_path)).resolve() == self._path

    def on_modified(self, event) -> None:
        if not event.is_directory and self._matches(event.src_path):
            self._on_change()

    def on_created(self, event) -> None:
        if not event.is_directory and self._matches(event.src_path):
            self._on_change()

    def on_moved(self, event) -> None:
        if not event.is_directory and self._matches(
            getattr(event, "dest_path", "")
        ):
            self._on_change()


class ConfigWatcher:
    """Loads config.toml once, then hot-reloads it on change.

    On a reload that fails validation, the last-good Settings keeps serving
    and the failure is only logged -- a typo in config.toml must never take
    the daemon down.
    """

    def __init__(self, path: Path):
        self._path = path
        self._lock = threading.Lock()
        self._settings = _load_and_validate(path)
        self._subscribers: list[Callable[[Settings], None]] = []
        self._observer: BaseObserver | None = None

    @property
    def path(self) -> Path:
        return self._path

    @property
    def settings(self) -> Settings:
        with self._lock:
            return self._settings

    def subscribe(self, callback: Callable[[Settings], None]) -> None:
        self._subscribers.append(callback)

    def unsubscribe(self, callback: Callable[[Settings], None]) -> None:
        if callback in self._subscribers:
            self._subscribers.remove(callback)

    def start(self) -> None:
        if self._observer is not None:
            return
        handler = _ReloadHandler(self._path, self.reload)
        observer = Observer()
        observer.schedule(handler, str(self._path.parent), recursive=False)
        observer.start()
        self._observer = observer

    def stop(self) -> None:
        if self._observer is not None:
            self._observer.stop()
            self._observer.join()
            self._observer = None

    def reload(self) -> None:
        """Re-read and re-validate config.toml now. Safe to call directly (e.g. from tests)."""
        try:
            new_settings = _load_and_validate(self._path)
        except ConfigError as exc:
            logger.warning(
                "Config reload failed, keeping last-good config: %s", exc
            )
            return
        with self._lock:
            self._settings = new_settings
        logger.info("Config reloaded from %s", self._path)
        for callback in list(self._subscribers):
            callback(new_settings)


_watcher: ConfigWatcher | None = None


def load_settings(path: str | Path | None = None) -> Settings:
    """Load settings and start the hot-reload watcher. Idempotent after the first call."""
    global _watcher
    if _watcher is None:
        resolved_path = (
            Path(path) if path is not None else _default_config_path()
        )
        _watcher = ConfigWatcher(resolved_path)
        _watcher.start()
    return _watcher.settings


def get_settings() -> Settings:
    """Return the live settings instance, loading it first if necessary."""
    if _watcher is None:
        return load_settings()
    return _watcher.settings


def subscribe_if_running(
    callback: Callable[[Settings], None],
) -> Callable[[], None]:
    """Like `subscribe`, but never starts the watcher (so it can't pull in the
    user's real config as a side effect, e.g. under test); returns a function
    that removes the subscription again -- a no-op when no watcher is running.
    The callback runs on the watcher's thread."""
    watcher = _watcher
    if watcher is None:
        return lambda: None
    watcher.subscribe(callback)
    return lambda: watcher.unsubscribe(callback)


def subscribe(callback: Callable[[Settings], None]) -> None:
    """Register a callback invoked with the new Settings whenever config.toml changes."""
    if _watcher is None:
        load_settings()
    assert _watcher is not None
    _watcher.subscribe(callback)
