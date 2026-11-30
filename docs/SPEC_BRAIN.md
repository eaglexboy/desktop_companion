# Spec: Brain Daemon (`brain/`)

## Component Role & Purpose

The Brain Daemon is the central orchestration and control plane for the Deskmate system. It is responsible for:

* Managing system configuration with zero-downtime hot reloading.
* Multi-tier, capability-aware language model routing (Local vs. Cloud providers).
* Persistent personality evolution, mood decay, and memory reflection.
* The mood is sent to the overlay every 30 s as `mood_update` with a one-word label (`brain/personality/mood_label.py`: `fidget` when stressed, `sad`, `bored`, `content`, `curious`, else `neutral`) that picks which idles the overlay plays.
* Voice pipeline orchestration: pluggable local/remote speech-to-text (STT), pluggable local/remote text-to-speech (TTS), and audio-to-viseme lip-sync generation.
* Headless procedural 3D asset generation orchestration via Blender, governing runtime redesigns per [DESIGN_AVATAR_EVOLUTION_FLOW.md](DESIGN_AVATAR_EVOLUTION_FLOW.md).
* Window awareness, user presence tracking (`User_Active`, `User_Idle`, `User_Away`), and non-intrusive placement calculation via an abstracted desktop D-Bus bridge.
* Local WebSocket IPC server communication with frontend presentation clients.

The daemon exposes an asynchronous WebSocket IPC endpoint and an administrative HTTP surface, running continuously as a user-level background service.

---

## Scope: V1 and Beyond

### In Scope for V1

* Python daemon with structured configuration and continuous hot-reload watching.
* Multi-model routing across local (OpenAI-compatible) and cloud providers with capability matching and reasoning error guards.
* Persistent SQLite personality and agent state with long-term memory notes and reflection loops.
* Pluggable voice pipeline: local/remote STT, local/remote TTS backends, per-call voice overrides, and viseme timeline extraction.
* Abstracted desktop telemetry ingestion and presence state machine via session D-Bus (`org.deskmate.Presence`, `org.freedesktop.ScreenSaver`, and `logind`).
* WebSocket-based JSON event IPC for rendering overlay clients with handshake and Origin validation.
* Procedural Blender asset generation orchestration from declarative `LookSpec` schemas with atomic commit staging.
* User-level service lifecycle, health checks, and graceful degradation paths.

### Out of Scope for V1 (Documented Roadmaps)

* **Multi-Client & Remote Access:** Local loopback only (`127.0.0.1:8765`), secured against browser-origin hijacking. Private mesh networking (Tailscale) and mobile PWA access are defined in [ADR_NETWORK_AND_MOBILE_STRATEGY.md](ADR_NETWORK_AND_MOBILE_STRATEGY.md).
* **Autonomous Voice Selection & Cloning:** V1 implements baseline voice synthesis and interface accommodations; autonomous acoustic evolution is defined in [ADR_AUTONOMOUS_VOICE_SELECTION.md](ADR_AUTONOMOUS_VOICE_SELECTION.md).
* **Skills & Sub-Agent Orchestration:** V1 reserves tool registration hooks, concurrency configuration keys (`max_parallel_slots`, `max_concurrency`, `max_script_workers`), and task state event schemas; deterministic script DAGs and cognitive sub-agents governed by the Inference Capacity Governor (ICG) are defined in [ADR_SKILLS_AND_AGENT_ORCHESTRATION.md](ADR_SKILLS_AND_AGENT_ORCHESTRATION.md). Third-party skills follow the open Agent Skills (`SKILL.md`) standard; V1 parses, vets and lists them (`brain/skills/agentskills.py`, `importer.py`, `safety.py`; `GET /api/skills` -> `installed`/`rejected`/`budget`) but never executes them or puts them in the prompt. Each skill is enabled/disabled and pinned through `python -m brain.skills.manage` or `POST /api/skills/state` (state in `skill_state`, `brain/skills/state.py`; imports start disabled; enabling needs a typed or clicked confirmation, a flagged skill its name typed; the model cannot reach either). `[llm.*] context_tokens` on every backend sizes the skills prompt budget (`brain/skills/context.py`). MCP tool servers are deferred: [ADR_MCP_INTEGRATION.md](ADR_MCP_INTEGRATION.md).
* **Model-Written Body Scripts:** When the template/wardrobe catalogs cannot express a requested look, V1 records what was missing (`appearance.unmet` event and a memory note) and builds the closest catalog look. Having the model write sandboxed Blender code for a new body is defined in [ADR_GENERATED_BODIES.md](ADR_GENERATED_BODIES.md); the `generated:` template prefix is reserved.
* **Configuration GUI:** `config.toml` can still be edited by hand. The Admin app's Settings page (`brain/config_editor.py`, served by the Admin app's own process so it works with the brain down) is a graphical alternative: every change is validated as `Settings` before anything is written, comments and layout are kept, the previous file is kept as `config.toml.bak`, secrets are never shown or changed, and `[server]`, `[storage]` and `[language]` are not editable there.

---

## Design Principles

### 1. No Machine-Specific Values in the Repository
All operational parameters, filesystem locations, server endpoints, and secrets are read from an external TOML configuration file:
* Default location: `$XDG_CONFIG_HOME/deskmate/config.toml` (typically `~/.config/deskmate/config.toml`).
* Runtime override: `DESKMATE_CONFIG_FILE` environment variable.
* Template with sensible defaults: `config.example.toml`.

### 2. Strongly Typed Schema & Validation
Configuration parsers, LLM client responses, look specifications, and IPC payloads are implemented with strongly typed data models (Pydantic models or Python `@dataclass` with type validation). Range validations (e.g. `Field(ge=0, le=100)`) are declared directly in Python schemas in `brain/config.py`.

