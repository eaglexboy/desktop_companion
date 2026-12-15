"""Remote TTS backends, dispatched on `TTSRemoteEntry.provider_type` --
mirrors brain/llm_pool.py's `build_cloud_client()` registry pattern exactly.

- `"tts_serve"`: https://github.com/scorbo2/tts-serve's contract:
  `POST <endpoint>` with `{text, **params}` where `params` may include the
  optional common fields (`audio_base64`, `reference_text`, `language`,
  `seed`) plus whatever the engine advertises -> JSON response
  `{audio_base64, sample_rate, seed, time_used, rtf}`. `audio_base64` in the
  response is PCM_16 WAV data, base64-encoded -- decode and write directly,
  no WAV header construction needed. Voice precedence (engine-supported
  parts only): the entry's `voice_sample` (sent as `audio_base64`, plus
  `reference_text`), else a `seed`, else the engine default -- a sample
  drops any seed, since the engine would otherwise get both. Engines reject
  fields they do not know, so `reference_text` is sent only to an engine
  whose `capabilities_endpoint` lists it (or when that cannot be asked).
- `"generic_openai"`: the OpenAI `/v1/audio/speech` contract -- POST
  `{input, **params}` (`model`/`voice` are mandatory per that contract but
  engine-specific/user-configured, so they come from `params`, never
  defaulted here) -> raw audio bytes directly in the response body.
"""

from __future__ import annotations

import base64
import io
import logging
import wave
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from brain.config import TTSRemoteEntry
from brain.voice.tts import TTSBackend, VoiceOverride, effective_override

logger = logging.getLogger("deskmate.voice.tts_remote")


def _read_voice_sample(config: TTSRemoteEntry) -> bytes | None:
    if not config.voice_sample:
        return None
    return Path(config.voice_sample).expanduser().read_bytes()


def _require_wav(audio_bytes: bytes) -> None:
    """Raises when `audio_bytes` is not a readable, non-empty WAV file. A 200 response with a
    truncated/corrupt/empty body must count as this engine's failure (so TTSPool.synthesize --
    brain/voice/tts.py -- cools it down and moves on to the next remote, or Piper), not get
    written to `out_wav_path` as if it were a real clip: nothing downstream validates it before
    the overlay's own MediaPlayer (Qt Multimedia, FFmpeg-backed on Windows) tries to decode it,
    by which point this engine already looks like it succeeded and it's too late to fail over.
    """
    try:
        with wave.open(io.BytesIO(audio_bytes), "rb") as clip:
            if clip.getnframes() == 0:
                raise wave.Error("0 frames")
    except (wave.Error, EOFError) as exc:
        raise RuntimeError(
            f"engine returned {len(audio_bytes)} bytes that are not a valid WAV clip ({exc})"
        ) from exc


# The request fields the brain sets itself, so the settings controls leave them out.
_BRAIN_FIELDS = {"text", "audio_base64", "reference_text", "language"}


