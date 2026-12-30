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
* **Skills & Sub-Agent Orchestration:** sandboxed skills, agents and plans of tasks, governed by the Inference Capacity Governor (ICG), are defined in [ADR_SKILLS_AND_AGENT_ORCHESTRATION.md](ADR_SKILLS_AND_AGENT_ORCHESTRATION.md). Third-party skills follow the open Agent Skills (`SKILL.md`) standard; V1 parses, vets and lists them (`brain/skills/agentskills.py`, `importer.py`, `safety.py`; `GET /api/skills` -> `installed`/`rejected`/`budget`) but never executes them or puts them in the prompt. Each skill is enabled/disabled and pinned through `python -m brain.skills.manage` or `POST /api/skills/state` (state in `skill_state`, `brain/skills/state.py`; imports start disabled; enabling needs a typed or clicked confirmation, a flagged skill its name typed; the model cannot reach either). Permission questions for skill runs are asked by the daemon and answered by a click in the overlay (`brain/skills/approval.py`, `permissions.py`). `[llm.*] context_tokens` on every backend sizes the skills prompt budget (`brain/skills/context.py`). MCP tool servers are deferred: [ADR_MCP_INTEGRATION.md](ADR_MCP_INTEGRATION.md).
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
max_parallel_slots = 1                    # Requests the server really handles at once; one is always the companion's, agents get the rest
lend_companion_slot = true                # While the companion is idle an agent may borrow its slot; taken back the moment you speak or type
context_tokens = 8192                     # The loaded model's context window; skills size their prompt budget from it
extra_body = {}                           # Arbitrary engine flags passed into request bodies

[llm.cloud.<provider_name>]               # Keyed table for one or more cloud providers
provider_type = "generic_openai"          # "anthropic", "generic_openai", etc.
base_url = "https://api.example.com/v1"
model = "cloud-reasoning-model"
api_key = "env:DESKMATE_CLOUD_API_KEY"    # Direct string or environment reference
timeout_s = 60.0
max_concurrency = 4                       # Requests at once to this provider; one is kept for the companion
requests_per_minute = 0                   # Agents wait above this many requests in a minute (0 = no limit)
tokens_per_minute = 0                     # ...or this many tokens (0 = no limit)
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
# max_script_workers = 4                   # Sandboxed commands running at once
# find_programs = true                     # A command's program the system lacks (nvm, cargo, pipx, Homebrew, /opt) is looked up like your shell would; you are asked before the sandbox can see it
# program_dirs = []                        # More folders to look in besides your PATH (absolute paths)
# file_audit = "full"                      # skill audit of files and programs: full | reduced | off. Locked in the Admin app
# file_audit_by_skill = {}                 # the same per skill name. Locked in the Admin app
# typed_counts_as_approved = false         # A typed request counts as approval of the access it grants (spoken: never). Locked in the Admin app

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

-- What an assistant turn did (skill name and arguments, long text cut, at most 10),
-- so the conversation shown to the model says what was done and not only what was
-- said; a model shown past replies with "do": [] learns to promise work without
-- doing it. One row per assistant turn that ran an action (turns saved before this
-- table existed have none).
CREATE TABLE IF NOT EXISTS reply_actions (
    interaction_id INTEGER PRIMARY KEY REFERENCES interactions(id),
    actions TEXT NOT NULL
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
* **Viseme Extraction (`lipsync.py`):** Invokes the headless `rhubarb` CLI tool (`-f json -r phonetic <wav_path>`) to extract time-stamped phonetic letter sequences (`A`–`H`, `X`) from generated `.wav` audio. Outputs are mapped to Deskmate's canonical 3D mesh morph targets (`viseme_A`–`viseme_X`) via `blender/viseme_shapekeys.py` (pure Python module). Extraction is bypassed completely if `has_face == false` for the look that was built (the manifest's current version, not the value its LookSpec asked for).
* **Cold-Engine Warm-Up (`TTSPool.warm_up`):** A remote engine that sat idle (or was swapped out across a sleep) can blow its request timeout on the first sentence after a long gap, which sends that sentence to Piper (`voice fallback`, ~12 s) and puts the engine on cooldown. On a `User_Away -> User_Active` transition the daemon therefore sends every remote a throwaway one-word request (`"Hi."`, scratch file `<voice_cache_dir>/_warmup.wav`) *concurrently* with the transition work, and the return greeting waits for it before synthesizing. Best effort: a failed warm-up is logged at info level (`TTS remote '<name>' warmed up in X s` / `warm-up failed after X s`) and never starts a cooldown; only the real request decides a remote is down. It runs only when `greet_on_return` is on and a remote is configured.
* **Keep-Warm (`voice.tts.keep_warm_s`, default 180, 0 = off):** a background loop sends every remote the same throwaway request after that many seconds with no speech or warm-up, so an engine does not go cold while the user is present but quiet. Skipped while presence is `User_Away` (the return warm-up covers that) and whenever the pool has spoken within the interval; scratch file `<voice_cache_dir>/_keepwarm.wav`. Read live, so a config reload changes it without a restart. Best effort, same failure handling as the warm-up above.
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
3. **Subprocess Sandboxing Standard:** Background script execution utilities standardize on Bubblewrap (`bwrap`) isolation on Linux (`brain/skills/sandbox.py` over `brain/process.py`, with shared memory, CPU and process limits from `brain/skills/limits.py`, which needs a systemd user manager; network off unless approved, and then an isolated one (`brain/skills/network.py`, which needs `slirp4netns`) that reaches neither this machine nor, unless separately granted, the local network; skill commands reach it through `brain/skills/runtime.py`; the Blender, thumbnail, TTS and lip-sync subprocesses do not use it). If `bwrap` is missing on a host attempting to run sandboxed subprocesses, the execution utility fails fast with `RuntimeError("Bubblewrap ('bwrap') is required for sandboxed skills. Install 'bubblewrap' via your system package manager.")`.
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