### 3. Graceful Degradation
If a local model is unresponsive, a cloud provider quota is exceeded, remote voice endpoints fail, Blender generation fails, or desktop telemetry is absent, the daemon continues running safely in a degraded state without crashing.

### 4. Dynamic Configuration Reloading
The daemon runs a continuous filesystem watcher on `config.toml` (using `watchdog` or inotify). Operational parameter updates take effect immediately in memory without restarting the process.

---

## Configuration Schema (`brain/config.py`)

```toml
[general]
log_level = "INFO"
log_to_stdout = true

[server]
host = "127.0.0.1"                        # Interface binding for HTTP and WebSocket IPC
port = 8765                               # Port for daemon services (ws://<host>:<port>/ws/overlay)
allowed_origins = []                      # Whitelist for Origin header ([] = reject browser origins, accept native clients)

# Reserved network keys for Phase 2/3:
auth_token_file = ""                      # Path to token file (required if host != 127.0.0.1)
tls_cert = ""
tls_key = ""

[storage]
# Fast local scratch tier (ephemeral audio chunk caching, headless Blender build scratch):
workspace_dir = "<path_to_fast_scratch>"

# Long-term persistent deployment storage tier (SQLite state.db, manifests, active .glb assets):
deploy_dir = "<path_to_deploy_storage>"

[llm.local]
base_url = "http://127.0.0.1:11434/v1"   # OpenAI-compatible local endpoint (vLLM, Ollama, etc.)
model = "local-default-model"
timeout_s = 30.0
max_parallel_slots = 1                    # Total concurrent sequence slots (Slot 0 reserved for companion VIP)
context_tokens = 8192                     # The loaded model's context window; skills size their prompt budget from it
extra_body = {}                           # Arbitrary engine flags passed into request bodies

[llm.cloud.<provider_name>]               # Keyed table for one or more cloud providers
provider_type = "generic_openai"          # "anthropic", "generic_openai", etc.
base_url = "https://api.example.com/v1"
model = "cloud-reasoning-model"
api_key = "env:DESKMATE_CLOUD_API_KEY"    # Direct string or environment reference
timeout_s = 60.0
max_concurrency = 4                       # Max parallel calls allowed to this provider
context_tokens = 8192                     # This model's context window (same field on every backend)
capabilities = ["code", "complex_reasoning", "large_context"]
priority = 10                             # Higher = prioritized for matching capabilities
enabled = true

[llm.routing]
escalation_threshold = "auto"             # Routing classifier mode ("auto", "always_local", "always_cloud")
classification_timeout_s = 3.0            # Timeout budget for local intent classifier

[llm.routing.classifier]
base_url = ""                             # e.g., "http://127.0.0.1:11434/v1" (defaults to llm.local.base_url)
model = ""                                # e.g., "small-fast-classifier" (defaults to llm.local.model)
timeout_s = 5.0                           # (defaults to classification_timeout_s or llm.local.timeout_s)
extra_body = {}                           # (defaults to llm.local.extra_body)

# [skills]
# dir = ""                                 # Agent Skills (SKILL.md) install dir; blank = <deploy_dir>/skills
# Reserved skills configuration keys for Phase 2/3:
# max_script_workers = 4                   # Process pool limit for Track 1 script tasks

[voice.stt]
active_backend = "local"                  # "local" or "remote"
silence_threshold_ms = 800                # Trailing silence required to trigger transcription (toggle mode only)

[voice.stt.local]
engine = "faster-whisper"                 # Local offline STT engine identifier
model_size = "base.en"                    # Model footprint (tiny, base, small)
device = "auto"                           # "cpu", "cuda", "auto"
compute_type = "int8"

[voice.stt.remote]
base_url = "http://127.0.0.1:8000"        # Standalone HTTP STT server or OpenAI-compatible endpoint
endpoint = "/v1/audio/transcriptions"
model = "whisper-1"                       # Remote model identifier
timeout_s = 10.0
api_key = ""                              # Optional direct string or "env:VAR_NAME"
params = {}                               # Arbitrary engine parameters (language, prompt, temperature)

[voice.tts]
active_backend = "local"                  # "local" or "remote"
voices_dir = "<deploy_dir>/assets/voices" # Base path for offline voice assets
volume = 1.0
rate = 1.0

[voice.tts.local]
engine = "piper"                          # Local offline TTS binary/engine
voice_model_path = "voices/default.onnx"
voice_config_path = "voices/default.onnx.json"

[voice.tts.remote]
base_url = "http://127.0.0.1:8000"        # Standalone HTTP TTS server (e.g. tts-serve)
endpoint = "/synthesize"
voice_id = "default_voice"
timeout_s = 10.0
capabilities_endpoint = "/capabilities"   # Optional discovery endpoint for supported fields/voices
params = {}                               # Arbitrary engine flags (speed, emotion, temperature)

# Reserved voice catalog stubs for V2+ autonomous voice selection:
# [voice.voice_catalog.<id>]
# backend = "local_piper"
# model_path = "voices/en_US-lessac-medium.onnx"
# display_name = "Lessac"
# traits = { formality = 75, extraversion = 50 }

[presence]
dbus_service_name = "org.deskmate.Presence"
dbus_object_path = "/org/deskmate/Presence"
avatar_width_px = 320
avatar_height_px = 320
margin_px = 24
display_affinity = "secondary"            # Preferred display: "primary", "secondary", "auto"
idle_after_s = 600                        # Inactivity seconds to trigger User_Idle state

[shortcuts]
toggle_interaction = "Meta+Alt+D"         # Opens / dismisses the floating input bar
push_to_talk       = "Meta+Alt+M"         # Microphone capture shortcut
push_to_talk_mode  = "hold"               # "hold" or "toggle"

[personality]
identity_name = "Deskmate"
trait_names = [
  "openness", "conscientiousness", "extraversion", "agreeableness", "neuroticism",
  "honesty_humility", "humor", "formality", "boldness", "affection", "patience", "sarcasm", "loyalty"
]
mood_names = ["energy", "valence", "stress"]
reflection_interval_s = 3600              # Frequency of background memory passes
mood_decay_interval_s = 60                # Frequency of mood relaxation passes
mood_half_life_s = 1800                   # Half-life for mood axes to decay toward baseline

[appearance]
blender_bin = "blender"                   # Path to Blender executable (Target: 5.0.1, Floor: 4.5 LTS+)
default_look_spec = "examples/sample_look.json"  # Initial bootstrap LookSpec template
keep_recent_versions = 3                  # Number of recent .glb build revisions to retain in storage (thumbnails in <deploy_dir>/looks/ are kept for every version)
redesign_cooldown_hours_min = 12          # Minimum cooldown between autonomous redesigns
redesign_cooldown_hours_max = 24          # Maximum cooldown between autonomous redesigns
autonomous_redesign_probability = 0.5     # Chance of triggering redesign on eligible reflection cycle
```