class TTSServeBackend(TTSBackend):
    def __init__(self, config: TTSRemoteEntry) -> None:
        self._config = config
        self._http = httpx.AsyncClient(
            base_url=config.base_url, timeout=config.timeout_s
        )
        self._override: VoiceOverride | None = None
        # The request fields the engine lists in its capabilities; None until it has told us.
        self._fields: frozenset[str] | None = None

    def set_voice_override(self, override: VoiceOverride | None) -> None:
        self._override = override

    def _voice(self) -> tuple[bytes | None, str, dict[str, Any]]:
        """(sample, its transcript, params) for the next request: a personality's voice
        replaces the entry's own when this engine can clone, and only its seed otherwise.
        """
        override = effective_override(self._override)
        if override is None:
            return (
                _read_voice_sample(self._config),
                self._config.voice_sample_text,
                {},
            )
        cloning = self._config.cloning or bool(self._config.voice_sample)
        if cloning and override.sample is not None:
            return (
                override.sample.read_bytes(),
                override.sample_text,
                dict(override.params),
            )
        # An engine that cannot clone ignores the sample; a seed is only for one that takes seeds
        # (it has seed voices, or its own params already set one), and the entry's own sample (if
        # any) still applies.
        seed = override.params.get("seed")
        pools = self._config.seed_voices
        has_seeds = "seed" in self._config.params or bool(
            pools.male or pools.female or pools.male_robot or pools.female_robot
        )
        extra: dict[str, Any] = (
            {"seed": seed} if seed is not None and has_seeds else {}
        )
        if (
            override.engine is not None
        ):  # this is the engine the personality pinned
            extra = dict(
                override.params
            )  # all of its settings, e.g. a preset `voice`
        if override.no_reference:
            return (None, "", extra)
        return (
            _read_voice_sample(self._config),
            self._config.voice_sample_text,
            extra,
        )

    async def synthesize(
        self,
        text: str,
        out_wav_path: Path,
        *,
        voice_id: str | None = None,
        params: dict[str, Any] | None = None,
        language: str | None = None,
    ) -> None:
        # voice_id is an accommodation for a future voice-selection feature,
        # with no meaning for tts-serve today: each configured remote
        # *instance* already is one engine/voice -- choosing between
        # instances (via TTSPool's priority order) is the voice-selection
        # mechanism here, not a per-call field.
        sample, sample_text, voice_params = self._voice()
        payload = {
            "text": text,
            **self._config.params,
            **voice_params,
            **(params or {}),
        }
        if sample is not None:
            # Sample beats seed: send the reference audio, never both.
            payload.pop("seed", None)
            payload["audio_base64"] = base64.b64encode(sample).decode("ascii")
            if sample_text:
                payload["reference_text"] = sample_text
        if "reference_text" in payload and not await self._accepts(
            "reference_text"
        ):
            del payload["reference_text"]
        response = await self._http.post(self._config.endpoint, json=payload)
        if response.status_code == 422:
            # The engine behind this address may have changed: ask it again next time.
            self._fields = None
        response.raise_for_status()
        data = response.json()
        audio_bytes = base64.b64decode(data["audio_base64"], validate=True)
        _require_wav(audio_bytes)
        out_wav_path.parent.mkdir(parents=True, exist_ok=True)
        out_wav_path.write_bytes(audio_bytes)

    async def _accepts(self, field: str) -> bool:
        """Whether the engine's capabilities list `field`. True when that cannot be known (no
        capabilities endpoint, no answer, no parameter list); only a real list is remembered.
        """
        if self._fields is None:
            if not self.can_describe:
                return True
            try:
                data = await self._capabilities()
                names = frozenset(p["name"] for p in data["parameters"])
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                logger.warning(
                    "cannot read what the speech engine at %s accepts (%s: %s)",
                    self._config.base_url,
                    type(exc).__name__,
                    exc,
                )
                return True
            self._fields = names
        return field in self._fields

    async def _capabilities(self) -> dict[str, Any]:
        response = await self._http.get(self._config.capabilities_endpoint)
        response.raise_for_status()
        data: dict[str, Any] = response.json()
        return data

    @property
    def can_describe(self) -> bool:
        return bool(self._config.capabilities_endpoint)

    async def describe(self) -> dict[str, Any]:
        """What this engine says it accepts (tts-serve's `GET /capabilities`), for the Admin app to
        build its settings controls from. The fields the brain fills in itself (the text, the
        reference clip and its transcript, the language) are left out."""
        data = await self._capabilities()
        reference = data.get("reference_audio") or {}
        return {
            "engine": data.get("engine"),
            "model": data.get("model"),
            "clones": bool(reference) and not reference.get("unsupported"),
            "reference_note": reference.get("note"),
            "parameters": [
                {
                    k: p.get(k)
                    for k in (
                        "name",
                        "type",
                        "description",
                        "default",
                        "enum",
                        "min",
                        "max",
                        "step",
                        "required",
                        "group",
                        "advanced",
                        "item_labels",
                    )
                }
                for p in data.get("parameters", [])
                if isinstance(p, dict) and p.get("name") not in _BRAIN_FIELDS
            ],
        }

    async def health_check(self) -> bool:
        try:
            response = await self._http.get("/health")
            return response.status_code == 200
        except httpx.HTTPError:
            return False

    async def aclose(self) -> None:
        await self._http.aclose()


class GenericOpenAITTSBackend(TTSBackend):
    """No `health_check()` override, deliberately -- mirrors
    `llm_pool.GenericOpenAICloudClient`'s identical choice on the LLM side.
    There's no standardized health endpoint across arbitrary OpenAI-
    compatible hosts the way there is for a self-hosted service we control
    (`TTSServeBackend` above hits a real `GET /health`); inventing one
    (e.g. `GET /v1/models`) would add cost/auth surface on a metered API
    without actually confirming the speech endpoint works. Falls back to
    the ABC's `return True`."""

    def __init__(self, config: TTSRemoteEntry) -> None:
        self._config = config
        headers = (
            {"Authorization": f"Bearer {config.api_key}"}
            if config.api_key
            else {}
        )
        self._http = httpx.AsyncClient(
            base_url=config.base_url, timeout=config.timeout_s, headers=headers
        )

    async def synthesize(
        self,
        text: str,
        out_wav_path: Path,
        *,
        voice_id: str | None = None,
        params: dict[str, Any] | None = None,
        language: str | None = None,
    ) -> None:
        # model/voice are mandatory per the OpenAI contract but have no
        # sane engine-agnostic default -- they must come from this entry's
        # own `params` (set by whoever configured this remote instance);
        # omitting them is a loud 422 from the server, not guessed here.
        payload = {"input": text, **self._config.params, **(params or {})}
        payload.setdefault("response_format", "wav")
        response = await self._http.post(self._config.endpoint, json=payload)
        response.raise_for_status()
        if payload["response_format"] == "wav":
            # Only when WAV was actually asked for: a caller's own params may
            # deliberately override response_format to something else (e.g.
            # "mp3"), and out_wav_path's name is this project's own naming
            # convention, not a claim about what's inside it.
            _require_wav(response.content)
        out_wav_path.parent.mkdir(parents=True, exist_ok=True)
        out_wav_path.write_bytes(response.content)

    async def aclose(self) -> None:
        await self._http.aclose()


_REMOTE_BACKEND_REGISTRY: dict[str, Callable[[TTSRemoteEntry], TTSBackend]] = {
    "tts_serve": TTSServeBackend,
    "generic_openai": GenericOpenAITTSBackend,
}


def build_remote_tts_backend(config: TTSRemoteEntry) -> TTSBackend:
    try:
        factory = _REMOTE_BACKEND_REGISTRY[config.provider_type]
    except KeyError:
        raise ValueError(
            f"Unknown provider_type {config.provider_type!r}. Known: {sorted(_REMOTE_BACKEND_REGISTRY)}"
        ) from None
    return factory(config)