### 1. Telemetry Bridge & User Presence (`brain/presence/`)
The state machine and payload types are platform-neutral (`brain/presence/state_machine.py`: `PresenceState`, `PresenceSignals`, `PresenceStateMachine`); `brain.main` picks one of two sources by `os.name` and depends only on the shared `PresenceSource` `Protocol` (`brain/presence/sources/base.py`), never on either source module directly (docs/ADR_WINDOWS_PORT.md §2.4). Both sources deliver the same `WindowState`/`ScreenInfo` shape and presence signals; placement logic (`placement.py`, below) does not know or care which produced them.
* **Linux (`brain/presence/sources/linux_kde.py`, `LinuxKdeDesktopSource`):** implements `org.deskmate.Presence` (`UpdateState(json)`), fed by the KWin script (`adapters/kwin/`). Subscribes to system/session D-Bus signals for user activity state:
  * `org.freedesktop.ScreenSaver` / `org.kde.screensaver` (`ActiveChanged`).
  * `org.freedesktop.login1.Session` (`LockedHint`, `IdleHint`).
* **Windows (`brain/presence/sources/windows.py`, `WindowsDesktopSource`):** no desktop-environment script to feed it, so it runs inside the brain process on its own thread with a Win32 message loop (`SetWinEventHook`, `WTSRegisterSessionNotification` and a `SetTimer` all need one), talking back to the daemon's asyncio loop with `asyncio.run_coroutine_threadsafe`. Plain `ctypes`, no `pywin32` dependency.
  * **Active window and moves:** `SetWinEventHook(EVENT_SYSTEM_FOREGROUND)` plus `EVENT_OBJECT_LOCATIONCHANGE` (filtered to the tracked foreground window), coalesced through a 100 ms trailing debounce -- the same cadence as the KWin script's own `sendTimer`. Window rectangle via `DwmGetWindowAttribute(DWMWA_EXTENDED_FRAME_BOUNDS)` (excludes the invisible resize border `GetWindowRect` would include).
  * **Monitors:** `EnumDisplayMonitors`/`GetMonitorInfoW` for each monitor's physical rect and device path (`\\.\DISPLAY1`, used as `screen_name` -- Windows has no KWin-style output connector name, and does not match Qt's own, friendly-name `QScreen::name()`; see docs/SPEC_OVERLAY.md's windowing section for how the overlay resolves the two), `GetDpiForMonitor(MDT_EFFECTIVE_DPI)` for its scale.
  * **Coordinates:** physical pixels from Win32 are converted to the overlay's scaled space with `monitor_origin + (physical - monitor_origin) / scale`, as plain, platform-independent functions (`to_qt_coordinate`/`to_qt_rect`) so they are unit-testable without `ctypes`. Confirmed live on real mixed-DPI hardware (one monitor at 100%, the other at 150%), not only in the unit tests.
  * **Idle:** `GetLastInputInfo`, polled every 5 s -- a direct measure of real input-device activity, strictly better than the Linux source's own event-inferred proxy (no KWin-script equivalent of this API exists).
  * **Lock/unlock:** `WTSRegisterSessionNotification` + `WM_WTSSESSION_CHANGE` on a hidden message-only window. Windows has no separate "screensaver active" concept the way Linux's `org.freedesktop.ScreenSaver`/`logind` do, so `screensaver_active`/`idle_hint` stay `False` always on this source; `locked_hint` plus the real idle timer are enough to reach all three states correctly.
  * **Ignoring windows:** minimized (`IsIconic`), cloaked (`DwmGetWindowAttribute(DWMWA_CLOAKED)`), the shell itself (`GetShellWindow` plus known shell class names), and the overlay's own window -- by process id, confirmed via its real image name (`QueryFullProcessImageNameW`), not the PID alone.
  * **64-bit handle correctness:** every Win32 function used that returns a handle or pointer gets an explicit `restype` set; `ctypes`' own default (`c_int`) silently truncates a real 64-bit handle on Windows x64, which fails or crashes later with no obvious cause pointing at this.