---

## LLM Pool & Capability Routing (`brain/llm_pool.py`, `brain/router.py`)

### 1. Client Abstraction (`brain/llm_pool.py`)
All LLM integrations implement the abstract interface:

```python
class LLMClient(ABC):
    @abstractmethod
    async def chat(self, messages: list[dict], **kwargs) -> str:
        """Sends conversation history to the model and returns the response text."""
        pass
```

* **`LocalLLMClient`:** Connects to any local server exposing the standard OpenAI-compatible `/v1/chat/completions` API. Merges `extra_body` options into payloads. Explicitly validates that `choices[0].message.content` is non-empty; if reasoning tokens exhaust the budget and output is null, it raises a descriptive runtime error.
* **Cloud Adapters:** Hosted in an adapter registry (`anthropic`, `generic_openai`, etc.), translating payloads to provider schemas. Cloud SDKs are imported lazily so local-only setups require no cloud dependencies.

### 2. Failover Pool & Cooldown Policy (`LLMPool`)
`LLMPool` wraps configured providers sorted by priority:
* **Transient Timeout:** On a network timeout (`timeout_s`), the pool attempts **1 immediate retry** against the same provider. If that retry *also* times out, the pool marks the provider failed, engages the 60-second cooldown timer, and fails over immediately to the next provider.
* **Rate Limit or Auth Failure:** On HTTP 429 (Rate Limit) or HTTP 401/403 (Auth/Token invalid), the pool does not retry. It immediately flags the provider with a 60-second cooldown timer (`cooldown_until = now() + 60.0`) and routes directly to the next eligible provider in priority order.
* **Exhaustion Fallback:** If all cloud options are in cooldown or failed, execution routes cleanly to `LocalLLMClient`.
* **Standard Operational Log:** On failover, the pool emits:
  ```
  WARNING: LLM provider '<provider_name>' failed (<reason>); failing over to '<next_provider>'
  ```

### 3. Capability-Aware Router & Tool Registry (`brain/router.py`)
1. **Classification Stage:** Evaluates complexity using `[llm.routing.classifier]` (defaulting to `[llm.local]`). Bypassed if `escalation_threshold` is `"always_local"` or `"always_cloud"`.
   * *Classifier Fallback Rule:* If the classifier times out or returns an error, the router defaults to local execution (`escalated = false`) with an operational warning log. Flaky classification never crashes chat.
2. **Provider Selection:** Queries matching capability tags (`code`, `complex_reasoning`, `large_context`) when escalation is warranted.
3. **Extensible Tool Registry (V1 Accommodation for V2 Skills):**
   * Exposes an open registration method `register_tool(name: str, description: str, parameters: dict, handler: Callable)` in `router.py`, allowing V2 skills to plug in dynamically alongside V1's hardcoded `change_appearance` and `revert_appearance`.
   * Built-in V1 tools: `change_appearance(request: str)`, `revert_appearance(request: str = "")` and `unlock_appearance()`. While the current look is an imported (`custom:`) model, the companion keeps it: `change_appearance` is declined and the autonomous redesign is skipped, until the user says it may change its look (or asks for a generated one); see [ADR_IMPORTED_LOOK_LOCK.md](ADR_IMPORTED_LOOK_LOCK.md). A request that only names an installed model ("change your look to the Mascot model") is not a redesign and is made even while the look is kept: the current look is rebuilt on that model (nothing is asked of the designer). Asking for the model it already wears builds it again (its files may have changed), and "rebuild your look" does the same for any imported look. The name may be a letter off, and a switching word (change, switch, become, model, ...) has to be in the message. A message like that makes the change itself when the model's reply carries no `change_look` action: the user's words, never the model's text, are what is read (`brain/pipeline.py`). The `unlock_look` skill is the same unlock for a model that phrases it as a skill call. With no version in the request it steps back one version; "version N" / "look #N" restores that version (pointer rewrite if its `.glb` is kept, else a rebuild from the stored `look_spec` published as a new version; see [ADR_LOOK_HISTORY.md](ADR_LOOK_HISTORY.md)). The `revert_look` skill takes an optional `version` argument.
   * Models lacking native tool calling are supported via a lightweight intent classifier and keyword pre-filter.
   * `transcribe_audio(path)` skill: transcribes the audio file at a full path (`~` allowed) with the configured STT backend. A message that asks for a transcript and names such a path runs the skill with that path even if the model omits or mistypes it. It runs after the reply to the request, saves `<file>.transcript.txt` beside the audio (if the folder is writable), and posts the result to the chat; a transcript over 400 characters is announced rather than read out.
