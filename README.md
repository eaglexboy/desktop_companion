# Deskmate

Deskmate is an interactive, on-screen desktop companion agent. It lives on screen, avoids obstructing your active windows, routes conversation between local and cloud language models, speaks with real-time lip-synced speech through a procedurally generated 3D avatar, and evolves a persistent personality over time.

The system is designed to be reusable, modular, and **OS/desktop-environment agnostic**: the core daemon talks to the outside world only through open contracts (a local WebSocket protocol for presentation clients, an abstracted telemetry bridge for desktop sensing), so any platform capable of implementing those contracts can host the companion. Every machine-specific path, credential, and setting is abstracted into a user-editable configuration file rather than hard-coded. Concrete platform implementations — which operating systems, window managers, and rendering engines are actually wired up — ship incrementally; see [Versions](#versions) below for what's targeted where.

## Table of Contents

* [What it does](#what-it-does)
* [Architecture](#architecture)
* [Requirements](#requirements)
* [Installing dependencies](#installing-dependencies)
* [Repository layout (target)](#repository-layout-target)
* [First start](#first-start)
* [Resource sidecars](#resource-sidecars)
* [Documentation](#documentation)
* [License](#license)
* [Versions](#versions)
  * [V1](#v1)
  * [V2+](#v2)

## What it does

* **Sits on your desktop without getting in the way.** A transparent, click-through 3D overlay tracks window and monitor geometry and repositions itself — or migrates to a secondary display — to avoid obstructing whatever you're working in.
* **Talks to you.** Push-to-talk or typed input is transcribed (local or remote speech-to-text), routed to a local or cloud LLM depending on task complexity, and spoken back with synthesized speech (local or remote text-to-speech).
* **Lip-syncs and gestures in real time.** Speech audio is analyzed into a viseme timeline and played back against the local audio clock, driving facial morph targets and body gestures with no network jitter.
* **Has a procedurally generated body.** A headless Blender pipeline compiles a declarative `LookSpec` into a fully rigged, animated `.glb` 3D character — base idles, mood idles, talking gestures, and movement/thinking loops included.
* **Develops a personality.** A reflection loop maintains traits, mood, and long-term memories in local SQLite state, decaying moods and proposing small, gated changes over time.
* **Can be many characters.** Out of the box there is one personality with a default character. In the Admin app's **Personalities** page you can edit it, or make others (a French butler, a mascot), each with its own description of who it is, look, voice, memories and rules for changing its look, and switch between them. Nothing needs creating first; see [First start](#first-start).
* **Is configuration-driven.** All runtime behavior — LLM endpoints and routing, voice backends, presence margins, shortcuts, personality traits — lives in a single hot-reloaded `config.toml`.
* **Is platform-agnostic by contract.** The Brain daemon talks to presentation clients over a local WebSocket protocol and to desktop environments over an abstracted telemetry bridge. Any renderer that can consume the protocol (glTF 2.0 assets, named morph targets, audio, WebSockets) or any desktop environment that can emit window/monitor geometry can serve as a frontend or sensing backend — without changes to the core daemon.

## Architecture

| Component | Role | Path |
|---|---|---|
| **Brain Daemon** (Python) | Core orchestration: config watching, LLM routing, personality & memory, voice pipeline, Blender orchestration, presence/placement, WebSocket IPC hub. Platform-independent. | `brain/` |
| **Parametric Asset Generator** (Blender, headless) | Compiles `LookSpec` definitions into rigged, animated, viseme-capable `.glb` avatars. Platform-independent. | `blender/` |
| **Desktop Overlay** | Rendering client: avatar display, audio-driven lip-sync, text/mic input, hot-reloading assets. Swappable — any engine implementing the IPC protocol can act as the frontend. | `overlay/` |
| **Desktop Sensing Adapter** | Reports window/monitor geometry over a telemetry bridge, debounced and filtered to exclude the overlay itself. One adapter per platform, swappable per desktop environment/OS. | `adapters/` |
| **Deployment** | Service supervision and install/sync scripts. | `deploy/` |

```
┌─────────────────────────────┐        Local WebSocket IPC (JSON envelopes) ┌─────────────────────────────┐
│  overlay/                   │◄──────────────────────────────────────────► │  brain/  (Python daemon)    │
│  Frontend rendering client  │   Position cmds, speech + visemes, inputs   │  Router, personality,       │
│  (swappable per platform)   │───────────────────────────────────────────► │  voice, appearance, presence│
└─────────────▲───────────────┘                                             └─────┬───────────┬───────────┘
              │ Window geometry updates                             OpenAI-compat │           │  Cloud LLM
              │ (excluding overlay)                                  /v1 endpoint │           │  APIs
┌─────────────┴───────────────┐                                                   ▼           ▼
│ Desktop sensing adapter      │                                             Local LLM      Cloud LLM(s)
│ (swappable per platform)     │  Telemetry bridge (org.deskmate.Presence)  (Fast tier)   (Complex tier)
│ Debounced active windows,   │─────────► brain/presence/desktop_bridge.py
│ screens, and desktop state  │
└─────────────────────────────┘

blender/generator.py  ◄── Invoked headless by brain/appearance/blender_gen.py ── Consumes LookSpec
   │                      (Triggered at setup or on autonomous redesign)
   └─ Exports .glb (Mesh + Armature + Visemes + State Clips)
         │
         ▼
data/current/  ──────── Hot-reloaded by overlay via IPC notification ────────►  Runtime asset store
```

Full component specs live in [`docs/SPEC_BRAIN.md`](docs/SPEC_BRAIN.md), [`docs/SPEC_BLENDER.md`](docs/SPEC_BLENDER.md), and [`docs/SPEC_OVERLAY.md`](docs/SPEC_OVERLAY.md); the avatar redesign flow is detailed in [`docs/DESIGN_AVATAR_EVOLUTION_FLOW.md`](docs/DESIGN_AVATAR_EVOLUTION_FLOW.md).

## Requirements

The Brain daemon and asset pipeline are platform-independent; the rows marked *reference stack* apply only to the V1 Linux/KDE implementation and are swappable when another adapter or client is substituted (see [Versions](#versions)).

| Dependency | Minimum | Recommended / Target | Used for |
|---|---|---|---|
| Python | 3.11+ | — | Brain daemon runtime |
| Blender | 4.5 LTS+ | 5.0.1 | Headless parametric `.glb` avatar generation |
| Piper TTS | 1.2.0+ | — | Local offline text-to-speech |
| Rhubarb Lip Sync | 1.13.0+ | — | Audio-to-viseme phoneme analysis |
| Bubblewrap (`bwrap`) | 0.8.0+ | — | Sandboxed script/skill execution |
| slirp4netns | — | 1.3.3 (tested) | Isolated network for sandboxed skills granted network access |
| strace | — | 6.19 (tested) | Audit of the files and programs sandboxed skills use |
| Qt *(reference stack)* | 6.8+ LTS | — | Reference overlay client (`QtQuick3D`, `LayerShellQt`, C++20) |
| KDE Plasma *(reference stack)* | 6, Wayland | — | Reference desktop sensing adapter (`adapters/kwin/`) |

Local inference (e.g. an OpenAI-compatible endpoint via Ollama/vLLM/llama.cpp) and/or cloud LLM API credentials are required for conversation; the daemon supports either or both, with routing between them configured in `config.toml`.

## Installing dependencies

A new checkout needs its dependencies installed once before [First start](#first-start). Run the installer script for your platform — it's safe to re-run:

* **Linux:** `deploy/install.sh`
* **Windows:** `deploy\windows\install.ps1`

  **Installing Qt by hand instead of letting the script download it:** use the Qt Online Installer's *Custom Installation*, install to `C:\Qt`, and tick, under `Qt <version>`, the **MinGW 64-bit** kit plus the add-on modules **Qt Quick 3D, Qt Quick Timeline, Qt Shader Tools, Qt Multimedia** and **Qt WebSockets**; under `Build Tools` (or `Developer and Designer Tools`) tick **MinGW**, **Ninja** and **CMake**. A missing add-on is the usual reason the overlay fails to build. Add it later with `C:\Qt\MaintenanceTool.exe` > *Add or remove components*.

  **Note**: If you get `cannot be loaded because running scripts is disabled on this system` error then you will need to temporarily bypass the local policy `powershell.exe -ExecutionPolicy Bypass -File deploy\windows\install.ps1`

Each one checks for the binaries in the table above, seeds `config.toml` and the appearance catalogs, and installs the platform-specific pieces that start the companion — everything it registers starts **disabled**; the script prints the exact command to enable and start it. Neither script builds the Python virtual environment: that's a separate step, `deploy/sync_pip.sh` (run from Git Bash on Windows too), which installs this project and its `voice` extra (Piper) into a venv at `storage.workspace_dir/.venv`, read from the `config.toml` the installer script just seeded.

**Updating a dev checkout:** `git pull` and restarting the brain/Admin app/overlay is enough for a plain code change (`brain` is installed editable into the venv, and `status_page` is never installed at all, just imported from the checkout) — but not when the update adds a dependency, bumps a pinned binary version, or adds a new service: rerun `deploy/sync_pip.sh` and the installer script above too in that case (both are safe to re-run).

### What the scripts install, and how to do it by hand

If you'd rather not run them, here is everything they do, and the manual equivalent for each:

* **Dependency binaries** (the table above): Blender, Bubblewrap, slirp4netns and strace are regular packages (`sudo apt install blender bubblewrap slirp4netns strace` on Linux; on Windows just install [Blender](https://www.blender.org/download/) normally — `brain/appearance/blender_locate.py` finds it under Program Files automatically, and the sandboxing tools are Linux-only). Piper TTS installs into this project's own venv, not system-wide (`deploy/sync_pip.sh -e '.[dev,voice]'`). Rhubarb Lip Sync has no apt/winget/pip package: download a release from [its GitHub releases page](https://github.com/DanielSWolf/rhubarb-lip-sync/releases), extract it anywhere, and point `voice.rhubarb_bin` in `config.toml` at the extracted binary.
* **`config.toml`**: copy [`config.example.toml`](config.example.toml) to `$XDG_CONFIG_HOME/deskmate/config.toml` (typically `~/.config/deskmate/config.toml`) on Linux, or `%LOCALAPPDATA%\deskmate\config.toml` on Windows — then edit it. At minimum, replace `storage.workspace_dir` and `storage.deploy_dir`'s own placeholder paths with real ones: the daemon refuses to start against the unedited placeholders.
* **Appearance catalogs**: copy `brain/appearance/catalogs_seed/templates_catalog.json` and `wardrobe_catalog.json` into `<deploy_dir>/assets/catalogs/` (the `deploy_dir` you just set above).
* **KWin presence adapter** (Linux/KDE only): `kpackagetool6 --type KWin/Script --install adapters/kwin/`, then enable it with `kwriteconfig6 --file kwinrc --group Plugins --key deskmate-presenceEnabled true` and `busctl --user call org.kde.KWin /KWin org.kde.KWin reconfigure`.
* **Service supervision**:
  * **Linux (systemd user units):** copy each `deploy/systemd/deskmate-*.service`/`.timer` file into `~/.config/systemd/user/`, replacing its `@REPO_ROOT@` and `@VENV_PYTHON@` placeholders with real paths; then `systemctl --user daemon-reload` and `systemctl --user enable --now deskmate-brain.service deskmate-status.service deskmate-backup.timer` (add `deskmate-overlay.service` once `overlay/build/deskmate_overlay` is built, and `deskmate-resources-agent.service` once you've written `resources-agent.toml`, see [`docs/SPEC_RESOURCE_SIDECAR.md`](docs/SPEC_RESOURCE_SIDECAR.md)).
  * **Windows (Scheduled Tasks, logon trigger):** [`docs/ADR_WINDOWS_PORT.md` §2.8](docs/ADR_WINDOWS_PORT.md#28-admin-app-start-up-and-logs) covers why Task Scheduler rather than a Windows service (the overlay and the presence source both need the user's own desktop session); `deploy\windows\install.ps1` itself is the authoritative reference for the exact tasks it registers, one per service (`deskmate-brain`, `-status`, `-overlay`, `-resources-agent`, `-backup`), each left disabled until you enable it.
* **WirePlumber overlay-volume rule** (Linux only): copy `deploy/wireplumber/50-deskmate-overlay.conf` into `~/.config/wireplumber/wireplumber.conf.d/`, then `systemctl --user restart wireplumber`. Without it the overlay shares a saved volume with every other app Qt tags `media.role = "music"` (Spotify included); the file's own comments explain why.

## Repository layout (target)

```
deskmate/
├── brain/          # Python core daemon (routing, personality, voice, appearance, presence, IPC)
├── blender/        # Headless parametric 3D asset generator
├── overlay/        # Rendering client (reference frontend implementation)
├── adapters/       # Desktop sensing adapters, one per platform
│   └── kwin/       # V1 reference adapter (KDE Plasma 6 / KWin)
├── deploy/         # Service supervision and install/sync scripts
├── docs/           # Architecture specs and decision records
├── examples/       # Reference LookSpec and other sample definitions
├── config.example.toml
└── pyproject.toml
```

See [`docs/SPEC_OVERVIEW.md`](docs/SPEC_OVERVIEW.md) for the [full target layout](docs/SPEC_OVERVIEW.md#target-repository-layout), [dependency manifest](docs/SPEC_OVERVIEW.md#dependency-manifest--packaging-pyprojecttoml), [configuration schema](docs/SPEC_OVERVIEW.md#configuration-architecture-configtoml), and [system verification strategy](docs/SPEC_OVERVIEW.md#system-integration--verification-strategy).

## First start

Once dependencies are installed (see [Installing dependencies](#installing-dependencies) above) and `config.toml` is seeded, a new instance needs nothing further before the companion works:

* **A default personality is created for you.** The first time the brain starts with no personalities saved, it makes one, named after `[personality] identity_name` ("Deskmate"), with the built-in character text, "a desktop companion that lives on the user's screen", and the voice sample configured in `config.toml` at that moment. It is active.
* **Make it yours.** Open the Admin app's **Personalities** page to set its temperament, description, voice, memory mode and look rules, or **add** another. Renaming one also renames its folder under `<deploy_dir>/personalities/`. See [`docs/ADR_PERSONALITY_PROFILES.md`](docs/ADR_PERSONALITY_PROFILES.md).
* **Things to know early.** Notes you want kept always can be pinned (say "always remember ..." to the companion, or `python -m brain.personality.pins list|pin`); the pinned ones most relevant to a message go into each reply. A personality with a voice sample speaks with it; without one it uses the speech engine's own voice and never falls back to the configured clip. Speech engines can be put in an order of preference per personality.

## Resource sidecars

The Admin app's Overview and Resources pages chart memory, CPU, GPU and thread use over time for every machine in your instance — the one running the Admin app included. The Admin app measures nothing itself: each machine runs a small **resource sidecar**, an HTTP server that answers `GET /samples` with what its own followed processes (and GPU) are using right now. The Admin app pulls from each configured sidecar every 30 seconds and stores the history. Full contract, GPU backends, per-client tokens and troubleshooting: [`docs/SPEC_RESOURCE_SIDECAR.md`](docs/SPEC_RESOURCE_SIDECAR.md).

**1. Create one.** The reference sidecar is `status_page/resources_agent.py` plus `resources_collect.py` (standard library only, plus `psutil` on Windows/macOS) — copying those two files, `status_page/__init__.py`, `brain/__init__.py` and `brain/constants.py` is enough to run it on a machine with nothing else from this repository installed. Copy [`resources-agent.example.toml`](resources-agent.example.toml) to a config of your own and add one `[process.*]` table per thing to follow (`unit`, `port`, `match` or `container`), then run it:

```
python -m status_page.resources_agent --config path/to/resources-agent.toml
```

**2. Configure it.** Its `resources-agent.toml` sets the `host`/`port` to listen on, which GPU backend to read (`nvidia` / `xpu-smi` / `none` / `auto`), and a `[client.<name>]` table per Admin app allowed to ask it — each holding only a token's hash, never the token itself:

```
python -m status_page.resources_agent --new-token my-status-page
```

paste the `[client.my-status-page]` table it prints into the sidecar's config, give the token itself to the Admin app, and keep it running with the machine's own service manager (`deploy/systemd/deskmate-resources-agent.service` on Linux, a Task Scheduler "At startup" task on Windows — see the spec for the exact setup on each OS).

**3. Add it to the Admin app**, any one of:

* **The Admin app's own page** — open the **Resources** tab; its "Sidecars" panel lists what is configured. Fill in a name, the sidecar's url and (if it has clients) the token just made for it, click **Test connection**, then **Add sidecar**. This is the only place that adds or removes a whole source; once one exists, the **Settings** page already edits its url, token or timeout.
* **The CLI**, for a machine with no browser or during scripted setup:
  ```
  python -m status_page.resources_setup_cli test --url http://10.0.0.5:8781 --token TOKEN
  python -m status_page.resources_setup_cli save --config path/to/config.toml --name llm-box --url http://10.0.0.5:8781 --token TOKEN
  python -m status_page.resources_setup_cli remove --config path/to/config.toml --name llm-box
  ```
  Each command tests or writes exactly what the Admin app's own page would, and prints one line of JSON.
* **`config.toml` directly** — a `[status.resources.sources.<name>]` table with `url` and `token` (an `env:NAME` reference, like every secret in this file, kept in the environment rather than the file):
  ```toml
  [status.resources.sources.llm-box]
  url = "http://10.0.0.5:8781"
  token = "env:LLM_BOX_RESOURCES_TOKEN"
  ```

A source is read once, at startup, so restart the Admin app after adding one however you added it. A sidecar that does not answer shows "sidecar unreachable" on the Overview, with a gap in its history, rather than vanishing silently.

## Documentation

* [`docs/user-guide/`](docs/user-guide/README.md) — **start here if you use Deskmate**: talking to the companion, what it can do, and a screenshot tour of every Admin app page.
* [`docs/SPEC_OVERVIEW.md`](docs/SPEC_OVERVIEW.md) — project summary, architecture, [repository layout](docs/SPEC_OVERVIEW.md#target-repository-layout), [dependencies](docs/SPEC_OVERVIEW.md#dependency-manifest--packaging-pyprojecttoml), and [verification strategy](docs/SPEC_OVERVIEW.md#system-integration--verification-strategy).
* [`docs/SPEC_BRAIN.md`](docs/SPEC_BRAIN.md) — Brain daemon: [routing](docs/SPEC_BRAIN.md#llm-pool--capability-routing-brainllm_poolpy-brainrouterpy), [personality](docs/SPEC_BRAIN.md#personality--agent-state-engine-brainpersonality), [voice](docs/SPEC_BRAIN.md#voice--speech-pipeline-brainvoice), [presence](docs/SPEC_BRAIN.md#presence--window-placement-brainpresence), [IPC](docs/SPEC_BRAIN.md#ipc-server--security-brainipcserverpy).
* [`docs/SPEC_BLENDER.md`](docs/SPEC_BLENDER.md) — parametric asset generator: [template resolution](docs/SPEC_BLENDER.md#3-tier-template-resolution-hierarchy), [wardrobe](docs/SPEC_BLENDER.md#build-time-proportions--hybrid-wardrobe-architecture), [animation](docs/SPEC_BLENDER.md#animation-system--capability-matrix), [budgets](docs/SPEC_BLENDER.md#gltf-20-export-specification--budget-enforcement).
* [`docs/SPEC_OVERLAY.md`](docs/SPEC_OVERLAY.md) — [overlay client](docs/SPEC_OVERLAY.md#1-v1-desktop-overlay-architecture-overlay--qt-68-lts--c20) and [desktop sensing adapter](docs/SPEC_OVERLAY.md#2-v1-desktop-integration-script-adapterskwin--kde-plasma-6).
* [`docs/DESIGN_AVATAR_EVOLUTION_FLOW.md`](docs/DESIGN_AVATAR_EVOLUTION_FLOW.md) — how and when the avatar's appearance changes.
* [`docs/ADR_NETWORK_AND_MOBILE_STRATEGY.md`](docs/ADR_NETWORK_AND_MOBILE_STRATEGY.md) — multi-client network and mobile roadmap.
* [`docs/ADR_AUTONOMOUS_VOICE_SELECTION.md`](docs/ADR_AUTONOMOUS_VOICE_SELECTION.md) — autonomous voice evolution and cloning roadmap.
* [`docs/ADR_SKILLS_AND_AGENT_ORCHESTRATION.md`](docs/ADR_SKILLS_AND_AGENT_ORCHESTRATION.md) — [skills](docs/ADR_SKILLS_AND_AGENT_ORCHESTRATION.md#4-skill-architecture--extensibility-standard) and [sub-agent orchestration](docs/ADR_SKILLS_AND_AGENT_ORCHESTRATION.md#5-sub-agent-lifecycle--hierarchical-orchestration) (adopts the [open Agent Skills standard](docs/ADR_SKILLS_AND_AGENT_ORCHESTRATION.md#9-amendment-2026-10-26-open-standard--prior-art)).
* [`docs/ADR_IDLE_ACTIVITY.md`](docs/ADR_IDLE_ACTIVITY.md) — what the companion may do by itself while you are away: skills it may use, a wish list of access for you to approve, token budgets.
* [`docs/ADR_ACTIVE_WINDOW_READING.md`](docs/ADR_ACTIVE_WINDOW_READING.md) — the companion reading the window the user is working in ([file, accessibility, then a picture read by a vision model, OCR last](docs/ADR_ACTIVE_WINDOW_READING.md#4-reading-it-the-ladder)), [on every platform through small adapters](docs/ADR_ACTIVE_WINDOW_READING.md#32-platforms-in-order) (proposed, not built).
* [`docs/ADR_MCP_INTEGRATION.md`](docs/ADR_MCP_INTEGRATION.md) — Model Context Protocol client, deferred to V2+.
* [`docs/ADR_GENERATED_BODIES.md`](docs/ADR_GENERATED_BODIES.md) — model-written Blender body scripts (sandboxed), deferred to V2+.
* [`docs/ADR_PERSONALITY_PROFILES.md`](docs/ADR_PERSONALITY_PROFILES.md) — saved characters: [description](docs/ADR_PERSONALITY_PROFILES.md#persona-who-it-is-and-how-it-talks), [look and look lock](docs/ADR_PERSONALITY_PROFILES.md#look-policy-look_lock), [voice and speech-engine order](docs/ADR_PERSONALITY_PROFILES.md#26-per-personality-voice-without-touching-config), [memory](docs/ADR_PERSONALITY_PROFILES.md#22-memory-two-tiers-and-a-mode), and [the Admin app's Personalities page](docs/ADR_PERSONALITY_PROFILES.md#27-interface).
* [`docs/ADR_IMPORTED_LOOK_LOCK.md`](docs/ADR_IMPORTED_LOOK_LOCK.md) — the companion keeps an imported model until the user frees it.
* [`docs/ADR_LOOK_HISTORY.md`](docs/ADR_LOOK_HISTORY.md) — per-version look thumbnails, the status page Looks tab, and rollback by version number.
* [`docs/ADR_BUILD_YOUR_LOOK.md`](docs/ADR_BUILD_YOUR_LOOK.md) — the Admin app's Build page: choose a body, clothes, colours and accessories, see the body move in a live 3D viewer, preview and apply a look.
* [`docs/ADR_MODEL_IMPORT_PAGE.md`](docs/ADR_MODEL_IMPORT_PAGE.md) — importing bodies, outfits, accessories, animation libraries and bundles from the Admin app (proposed, not built).
* [`docs/ADR_ADMIN_UI_ARCHITECTURE.md`](docs/ADR_ADMIN_UI_ARCHITECTURE.md) — how the Admin app's interface is built: [measured boilerplate](docs/ADR_ADMIN_UI_ARCHITECTURE.md#11-what-the-code-looks-like-now-measured-2026-11-11), [a Preact + htm proof of concept](docs/ADR_ADMIN_UI_ARCHITECTURE.md#2-what-was-tried), and [the decision to split modules and add small shared helpers](docs/ADR_ADMIN_UI_ARCHITECTURE.md#4-decision) before the next pages (proposed).
* [`docs/ADR_MODEL_SETTINGS_PAGE.md`](docs/ADR_MODEL_SETTINGS_PAGE.md) — a per-model settings page: animation roles, accessory sockets and placement, pose and face, availability and credits (proposed, not built).
* [`docs/ADR_WINDOWS_PORT.md`](docs/ADR_WINDOWS_PORT.md) — the Windows 10/11 port: [scope](docs/ADR_WINDOWS_PORT.md#21-scope-of-the-first-windows-release), platform seams for the [overlay](docs/ADR_WINDOWS_PORT.md#23-overlay), [presence](docs/ADR_WINDOWS_PORT.md#24-presence) and [paths](docs/ADR_WINDOWS_PORT.md#26-paths-and-files), [the skill sandbox](docs/ADR_WINDOWS_PORT.md#25-skills-and-sub-agents-appcontainer-failing-closed), [the installer](docs/ADR_WINDOWS_PORT.md#210-installer) and [the phases](docs/ADR_WINDOWS_PORT.md#3-phases) (accepted, not built).

## License

See [`LICENSE`](LICENSE) (GPL-3.0). Third-party code and standards we build on are listed in [`NOTICE`](NOTICE).

## Releases

The version in `pyproject.toml` is set automatically when a pull request to `main` is opened (or its title, description or labels change): `.github/workflows/version-bump.yml` takes the latest `vX.Y.Z` tag and bumps it. Write the PR title as a [Conventional Commit](https://www.conventionalcommits.org): `feat: ...` is a minor bump, `fix: ...` and `perf: ...` are patch, and `feat!: ...` (or a `BREAKING CHANGE:` line in the description) is major. A title that is not one of those (`docs:`, `chore:`, or free text) falls back to a `release:major`, `release:minor` or `release:patch` label, and with neither the bump is patch. These are the default rules of python-semantic-release, so the titles keep working if the repo moves to it. When the PR merges, `.github/workflows/tag-release.yml` tags `main` with that version. `deploy/bump_version.py --title "feat: x"` shows the next version. The three labels must exist in the repository before they can be applied.

## Versions

The core daemon, IPC protocol, and asset contracts are platform-agnostic by design. Each version targets concrete reference implementations on top of that agnostic core; later versions add platforms and capabilities without breaking earlier contracts.

### V1

*Current target: Linux desktop companion.*

* **Desktop integration (reference platform):** Linux, KDE Plasma 6 on Wayland, via a KWin script adapter (`adapters/kwin/`) and session D-Bus bridge (`org.deskmate.Presence`). Contracts are engine-agnostic so other environments can be added later as sibling adapters, without changing the core daemon.
* **Presentation client (reference implementation):** C++20 / Qt 6.8+ LTS (`QtQuick3D`, `LayerShellQt`), connected over local WebSocket IPC. Any client implementing the same protocol can substitute it.
* **Brain Daemon (`brain/`):** configuration hot-reload, dual-tier local/cloud LLM routing, personality evolution & reflection, pluggable STT/TTS, Blender asset orchestration, window-presence/placement algorithms, WebSocket IPC hub.
* **Parametric Asset Generator (`blender/`):** headless procedural `LookSpec` → rigged, viseme-capable, animated `.glb` pipeline (targets Blender 5.0.1; 4.5 LTS+ compatibility floor).
* **Voice:** user-configured default voice model with per-call voice overrides supported by the daemon.
* **Networking:** binds strictly to local loopback (`127.0.0.1:8765`), secured against browser-origin hijacking, with an access token required on every request (the overlay and the Admin app read it from `~/.config/deskmate/auth_token`; each browser signs in to the Admin app once, using the token shown by `python -m brain.auth`); protocol is "network-ready" (dual local-path/HTTP URL fields) for future phases.
* **Configuration:** `$XDG_CONFIG_HOME/deskmate/config.toml` with live, zero-downtime hot reload, edited by hand or through the Admin app's Settings page (validated, comments kept, secrets never shown).
* **Deployment:** user-level systemd units and install/sync scripts.

### V2+

*Roadmap: multi-platform, multi-surface, extensible.*

* **Additional desktop environments & operating systems** — the engine-agnostic contracts extend beyond the V1 KDE/Wayland reference to other Linux desktop environments (GNOME, Hyprland) and other operating systems (macOS, Windows), each via its own sensing adapter plugged into the same telemetry bridge.
* **Alternate presentation clients** — other rendering engines (e.g. Godot, Tauri/WebGPU) can implement the same IPC protocol in place of the V1 Qt reference client.
* **Network & mobile multi-client access** ([`docs/ADR_NETWORK_AND_MOBILE_STRATEGY.md`](docs/ADR_NETWORK_AND_MOBILE_STRATEGY.md)) — [private mesh exposure (Tailscale/WireGuard) with per-device bearer tokens, then a zero-install mobile PWA client (Three.js/WebGL)](docs/ADR_NETWORK_AND_MOBILE_STRATEGY.md#2-the-3-phase-evolution-roadmap) for interacting with the same companion from other devices, with the Brain daemon remaining the single source of truth.
* **Autonomous voice selection & cloning** ([`docs/ADR_AUTONOMOUS_VOICE_SELECTION.md`](docs/ADR_AUTONOMOUS_VOICE_SELECTION.md)) — [the companion evolves its voice alongside its visual appearance during autonomous redesigns, choosing between preset voice personas or cloned voices](docs/ADR_AUTONOMOUS_VOICE_SELECTION.md#3-acoustic-trait-mapping--autonomous-selection-algorithm), subject to [user-configured safeguards](docs/ADR_AUTONOMOUS_VOICE_SELECTION.md#5-voice-cloning-policy-consent-provenance--privacy).
* **Skills & sub-agent orchestration** ([`docs/ADR_SKILLS_AND_AGENT_ORCHESTRATION.md`](docs/ADR_SKILLS_AND_AGENT_ORCHESTRATION.md)) — [a 3-track model](docs/ADR_SKILLS_AND_AGENT_ORCHESTRATION.md#2-task-complexity-spectrum--execution-tracks) for extending the companion beyond conversation: [deterministic sandboxed script pipelines](docs/ADR_SKILLS_AND_AGENT_ORCHESTRATION.md#track-1-deterministic-script-pipelines-track--script), [single-turn tool calls](docs/ADR_SKILLS_AND_AGENT_ORCHESTRATION.md#track-2-single-turn-conversational-tool-calls-track--tool), and [autonomous multi-turn sub-agents](docs/ADR_SKILLS_AND_AGENT_ORCHESTRATION.md#track-3-autonomous-multi-turn-sub-agents-track--agent) (e.g. "audit this repo and fix the tests") coordinated through an [Inference Capacity Governor](docs/ADR_SKILLS_AND_AGENT_ORCHESTRATION.md#3-the-inference-capacity-governor-icg) so background work never starves the interactive voice/chat loop.
* **Dedicated settings UI** — the Admin app's Settings page, a graphical alternative to direct `config.toml` editing. Still to come: adding or removing whole entries (a new voice engine or LLM backend) from the page.