* **The neutral switch (`PresenceConfig.enabled`, default `True`):** replaces what `dbus_service_name = ""` used to mean by itself. An existing Linux config that disables presence the old way (`dbus_service_name = ""`) still does, on either platform (`PresenceConfig.active` is `enabled and dbus_service_name != ""`).
* State Machine (unchanged by the split):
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

## Running a skill's commands (`brain/skills/runtime.py`)

`AppState.skill_runtime.run(skill, command, access, task)` is the only way a skill's command is run. The skill must be installed and enabled (a name that is unknown, ambiguous or disabled is refused before anything is asked). The permission broker then decides what it may touch, asking the user as the ADR describes, and the sandbox runs the command with exactly that, under the shared resource limits, with every step in the audit log. The deployment folder and the brain's code are never grantable. `[skills]` settings (`max_script_workers` at start-up, `file_audit` and `file_audit_by_skill` on every run) come from the live configuration. The agent loop's `run` action (`brain/agents/loop.py`) calls it.

**A task's own folders** (`brain/agents/folders.py`). Every command has a fresh sandbox, so a task's commands also see two folders of the task's area in the workspace (`<workspace_dir>/agent_tasks/<task_id>/`): `/tmp/task` (`scratch/`), read and written by the commands, lasting for the task and removed when it ends, emptied if a command leaves more than 200 MB there; and `/tmp/outputs` (`outputs/`), read-only to commands, where the brain saves the whole of an output the helper is shown only the start and end of (up to 2 MB per command), with how to read it in pieces. Neither needs permission: both start empty and hold only what the task's own commands produced. Saved outputs are removed after seven days. Commands cannot write to `outputs/`, so nothing a skill leaves behind can steer where the brain writes. A plan's later tasks do not see an earlier task's folders by themselves: the earlier result names the saved outputs' folder, and reading it is asked about like any folder. A plan step that writes under `/tmp` does not raise the oversight level.

**What is going on now.** With the hand-off available, the companion's prompt says whether a background job is running or waiting, and, when none is, that a request for a job done or promised earlier means starting it again.

**What a failed command could not see** (`brain/skills/unseen.py`). From the audit trace, a failed run reports the files it was refused or told do not exist that *are* on this computer (at most eight; the system folders, the sandbox's own and what the run was given are left out), writes a `run.unseen` record, and returns them with the result. The helper is told which it may ask for with `read`/`write` and which are never shown (keys and settings: enter the value in the skill's settings instead). If the task then fails, its error names them ("A command could not see ..."), so the user is told too. Nothing is traced, and so nothing reported, when `file_audit = "off"`.

**Vetting a flagged skill.** A flagged skill is asked about every time. `python -m brain.skills.manage vet <skill>` (or `POST /api/skills/vet` with `confirm_text`) records that the user reviewed it, after they type its name, so that its access questions also offer "Always allow". The mark is stored like an answer and is tied to the skill's files: any change, an update included, lapses it. `unvet` removes it and every "always allow" answer saved for the skill (changed 2026-12-04: they had stayed in force). It does not change what the sandbox refuses, and not the "Allow this step of the task?" questions, which come from the plan's oversight; those have their own "Always allow" for a program, for every skill, offered only for a step with no network and no change outside the task's folder (`manage forget-program <program>` takes it back). No model or voice request can set it.

**What helps a helper finish.** A command may ask for `local_network` (a separate question) and is told when a skill's saved address is on the user's network; `/tmp` paths are never asked for; a plan may end with a "done" step and may name a skill it has yet to search for; and a helper's search that matches nothing lists the few installed skills (the status page search does not).