4. **Return Envelope:** Yields `{text, provider, escalated, rationale}`.

---

## Personality & Agent State Engine (`brain/personality/`)

State is stored in SQLite (`state.db`) within `deploy_dir`. Six tables partition the data with explicit DDL:

```sql
CREATE TABLE IF NOT EXISTS traits (
    name TEXT PRIMARY KEY,
    value REAL NOT NULL DEFAULT 50.0
);

CREATE TABLE IF NOT EXISTS mood (
    name TEXT PRIMARY KEY,
    value REAL NOT NULL DEFAULT 50.0,
    baseline REAL NOT NULL DEFAULT 50.0,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS identity (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS interactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    role TEXT NOT NULL,
    text TEXT NOT NULL,
    provider TEXT,
    escalated INTEGER NOT NULL DEFAULT 0
);

-- The model's reply exactly as returned, before parsing and the plain-speech
-- cleanup; `interactions.text` keeps the cleaned text that was said and shown.
-- One row per assistant turn saved since this table existed (older turns and
-- user turns have none), capped at 20,000 characters. A separate table rather
-- than a column so an existing database needs no ALTER. Read by the status page.
CREATE TABLE IF NOT EXISTS reply_raw (
    interaction_id INTEGER PRIMARY KEY REFERENCES interactions(id),
    raw TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    note TEXT NOT NULL,
    pinned INTEGER NOT NULL DEFAULT 0  -- 1 = a standing preference, in every prompt, never pruned
);

CREATE TABLE IF NOT EXISTS agent_state (
    key TEXT PRIMARY KEY,
    value TEXT
);
```

### Canonical `agent_state` Keys
While the `agent_state` table uses a generic key-value schema (which requires zero DDL migrations when adding new state fields), the following keys are authoritatively reserved and managed by the system:
* `current_voice_id`: Active voice identifier (`piper:<stem>` or `remote:<id>`).
* `previous_voice_id`: Voice identifier prior to last mutation (for zero-latency revert).
* `staged_voice_id`: Voice selected during reflection while `User_Away`, committed at reveal.
* `voice_pinned`: Boolean flag (`"true"` / `"false"`) suppressing autonomous voice evolution.
* `staged_version`: Integer version of a `.glb` compiled while `User_Away`, awaiting reveal.
* `last_redesign_timestamp`: Epoch timestamp of the last visual/acoustic reveal commit.
* `base_template_since`: Epoch timestamp of when the active `base_template` was adopted.

### Memory, Reflection & Prompt Synthesis
* **Reflection Loop (`reflect.py`):** Runs every `reflection_interval_s`. Analyzes new interactions, proposes $\le 5$ memory notes, and computes bounded deltas:
  * Maximum trait delta: $\pm 5$ per cycle.
  * Maximum mood delta: $\pm 20$ per cycle.
* **Standing preferences (pinned notes):** a user-tier note can be pinned (`memories.pinned`); there is no limit on how many. Each prompt carries the 15 pinned notes most relevant to the user's message (the same keyword overlap as below, newest first among equals; with no message, the newest 15) as "standing preferences the user asked you to always remember". They are not part of the 20-by-recency retrieval below, and are never pruned (the 200-note cap counts only ordinary notes). The `remember` skill takes an optional `always` (`yes`) that pins the note. On every `remember` call the pinned notes (the 40 sharing the most words with the new one) are compared with it: the model is asked (5 s limit) whether it changes or restates one of them, with a word-overlap fallback (60 % of the shorter note's words) when it cannot answer; if so that note is rewritten in place and stays pinned, so a changed preference replaces the old one instead of sitting beside it. Existing notes are pinned with `python -m brain.personality.pins list|pin|unpin <id>`. The status page's Overview marks pinned notes. Only the user tier can be pinned; the personality's own notes cannot yet.
* **Memory Retrieval Strategy (V1):** When synthesizing prompts, `prompts.py` retrieves the **last 20 memory notes by recency**, boosted by keyword overlap matching against tokens in the active user turn. (Semantic vector retrieval is deferred to V2).
* **Prompt Synthesis (`prompts.py`):**
  * Traits/mood in neutral range ($30\text{–}70$) are omitted to prevent system prompt bloat.
  * Extremes ($\le 29$ or $\ge 71$) map to explicit stylistic directives.
  * Injects active look summary: `[Appearance: <base>, wearing <outfit>, <accessories>, palette <colors>]`.

---

## Voice & Speech Pipeline (`brain/voice/`)

* **STT (`stt.py`):** Coordinates incoming audio. Push-to-talk release (`audio_stream_end`) finalizes transcription immediately; `silence_threshold_ms` acts as a trailing endpointing fallback in toggle mode. Failover redirects remote STT errors to local `faster-whisper`.
* **Microphone Wire Format:** Ingestion expects 16 kHz mono PCM16LE audio chunks transmitted as raw binary WebSocket messages, paired with JSON `audio_stream_chunk` sequence headers.
* **TTS (`tts.py`):** Dispatches synthesis requests to `TTSBackend.synthesize(text, out_path, voice_id=..., params=...)`. Voice ID precedence: `agent_state.current_voice_id` $\to$ `config.toml`. Failover redirects remote HTTP errors to local Piper `default.onnx`.
* **Viseme Extraction (`lipsync.py`):** Invokes the headless `rhubarb` CLI tool (`-f json -r phonetic <wav_path>`) to extract time-stamped phonetic letter sequences (`A`–`H`, `X`) from generated `.wav` audio. Outputs are mapped to Deskmate's canonical 3D mesh morph targets (`viseme_A`–`viseme_X`) via `blender/viseme_shapekeys.py` (pure Python module). Extraction is bypassed completely if `has_face == false`.
* **Cold-Engine Warm-Up (`TTSPool.warm_up`):** A remote engine that sat idle (or was swapped out across a sleep) can blow its request timeout on the first sentence after a long gap, which sends that sentence to Piper (`voice fallback`, ~12 s) and puts the engine on cooldown. On a `User_Away -> User_Active` transition the daemon therefore sends every remote a throwaway one-word request (`"Hi."`, scratch file `<voice_cache_dir>/_warmup.wav`) *concurrently* with the transition work, and the return greeting waits for it before synthesizing. Best effort: a failed warm-up is logged at info level (`TTS remote '<name>' warmed up in X s` / `warm-up failed after X s`) and never starts a cooldown; only the real request decides a remote is down. It runs only when `greet_on_return` is on and a remote is configured.
* **Latency & Chunking:** Generates `speech` envelopes per sentence boundary for streaming dialogue, delivering `{utterance_id, chunk_seq, final, wav_path, audio_url, delivery, visemes}`.
* **Prosody & Delivery Mapping:** Deterministically maps traits and mood to delivery gestures (`deadpan` if sarcasm $\ge 70$, `animated` if energy $\ge 70$, `subdued` if energy $\le 30$, `explanatory` for code/lengthy explanations).

---

## Appearance & Blender Orchestration (`brain/appearance/`)

Governed by [DESIGN_AVATAR_EVOLUTION_FLOW.md](DESIGN_AVATAR_EVOLUTION_FLOW.md):

1. **LookSpec Validation (`spec.py`):** Asserts fields against catalog definitions (`templates_catalog.json`, `wardrobe_catalog.json`). Retries synthesis once on failure before graceful abort.
2. **Headless Execution (`blender_gen.py`):** Centralizes background subprocess execution via `asyncio.create_subprocess_exec` with environment sanitization (stripping `VIRTUAL_ENV`, `PYTHONPATH`, `PYTHONHOME`) and a **120-second timeout**:
   ```bash
   blender --background --python blender/generator.py -- --spec <spec> --out <out>
   ```
3. **Subprocess Sandboxing Standard (Accommodation for V2 Skills):** Background script execution utilities standardize on Bubblewrap (`bwrap`) isolation on Linux. If `bwrap` is missing on a host attempting to run sandboxed subprocesses, the execution utility fails fast with `RuntimeError("Bubblewrap ('bwrap') is required for sandboxed skills. Install 'bubblewrap' via your system package manager.")`.
4. **Option B Staging & Atomic Reveal:**
   * At start-up the daemon renders a thumbnail for every manifest version that lacks one (`brain/appearance/thumbnails.py`), rebuilding pruned versions from their `look_spec` into scratch; see [ADR_LOOK_HISTORY.md](ADR_LOOK_HISTORY.md).
   * If compiled while `User_Away`, asset is staged in `<deploy_dir>/assets/staged/look-v{N}.glb` with `staged_version` recorded in `agent_state`. Live `manifest.json` is untouched.
   * Upon transition to `User_Active`, asset is moved to `<deploy_dir>/assets/look-v{N}.glb`, hardlinked to `data/current/`, committed atomically via `manifest.json`, and revealed conversationally.
5. **AssetManifest Schema (`manifest.json`):**
   ```json
   {
     "current_version": 3,
     "versions": [
       {
         "version": 3,
         "glb_filename": "look-v3.glb",
         "sha256": "4a7b...",
         "created_at": 1718000000.0,
         "status": "ok",
         "has_face": true,
         "speech_indicator_mode": "viseme_shapekeys",
         "capabilities": {"has_head": true, "has_arms": true, "has_legs": true, "has_face": true},
         "viseme_shape_keys": ["viseme_A", "viseme_B", "viseme_C", "viseme_D", "viseme_E", "viseme_F", "viseme_G", "viseme_H", "viseme_X"],
         "animation_clips": [{"name": "idle_lookaround", "loop": true, "duration_s": 4.0}, {"name": "move", "loop": true, "duration_s": 1.0}, {"name": "think", "loop": true, "duration_s": 3.0}],
         "bounds": {"height_m": 1.65, "width_m": 0.55, "depth_m": 0.32},
         "look_spec": { /* Full LookSpec JSON for zero-recompile rollback */ }
       }
     ]
   }
   ```

---

## Presence & Window Placement (`brain/presence/`)

### 1. Telemetry Bridge & User Presence (`desktop_bridge.py`)
* Implements `org.deskmate.Presence` (`UpdateState(json)`).
* Subscribes to system/session D-Bus signals for user activity state:
  * `org.freedesktop.ScreenSaver` / `org.kde.screensaver` (`ActiveChanged`).
  * `org.freedesktop.login1.Session` (`LockedHint`, `IdleHint`).
* State Machine:
  * **`User_Away`:** Screensaver active, session locked, or display sleeping.
  * **`User_Idle`:** No window/pointer activity for longer than `idle_after_s` (default 10m).
  * **`User_Active`:** Active window interaction and unlocked session.