**Programs outside the system's folders** (`brain/skills/programs.py`). The sandbox shows `/usr` and searches `/usr/bin:/bin`, so a program installed for one user (nvm, cargo, pipx, `~/.local`, `/opt`, Homebrew) and the interpreter its first line names (`#!/usr/bin/env node`) are invisible to it. For the first word of a command that the system lacks, `ProgramFinder` looks it up on the PATH the user's own login shell reports (read once, kept ten minutes) plus the daemon's PATH, the usual install folders and `[skills] program_dirs`. It works out the least that must be shown: the program's own file, its package (the folder below `node_modules` or `site-packages`), or its virtual environment; the links to recreate so the command is found by name; and the folders to add to the sandbox's search path, after the system's own so that nothing can stand in for a system command. Each folder or file is a `program` permission the user answers like any other ("always allow" is tied to the skill's files; a flagged skill asks every time), shown read-only at its own path. A skill or a model can only name a program; where it is, and what is refused (the system trees, the deployment, the code, `.ssh`, `.gnupg`, `.config` and other places for keys), is decided by the daemon (`sandbox.check_grant(..., program=True)`; a hidden install folder such as `~/.nvm` is allowed for a program, never for an ordinary grant). A program whose own folder holds more than that (libraries beside it) fails in the sandbox with the system's message rather than being given its whole install. `find_programs = false` runs only what the system has. Programs found in `/usr/local/bin` and the like need only the search path and no question.

### Agent tasks

`[agents]` (`enabled = true`, `backend = "auto"`, `max_turns = 25`, `max_tokens = 200000` estimated for the whole task, `reply_tokens = 3000` for one reply, `timeout_s = 300` (not counting time waiting for the user's answer), `request_timeout_s = 180` (one model request of a task, instead of the provider's `timeout_s`), `max_running = 2`, `max_queued = 16` waiting tasks kept as database rows, `notify_over_s = 60`, and the plan limits `plan_max_tasks`, `plan_max_turns`, `plan_max_tokens`, `plan_max_chain_s`, `plan_timeout_s`) sets what the companion's `start_task` action may start and each task's budgets. The agent loop, the plan clearing, the manager, the slot lending (`[llm.local] lend_companion_slot`) and Dedicated Task Mode are described in [ADR_SKILLS_AND_AGENT_ORCHESTRATION.md](ADR_SKILLS_AND_AGENT_ORCHESTRATION.md), "Agents, as built". Code: `brain/agents/` (`store.py`, `plan.py`, `loop.py`, `manager.py`, `request.py`, `stop.py`), `brain/capacity.py`.

## Skill audit log (`brain/skills/audit.py`)

`<deploy_dir>/logs/skill_audit/YYYY-MM-DD.jsonl` (the date in UTC): one JSON object per line, only appended to, directory mode `0700`, files `0600`, never granted to a sandbox. Nothing deletes old files. A monitoring process follows these files; it should tolerate event types and fields it does not know, and move to the next file when the date changes. Every record has `v` (format version, `1`), `ts` (Unix time), `event` and `run` (an id shared by all records of one run; `null` for records outside a run).

| `event` | Other fields |
|---|---|
| `run.start` | `skill`, `skill_dir`, `command`, `read_paths`, `write_paths`, `network`, `local_network`, `env_names` (never values), `timeout_s`, `file_audit` (`full`, `reduced`, `off`) |
| `run.paused`, `run.resumed` | (at the memory cap) |
| `memory.excess_requested` / `memory.excess_answered` | `used_bytes`, `cap_bytes`, `new_cap_bytes` / `allowed` |
| `run.stopped` | `reason` |
| `run.end` | `returncode`, `timed_out`, `stopped`, `duration_s`, `stdout_chars`, `stderr_chars`, `stdout_truncated`, `stderr_truncated` |
| `run.failed` | `error`, `detail` (refused grant, missing sandbox, setup failure, cancellation) |
| `net.blocked` | `destinations` refused to this run, `local_network` |
| `net.flow.open` | `proto`, `dest`, `port`, `source_port`, `via`: `out`, `blocked` (dropped) or `sandbox` (the run's own loopback, never this machine's) |
| `net.flow.identified` | `dest`, `port`, `source_port`, `via`, `protocol` (`tls`, `http`, `ssh`, `unknown`); `name` (TLS server name or HTTP `Host`), `method`, `banner` or `first_bytes` |
| `net.http.request` | each request on an unencrypted HTTP connection: `dest`, `port`, `source_port`, `via`, `method`, `path` (as sent, **query included**; the site's name is in the flow's `net.flow.identified`), `truncated` if over 4096 bytes. Repeats are all recorded |
| `net.http.limit` | `limit`: more requests than this in one run are counted, not recorded |
| `net.dns.query` | `name`, `type`, `dest`; each name and type once per run |
| `net.flow.progress`, `net.flow.close` | the flow's `proto`, `dest`, `port`, `source_port`, `via`, `bytes_out`, `bytes_in`, `packets_out`, `packets_in`, `seconds`; progress every 15 s for active flows |
| `net.flow.limit` | `limit`: more flows than this are counted, not recorded |
| `net.watch.summary` | `flows`, `flows_not_recorded`, `requests_not_recorded`, `packets`, `packets_dropped` (dropped by the kernel before being read) |
| `net.watch_incomplete` | the watcher did not finish; the run's last traffic may be missing |
| `net.connect` | Windows only (`brain/skills/network_windows.py`'s `WindowsNetworkBroker`, docs/ADR_WINDOWS_PORT.md §2.5): one record per connection request, in place of the Linux rows above (no packet capture, no flow/DNS/HTTP detail -- only the connection itself). `dest`, `port`, `via` (`out`: handed to the run; `blocked`: a local destination without `local_network`; `refused`: the connection attempt itself failed, with `error`); `out` also has `proto` (`tcp`) and `source_port` |
| `files.list` | Windows only (`brain/skills/files_windows.py`'s `WindowsFilesBroker`, docs/ADR_WINDOWS_PORT.md §2.5, spike S4): one record per `os.listdir` call brokered for a run, in place of the Linux `file.open` (`mode: "list"`) row above. `path` (as resolved), `via` (`out`: listed, with `count`; `blocked`: not one of the run's own granted paths; `refused`: the path itself could not be listed, with `error`) |
| `file.open` | `path` (where it led), `mode` (`read`, `write`, `readwrite`, `list`, `path`), `asked` if the name used differs, `create`, `truncate`, `error` (such as `ENOENT`, `EROFS`, `EACCES`) |
| `file.lookup` | a file looked at without being opened (its details, whether it exists or may be used, where a link points): `path`, `error` |
| `file.change` | `op` (`delete`, `rmdir`, `mkdir`, `mknod`, `rename`, `link`, `symlink`, `truncate`, `chmod`, `chown`, `setxattr`, `removexattr`, `touch`), `path`, `to` (rename and links: the new name, or what a symlink points at), `error` |
| `proc.exec` | each program started: `program`, `args` (**may hold secrets**), `args_truncated`, `error`. The first is the run's command |
| `unix.connect`, `unix.bind` | a local socket used or made: `path` (`@name` for an abstract one), `error` |
| `trace.limit` | `reading`: more than 20,000 distinct reads and lookups, or 20,000 other records, in one run; the rest are counted |
| `trace.summary` | `level`, `recorded`, `repeats`, `skipped` (left out by `reduced`), `not_recorded`, `unparsed_lines` |
| `trace.incomplete` | `reason`: the command was never seen to start |
| `permission.asked`, `permission.answered` | `request`, `skill`; asked: `kind`, `title`, `lines`, `choices`; answered: `decision`, `how` |
| `permission.used_task_grant`, `permission.used_stored`, `permission.granted_by_companion`, `permission.granted_in_advance`, `permission.stored` | `items` as `[what, target]` pairs; `skill` (not for `granted_in_advance`, which has `how`: `typed` or `confirmed`) |
| `permission.outdated` | `skill`: it changed, so earlier "always allow" answers do not count |
| `permission.refused`, `permission.revoked` | `skill`, `reason` / `removed`, `by` |
| `skill.state`, `skill.state_refused` | `skill`, `by`, and `enabled`/`pinned`/`alias` or `reason` |

**Files and programs** (`brain/skills/trace.py`): traced from outside the sandbox from the moment the skill's command starts. Each distinct access is recorded once per run, at its first occurrence, and later ones are only counted, so the order of repeated operations is not preserved. `path` is as the skill sees it. A record with `cwd_assumed` was given a relative name and completed with the directory that process was last seen in; `relative` means no directory was known. To stop the record being sidestepped, every sandbox refuses `io_uring`, seccomp listeners and untraced children (`brain/skills/seccomp.py`), at every level.

**How much is kept:** `[skills] file_audit` is the level for every run, and `file_audit_by_skill` overrides it by the name of the skill's directory, for skills that have earned trust. Both are read-only in the Admin app.

| Level | Files and programs |
|---|---|
| `full` (default) | everything above |
| `reduced` | all changes, programs, local sockets and opens, except successful or not-found reads under the system directories; lookups only when they failed, and not the system's not-found ones |
| `off` | nothing (no `file.*`, `proc.*`, `unix.*` or `trace.*` records) |

Runs, grants, memory events and all network records are written at every level.

Not recorded: file contents, what was written to a file, environment variables, what was sent or received over the network apart from names and HTTP request addresses, anything inside encrypted connections (including their addresses), HTTP headers other than `Host`, program output, DNS answers, and work done through files already open. `protocol` is judged from the first bytes only, so it says what a connection started as, not everything carried inside it. A TLS name is the client's claim. HTTP addresses and program arguments can carry passwords and tokens: treat the log as secret. Worth watching: `via` of `blocked` or `sandbox`, a `protocol` that does not suit its `port`, `unknown` protocols, UDP other than port 53, unusual DNS names or `TXT` queries, data in HTTP query parameters, large `bytes_out`, writes or lookups outside the granted paths, `EACCES`/`EROFS` errors, programs a skill has no reason to start, any `*.limit`, dropped packets or unparsed lines, and a `run.start` with no `run.end` or `run.failed`.

---

## IPC Server & Security (`brain/ipc/server.py`)

### 1. Connection Handshake & Security
* **Access token (`brain/auth.py`):** every HTTP request and WebSocket connection must send `Authorization: Bearer <token>`; without it HTTP answers `401` and the socket is closed with `1008` before it is accepted. The one exception is `GET /health`, which without the token answers only `{"status": "ok"}`. The token is one random value in a file with mode `0600`, made by whichever service starts first: `$DESKMATE_AUTH_TOKEN_FILE`, else `[server] auth_token_file`, else `~/.config/deskmate/auth_token`. The overlay (which knows only the variable and the default) and the Admin app read it themselves; `python -m brain.auth` shows it. A changed file takes effect without a restart, within about 2 s: browsers must sign in again, open sockets are closed with `4401` (the overlay reconnects with the new token) and event streams end. Write a new token of at least 32 characters into the file, or delete it to have one made; as with `config.toml`, an unusable change is logged and the previous token stays in force. It keeps out web pages, other users and sandboxed skills, not an unsandboxed program running as the same user.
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

// Agent Task & Permission Events (Daemon -> Client):
{"type": "agent_task_progress", "timestamp": 1718000000.0, "payload": {"task_id": "t_1", "plan_id": "p_1", "description": "Scanning repository", "percent": 45}}
{"type": "agent_task_complete", "timestamp": 1718000000.0, "payload": {"task_id": "t_1", "plan_id": "p_1", "status": "completed", "result_summary": "Done"}}

// Permission questions (brain/skills/approval.py), sent to overlay clients only, and again to one that (re)connects:
{"type": "agent_permission_request", "timestamp": 1718000000.0, "payload": {"request_id": "random", "kind": "access" | "task" | "memory" | "test", "skill_id": "local/pdf-tools", "title": "Allow the skill local/pdf-tools to:", "lines": ["Use the internet (any site)"], "choices": ["allow_once", "always_allow", "deny"]}}
{"type": "agent_permission_resolved", "timestamp": 1718000000.0, "payload": {"request_id": "random", "decision": "deny", "how": "clicked" | "typed" | "cancelled" | "shutdown"}}

// Client -> Daemon
{"type": "user_text_input", "timestamp": 1718000000.0, "payload": {"text": "Hello", "client_id": "desktop_primary"}}
{"type": "audio_stream_start", "timestamp": 1718000000.0, "payload": {"stream_id": "s_1", "sample_rate": 16000, "encoding": "pcm16le", "channels": 1}}
{"type": "audio_stream_chunk", "timestamp": 1718000000.0, "payload": {"stream_id": "s_1", "seq": 0}}
{"type": "audio_stream_end", "timestamp": 1718000000.0, "payload": {"stream_id": "s_1"}}
{"type": "interaction_state", "timestamp": 1718000000.0, "payload": {"state": "active" | "idle", "client_id": "desktop_primary"}}

// The user's click, accepted from an overlay client only, for an open question and a choice it offered. (A typed answer
// arrives as `user_text_input` from an overlay and is not treated as chat.) A client's chat turns run one at a time beside
// its message loop, so an answer is handled while a turn is in progress.
{"type": "agent_permission_response", "timestamp": 1718000000.0, "payload": {"request_id": "random", "decision": "allow_once" | "always_allow" | "deny"}}
```

### 3. Administrative REST Surface (`brain/main.py`)

`brain/main.py` wires the daemon and holds the routes; the shared state is `brain/app_state.py`, the chat and speech pipeline (speaking, presence, the return greeting) `brain/pipeline.py`, the background loops `brain/background.py`.

The daemon exposes an asynchronous FastAPI HTTP service. FastAPI automatically synthesizes and serves interactive OpenAPI 3.1 specifications (`/openapi.json` and `/docs`) directly from Pydantic models.

The primary administrative endpoints and concrete wire payloads include:

#### `GET /health`
* **Status:** `200 OK`
* **Without the access token** the body is only `{"status": "ok"}`.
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

#### Skill Permissions (token required, like every route):
* `GET /api/skills/permissions` $\to$ `{"permissions": [{"skill_id", "tool_name", "target", "description", "created_at", "in_force"}]}`, the "always allow" answers; `in_force` is false once the skill changed or is gone.
* `GET /api/skills/settings?skill=<id>` $\to$ `{skill, needs: [{name, secret, required, origin, set, value}]}` (the variables an installed skill reads: declared in its frontmatter (`metadata: deskmate.env: "NAME, OTHER?"`, or OpenClaw's `requires.env` / `primaryEnv`), found in its files, or found in the repository README when it was installed; plus any added by hand; `value` is returned only for a non-secret) and `POST /api/skills/settings` `{skill, name, value}` (`value: null` clears; names that change how programs start or connect, such as `PATH`, `LD_*`, `*_PROXY`, `PYTHON*`, are refused; audited as `skill.setting` by name, never by value). The values are kept in `<deploy_dir>/skill_env.json` (mode 0600, inside the folder no sandbox can be granted), not in `config.toml`, and `SkillRuntime.run` adds exactly the values set for the running skill to its otherwise minimal sandbox environment. `POST /api/skills/updates/check` $\to$ `{skills: [{id, name, source, origin, installed, latest, status: update|current|gone|unchecked|error, reason}]}` (for each skill the importer installed: a ClawHub skill is compared by version; a git skill by `git ls-remote` of its repository and, only if the repository moved, a shallow clone to compare the skill's own files; installs nothing); `POST /api/skills/updates/preview` `{skills: [id]}` $\to$ a preview with `kind: "update"` whose rows carry `update: {installed_commit, installed_tier, files: {added, removed, changed}, changed, widened, keeps_scripts}` (install it with `POST /api/skills/import`: the installed copy is replaced, its `scripts/` folder only if it had been installed, its enabled/pinned state is kept, and a skill that now asks for more tools or is newly flagged is switched off, `changed_by` `update`, and the result says so); `GET /api/skills/hub/search?hub=clawhub&q=&cursor=&safe=true` $\to$ `{hits: [{ref: "owner/slug", name, owner, summary, downloads, stars, categories, suspicious, importable, why_not, url}], next_cursor}` (ClawHub's public search, or its most downloaded skills for an empty `q`; downloads nothing); `POST /api/skills/import/preview` `{url}` or `{hub: "clawhub", refs: ["owner/slug", ...]}` (at most 20 refs: each is downloaded as a ZIP from the fixed host `clawhub.ai`, unpacked defensively, and described like a clone; the answer adds `not_fetched: [{ref, reason}]`; the skills install under `clawhub/` with provenance `clawhub:<version>`) $\to$ `{preview_id, origin, commit, source, skills: [{id, name, description, category, license, status: ok|review|installed|refused, reason, has_scripts, findings, dangerous_tools, tier}], expires_in_s}` (an https address only; clones shallowly into a temporary folder kept 15 minutes, at most 3, installs nothing); `POST /api/skills/import` `{preview_id, skills: [{id, with_scripts, accept_findings, force}]}` $\to$ `{results: [{id, name, status: installed|skipped|refused, skill, tier, scripts_installed, messages}]}` (installs the chosen ones one after another with the importer's checks; they arrive disabled; 400 with a reason when the list has expired); `GET /api/skills/import/{preview_id}/detail?skill=<id>` $\to$ the row's fields plus `path`, `compatibility`, `allowed_tools`, `metadata`, `files` (`{path, size}`, at most 300) and `documents` (`{title, text, truncated}`: the skill's instructions, README/INSTALL/SETUP files in it and the repository's README, each cut to 60,000 characters; text only, never run; 400 when the list has expired); `DELETE /api/skills/import/{preview_id}` discards a list; both writes are audited.
* `GET /api/skills/search?q=<request>&category=<optional>` $\to$ `{"stubs": [{"id", "stub"}], "dropped", "tokens_used", "budget", "decision": {"kind": "none"|"selected"|"choose", "skill_id", "how"}}`: what the skill search finds among the enabled skills (brain/skills/selection.py). Asks no model; the routing model is used only by the agent runtime. A blank query is 400.
* `DELETE /api/skills/{skill_id}/permissions[?tool=&target=]` $\to$ `{"skill", "removed"}`; forgets one skill's, or only the one named.
* `DELETE /api/skills/permissions` $\to$ forgets every skill's.
* In chat, an instruction to take permissions back ("forget my permissions for pdf-tools") is carried out by the daemon and answered without a model call (`brain/skills/permission_chat.py`).
* `POST /api/skills/permissions/test` $\to$ shows a sample question on the overlay and returns `{"decision", "how"}` once answered (also `python -m brain.skills.manage ask-test`). Grants and stores nothing. No route answers a question.

#### Agent Tasks and Plans:
Tasks are started by talking to the companion (the `start_task` action), not over HTTP. A running or waiting task, or a whole plan, can be **cancelled** in these ways:

| From | How | What stops |
| --- | --- | --- |
| Conversation | Ask the companion to stop (the `cancel_task` action) | The task or plan named, else everything |
| Conversation, while the companion is handed over to a task | A message that is only a request to stop | That task |
| Overlay tray menu | "Stop the task", or "Stop all tasks" when there is more than one job; shown from the moment a task starts until no job is running or waiting (`task_cancel` event) | Everything |
| Admin app, Skills page | **Stop** on a task, **Stop plan** on a plan | That task or plan |
| API | `POST /api/tasks/{task_id}/cancel`, `POST /api/plans/{plan_id}/cancel` | That task or plan |

Cancelling cuts off the model request, stops the task's sandboxed commands and frees its slot; a task still waiting never starts. Cancelling the task that proposed a plan cancels the whole plan.

* `GET /api/tasks` $\to$ `{"enabled", "running", "tasks": [{task_id, status, goal, skills, provider, turns, tokens, created_at, updated_at, summary, error, oversight, priority}], "capacity": {...}}`; `GET /api/tasks/{task_id}` $\to$ the same fields plus `"log"` (steps: action, input, output; bounded); `POST /api/tasks/{task_id}/cancel` $\to$ `{"task_id", "cancelled": true}` or 404 if it is not running.
* `GET /api/plans` $\to$ `{"plans": [...]}` and `GET /api/plans/{plan_id}` $\to$ a plan: `{plan_id, status, goal_description, total_tasks, completed_tasks, percent, planner_task, oversight, tasks: [<the task fields above, with depends_on and track>]}`; `POST /api/plans/{plan_id}/cancel` stops the whole plan (404 if it is not running). For a plan, `agent_task_progress` is also sent for its planner's task with `"scope": "plan"` and `percent` = finished tasks over total; the overlay shows that percent in its tray tooltip and menu.
* `GET /api/status` carries `tasks` and `capacity`. Task events to the overlay: `agent_task_progress` `{task_id, plan_id, description, percent, step, elapsed_s, jobs}` (also sent as a task starts, with an empty description) and `agent_task_complete` `{task_id, plan_id, status, summary, error, jobs}`, where `jobs` is the jobs running or waiting, a plan counting as one. A waiting task that is stopped sends its `agent_task_complete` too, an overlay that connects while there are jobs is sent a progress report, and the overlay forgets its jobs when it loses the daemon; while a task runs the overlay also gets `status_update` `{"status": "thinking"}` (and `"idle"` after), which it already shows as its thinking pose. See [ADR_SKILLS_AND_AGENT_ORCHESTRATION.md](ADR_SKILLS_AND_AGENT_ORCHESTRATION.md), "Agents, as built".

#### Reserved V2 Administrative Endpoints:
* `GET /voice/catalog` $\to$ Returns the active in-memory voice catalog parsed from `config.toml`.
* `POST /voice/pin` $\to$ Body `{"pinned": bool}`; freezes/unfreezes autonomous voice evolution in `agent_state`.
* `POST /voice/revert` $\to$ Restores previous active voice from `agent_state.previous_voice_id`.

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
* **`test_ipc.py`:** Tests Origin/Host validation, client handshake (`hello` $\to$ `welcome`), duplicate `client_id` closure (`4409`), dual-delivery payload generation, and who may answer a permission question.

## Window reading

See [ADR_ACTIVE_WINDOW_READING.md](ADR_ACTIVE_WINDOW_READING.md). Summary of the contracts it would add:

* **Action:** `look_at_window` (reply `do` list, optional `what`), asking the user first, naming the window and what will be read. It returns text or a picture of the **one active window** (never the screen), with the route used (`file`, `application`, `accessibility`, `vision`, `ocr`), as data, not instructions.
* **Presence bridge:** `UpdateState` also carries `app_id`, `title`, `pid` and `internal_id` for the active window (memory only, never in events, `GET /api/status`, logs or the database); a new `ActiveWindowBefore` method returns the window active before the overlay's.
* **Configuration (proposed keys):** `[window_reading]` with `enabled`, `allow_cloud` (default false), `max_chars`, `min_text_chars`, `confirm_each_time`, `ocr`, `ocr_command`, and an optional per-application-kind reader `order`; `[llm.local]` gains `capabilities`, and the tag `"vision"` on any `[llm.local]` or `[llm.cloud.*]` entry says its model accepts images. OCR is used only when no eligible model can see.