### 1a. Return Greeting (`_handle_presence_transition`)
* On `User_Away -> User_Active`, unless `greet_on_return` is off or `greet_cooldown_s` has not elapsed (a just-revealed look always greets), the greeting is delivered exactly like a model reply, in this order: store it as an `assistant` interaction (`provider = "presence"`), broadcast `chat_response`, broadcast `play_gesture` (`greet`), then speak it (after the TTS warm-up above). The text must reach chat and history even if the voice is slow, falls back, or the overlay is not connected when the speech envelopes are sent.
* **The words are the character's own.** The text is written by the local model with the character's system prompt (persona, traits, mood, look, memories), told the time of day and the last six greetings so it does not repeat itself, in parallel with the wait for the overlay. If the model is unavailable, takes longer than 15 s, or answers with nothing usable or more than 300 characters, one of the fixed lines (`greet.return.*`) is used. A just-revealed look keeps its fixed show-off line. Greetings given are remembered in `agent_state.recent_greetings`. The greeting after a personality load uses the same writer.
* The `presence.transition` event's `greeted` flag means the greeting text was chosen and delivered, not that audio played; audio outcome is the separate `speech.chunk` event (`backend`, `synth_s`).

### 2. Non-Intrusive Placement (`placement.py`)
Returns screen-local `Placement(x, y, screen_name, hidden)`:
* **No Active Window:** Bottom-right margin corner of primary monitor.
* **Active Window:** Evaluates display corners in sequence (`bottom-right`, `bottom-left`, `top-right`, `top-left`); selects first with zero collision.
* **Maximized / Colliding:** Migrates to secondary display matching `display_affinity`.
* **Fullscreen:** Migrates to secondary screen; if single display, emits `hidden = true`.

---

## IPC Server & Security (`brain/ipc/server.py`)

### 1. Connection Handshake & Security
* **Origin & Host Protection:** Verifies HTTP `Origin` header (must match `allowed_origins`; native clients omitting `Origin` are accepted). Validates `Host` header against `127.0.0.1:8765` and `localhost:8765` to block DNS-rebinding.
* **Client Handshake:**
  * Client sends `hello`:
    ```json
    {
      "type": "hello",
      "timestamp": 1718000000.0,
      "payload": {
        "protocol_version": 1,
        "client_type": "overlay",
        "client_id": "desktop_primary",
        "capabilities": ["audio_in", "audio_out", "3d_glb", "shared_filesystem", "desktop_presence"]
      }
    }
    ```
  * Daemon replies with `welcome`:
    ```json
    {
      "type": "welcome",
      "timestamp": 1718000000.1,
      "payload": {
        "protocol_version": 1,
        "asset_dir": "<deploy_dir>/data/current",
        "manifest": {
          "current_version": 3,
          "versions": [
            {
              "version": 3,
              "glb_filename": "look-v3.glb",
              "sha256": "4a7b...",
              "created_at": 1718000000.0,
              "status": "ok",
              "has_face": true,
              "speech_indicator_mode": "viseme_shapekeys",
              "capabilities": {"has_head": true, "has_arms": true, "has_legs": true, "has_face": true},
              "viseme_shape_keys": ["viseme_A", "viseme_B", "viseme_C", "viseme_D", "viseme_E", "viseme_F", "viseme_G", "viseme_H", "viseme_X"],
              "animation_clips": [{"name": "idle_lookaround", "loop": true, "duration_s": 4.0}, {"name": "move", "loop": true, "duration_s": 1.0}, {"name": "think", "loop": true, "duration_s": 3.0}],
              "bounds": {"height_m": 1.65, "width_m": 0.55, "depth_m": 0.32}
            }
          ]
        },
        "config": {
          "presence": {"avatar_width_px": 320, "avatar_height_px": 320},
          "shortcuts": {"toggle_interaction": "Meta+Alt+D", "push_to_talk": "Meta+Alt+M", "push_to_talk_mode": "hold"}
        }
      }
    }
    ```
* **Client ID Collision:** Drops older socket with close code `4409` (`Client ID Replaced`).

### 2. Standardized Event Payload Schemas

```json
// Daemon -> Client
{"type": "chat_response", "timestamp": 1718000000.0, "payload": {"utterance_id": "utt_1", "text": "Hello!", "provider": "local", "escalated": false, "rationale": "chat"}}
{"type": "set_position", "timestamp": 1718000000.0, "payload": {"x": 100, "y": 200, "screen_name": "DP-1", "duration_ms": 900, "hidden": false}}
{"type": "status_update", "timestamp": 1718000000.0, "payload": {"state": "idle" | "thinking" | "rebuilding" | "listening" | "speaking"}}
{"type": "appearance_progress", "timestamp": 1718000000.0, "payload": {"stage": "designing" | "building" | "done" | "staged" | "failed", "label": "Building the 3D model...", "source": "user" | "api" | "autonomous", "version": 4, "error": "..."}}
{"type": "mood_update", "timestamp": 1718000000.0, "payload": {"mood": "content", "energy": 60.0, "valence": 50.0, "stress": 20.0}}
{"type": "play_gesture", "timestamp": 1718000000.0, "payload": {"clip": "greet", "loop": false, "intensity": 0.5}}
{"type": "config_update", "timestamp": 1718000000.0, "payload": {"presence": {}, "shortcuts": {}}}

// Reserved V2+ Sub-Agent Task & Permission Events (Daemon -> Client):
{"type": "agent_task_progress", "timestamp": 1718000000.0, "payload": {"task_id": "t_1", "plan_id": "p_1", "description": "Scanning repository", "percent": 45}}
{"type": "agent_task_complete", "timestamp": 1718000000.0, "payload": {"task_id": "t_1", "plan_id": "p_1", "status": "completed", "result_summary": "Done"}}
{"type": "agent_permission_request", "timestamp": 1718000000.0, "payload": {"task_id": "t_1", "skill_id": "terminal", "tool_name": "bash", "command_preview": "git clean -fd", "risk_level": "critical"}}

// Client -> Daemon
{"type": "user_text_input", "timestamp": 1718000000.0, "payload": {"text": "Hello", "client_id": "desktop_primary"}}
{"type": "audio_stream_start", "timestamp": 1718000000.0, "payload": {"stream_id": "s_1", "sample_rate": 16000, "encoding": "pcm16le", "channels": 1}}
{"type": "audio_stream_chunk", "timestamp": 1718000000.0, "payload": {"stream_id": "s_1", "seq": 0}}
{"type": "audio_stream_end", "timestamp": 1718000000.0, "payload": {"stream_id": "s_1"}}
{"type": "interaction_state", "timestamp": 1718000000.0, "payload": {"state": "active" | "idle", "client_id": "desktop_primary"}}

// Reserved V2+ Sub-Agent Permission Response (Client -> Daemon):
{"type": "agent_permission_response", "timestamp": 1718000000.0, "payload": {"task_id": "t_1", "decision": "allow_once" | "always_allow" | "deny"}}
```

### 3. Administrative REST Surface (`brain/main.py`)

`brain/main.py` wires the daemon and holds the routes; the shared state is `brain/app_state.py`, the chat and speech pipeline (speaking, presence, the return greeting) `brain/pipeline.py`, the background loops `brain/background.py`.

The daemon exposes an asynchronous FastAPI HTTP service. FastAPI automatically synthesizes and serves interactive OpenAPI 3.1 specifications (`/openapi.json` and `/docs`) directly from Pydantic models.

The primary administrative endpoints and concrete wire payloads include:

#### `GET /health`
* **Status:** `200 OK`
* **Response Body:**
  ```json
  {
    "status": "ok",
    "name": "Deskmate",
    "active_voice": "piper:en_US-lessac",
    "voice_degraded": false,
    "presence": "User_Active",
    "traits": {
      "openness": 50.0,
      "formality": 75.0,
      "extraversion": 50.0
    },
    "mood": {
      "energy": 60.0,
      "valence": 50.0,
      "stress": 20.0
    }
  }
  ```

#### `POST /chat`
* **Headers:** `Content-Type: application/json`
* **Request Body:**
  ```json
  {
    "text": "What is the capital of Japan?",
    "speak": true
  }
  ```
* **Status:** `200 OK`
* **Response Body:**
  ```json
  {
    "status": "ok",
    "utterance_id": "utt_1718000000_1"
  }
  ```
* **Behavior:** Processes dialogue through the router, logs to SQLite `interactions`, broadcasts `chat_response`, and emits `speech` (with synthesized audio and visemes) over WebSocket.

#### `GET /appearance/options`
What a look can be built from, for the Admin app's Build page ([ADR_BUILD_YOUR_LOOK.md](ADR_BUILD_YOUR_LOOK.md)). Read-only: it reads the deploy directory and runs nothing.

* **Status:** `200 OK`
* **Response Body:** `materials` (the surface materials) and `bodies`, one per body a look may use (held bodies are left out), the built-in primitives first, then the standard humanoids, then installed models, each alphabetical. Each body has `id`, `kind` (`quaternius`, `converted`, `installed`, `procedural`), `credit`, `has_face`, `note` (set for a textured installed body, which keeps its own colors), `animations` (the libraries that fit it, as `/api/animations`; `null` if its rig was never inspected) `colors` (what colors what, so the page can switch off a color nothing uses: `body` (palette entries that color the body: `primary` for a built-in one, `hair` for a body whose model has hair, eyebrow or eyelash materials), `surface`, `outfit`, `footwear`, `accessories` (per socket), `models` (accessory model files, which keep their own colors) `hair_models` (the accessory model files that are hair or a beard, which `palette.hairstyle` colors) and the `reasons` to show) and `controls`: `outfit`, `footwear`, `proportions` and `accessories` (one entry per socket; each also has `models`, the items that are model files with their `offset`, `scale` and `rotation`, which the page can draw itself). Every control is `{available, choices, reason}`; `reason` says why one is not available, for the page to show. What is offered is what validation accepts.

#### Model settings: `/appearance/model-settings/...`

The Model settings page's routes ([ADR_MODEL_SETTINGS_PAGE.md](ADR_MODEL_SETTINGS_PAGE.md)). A body is named by id (`custom:<name>` or an installed standard humanoid) and `brain/appearance/model_settings.py` turns it into the files beside the model; no path is ever accepted. An id that is not an installed model is `422`.

* **`GET .../models`:** `{models: [{id, held, customised, problems, credit}]}`, held bodies included.
* **`GET /appearance/model-settings?body=`:** the body's `settings`, `stale` entries, `choices` (`roles`, the fitting `libraries` with each clip's default roles, `has_rig`, `sockets`, `items`, `model_items`, `limits`), the old `pose_file`, `face`, `credits` and `licence_asks`, and `in_current_look`.
* **`POST .../validate`** `{body, settings}` → `{ok, errors, stale}`; **`PUT /appearance/model-settings`** `{body, settings}` validates against what is installed and writes `<model>.config.json` atomically (`422` with `{errors, stale}` and nothing written otherwise; a document with nothing in it removes the file); **`DELETE .../stale?body=`** drops the entries that name something gone.
* **`PUT .../hold`** `{body, reason}` (no reason releases), **`PUT .../credits`** `{body, credits}`, **`PUT .../face`** `{body, face}`: the hold marker, the credit record and the face landmarks (numbers of `eye_l`, `eye_r`, `mouth`, 0 to 1), each its own file.
* **`POST .../alignment`** `{body, settings}` (`202`): a preview (poll with the `/appearance/preview` routes) of the body with one item in every socket it carries, built with `settings` handed to the generator as `--settings-override`; it saves nothing. **`POST .../rebuild`** `{body}` (`202`): builds the current look again as a new version, only when it is on that body.

#### `POST /appearance/preview`, `GET /appearance/preview/{id}`, `GET /appearance/preview/{id}/picture`, `DELETE /appearance/preview/{id}`
A throwaway build of a LookSpec for the Admin app's Build page ([ADR_BUILD_YOUR_LOOK.md](ADR_BUILD_YOUR_LOOK.md)). The request body is a LookSpec, validated against the catalogs as for `/appearance/generate` (`422` if refused). Nothing is published: no manifest entry or version number, no change to the live look or its files, no memory note and no progress event, so the overlay does not reload. It takes the build lock like any build, so it waits for one under way and a look change waits for it; only one preview runs at a time (`409` for a second).

* **`POST` response (`202`):** `{id, state, summary, error, created_at, has_picture}`; `state` is `queued`, `building`, `rendering`, `ready`, `failed` or `cancelled`. Poll `GET /appearance/preview/{id}` (`404` for an unknown id).
* **`GET .../picture`:** the PNG, once `ready` (`404` before). The newest three finished pictures are kept, under the workspace's build scratch; all are removed at brain start and stop.
* **`DELETE`:** cancels the preview if it is running (its Blender process is stopped) and deletes its picture.

#### `POST /appearance/generate`
* **Headers:** `Content-Type: application/json`
* **Request Body:** LookSpec JSON payload.
* **Status:** `202 Accepted`
* **Response Body:**
  ```json
  {
    "status": "building",
    "task": "appearance_generation"
  }
  ```

#### `POST /appearance/revert`
Steps back exactly one version (the tool's no-version form). Restoring a numbered look is a tool/skill request to the companion.

* **Status:** `200 OK`
* **Response Body:**
  ```json
  {
    "status": "ok",
    "reverted_to_version": 2
  }
  ```

#### `POST /reflect`
* **Status:** `200 OK`
* **Response Body:**
  ```json
  {
    "status": "ok",
    "notes_created": 2,
    "trait_deltas": {"formality": 2.0}
  }
  ```

#### Streaming & Asset Endpoints:
* `GET /audio/{utterance_id}.wav` $\to$ Streams temporary utterance audio (`audio/wav`).
* `GET /assets/{filename}` $\to$ Streams runtime `.glb` models from `data/current/` (`model/gltf-binary`).
* `WS /ws/overlay` $\to$ Presentation WebSocket hub.

#### Reserved V2 Administrative Endpoints:
* `GET /voice/catalog` $\to$ Returns the active in-memory voice catalog parsed from `config.toml`.
* `POST /voice/pin` $\to$ Body `{"pinned": bool}`; freezes/unfreezes autonomous voice evolution in `agent_state`.
* `POST /voice/revert` $\to$ Restores previous active voice from `agent_state.previous_voice_id`.
* `DELETE /skills/{skill_id}/permissions` $\to$ Clears persistent SQLite pre-approved tool execution permissions.
* `POST /tasks/{task_id}/cancel` $\to$ Cancels an active sub-agent task or plan DAG and terminates child processes.

---

## Subsystem Verification & Testing (`brain/tests/`)

### Hermetic CI Test Harness Patterns
Automated unit and integration test runs must execute with zero external network dependencies, no local GPU/audio hardware, and complete isolation:
* **HTTP & Cloud Mocking:** Use `httpx.MockTransport` or custom transport handlers to intercept HTTP requests to local/cloud LLM endpoints, remote TTS (`tts-serve`), and remote STT servers.
* **Mock Subclass Adapters:** Use mock subclasses of `LLMClient`, `TTSBackend`, and `STTBackend` to test routing, timeout failovers, and cooldown logic deterministically in memory.
* **In-Memory SQLite:** Use SQLite in-memory databases (`sqlite3.connect(":memory:")`) to test database initialization, trait clamping, exponential decay math, and state persistence with microsecond execution speed.

### Test Suites
* **`test_config.py`:** Validates TOML parsing, hot reloading, and fallback on syntax error. Asserts reserved concurrency keys (`max_parallel_slots`, `max_concurrency`, `max_script_workers`) are parsed.
* **`test_router.py`:** Asserts local routing, capability escalation, cloud failover (1 timeout retry, 60s cooldown on 429), empty-completion guards, and open tool registration via `register_tool`.
* **`test_personality.py`:** Tests SQLite bootstrapping, DDL table creation, identity persistence, exponential decay math, and reflection clamping ($\pm 5$ traits, $\pm 20$ mood).
* **`test_voice.py`:** Asserts per-call overrides on `synthesize()`, STT/TTS failovers, and viseme timing calculations.
* **`test_appearance.py`:** Asserts LookSpec validation, 160s timeout handling, Option B staged holding, atomic manifest commits, and Bubblewrap missing-binary detection.
* **`test_presence.py`:** Asserts corner placement logic, multi-monitor migration, and D-Bus logind/screensaver telemetry parsing.
* **`test_ipc.py`:** Tests Origin/Host validation, client handshake (`hello` $\to$ `welcome`), duplicate `client_id` closure (`4409`), dual-delivery payload generation, and unhandled-event graceful passthrough for reserved agent task/permission envelopes (`plan_id` verification).
