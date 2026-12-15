# Architecture Decision Record: Windows Port

* **Status:** Accepted. In implementation — see `docs/WINDOWS_PORT_FINDINGS.md` for progress against the phases below.
* **Date:** 2026-12-07
* **Related:** [SPEC_OVERVIEW.md](SPEC_OVERVIEW.md), [SPEC_BRAIN.md](SPEC_BRAIN.md), [SPEC_OVERLAY.md](SPEC_OVERLAY.md), [ADR_MULTI_USER.md](ADR_MULTI_USER.md) (platform table), [ADR_SKILLS_AND_AGENT_ORCHESTRATION.md](ADR_SKILLS_AND_AGENT_ORCHESTRATION.md) (sandbox requirements), [ADR_DRAG_TO_MOVE.md](ADR_DRAG_TO_MOVE.md)

Machine-specific values (addresses, paths, voices, tokens) are not in this file. They are in `docs/WINDOWS_TEST_SETUP.md`, which git ignores.

Implementation progress — spike results, bugs found and fixed, what has been verified live and how — is not in this file either. It is in `docs/WINDOWS_PORT_FINDINGS.md`, which git also ignores. This file holds only the decision: what is being built and why, not the log of building it.

---

## 1. Context

V1 runs on Linux (KDE Plasma 6, Wayland). The core was designed to be platform-neutral, but several parts are tied to Linux. As of commit `cdbe24b`:

| Part | What ties it to Linux |
| --- | --- |
| Brain start-up | `brain/skills/network.py` imports `fcntl`. `brain.main` reaches it through `agents.folders`, `skills.permissions` and `skills.runtime`, so **the brain cannot be imported on Windows**. |
| Presence | `brain/presence/desktop_bridge.py` holds both the neutral state machine and the D-Bus code. `adapters/kwin/` feeds it. |
| Overlay | `CMakeLists.txt` requires LayerShellQt and KF6GlobalAccel. `qml/Main.qml` imports `org.kde.layershell` and positions the window with layer-shell margins. |
| Overlay file URLs | `qml/Main.qml` builds URLs as `"file://" + path`, which is wrong for `C:/...`. |
| Config paths | `brain/config.py` and `brain/auth.py` use `~/.config/deskmate`. The overlay asks Qt for `GenericConfigLocation`, which on Windows is `%LOCALAPPDATA%`. **They would look for `auth_token` in different folders.** |
| Skills and sub-agents | Bubblewrap, slirp4netns, seccomp, strace and systemd limits. |
| Admin app | `systemctl` and `journalctl` for unit state, logs and restart. |
| Install | Bash scripts, systemd units, a WirePlumber rule. |

Linux baseline on that commit: `pytest` gives 1981 passed, 3 skipped.

## 2. Decision

### 2.1 Scope of the first Windows release

Target: **Windows 10 and 11 x64**, one user, one desktop session. Development is on Windows 10. Installing is also tested on a Windows 11 machine that has no access to the developer's network. Windows 10 no longer gets regular security updates from Microsoft, so nothing may depend on it alone.

In: chat, local and cloud LLM routing, personality and memory, voice in and out with lip-sync, the 3D overlay with click-through, drag, speech bubble, shortcuts and window avoidance, appearance changes with Blender, model-bundle and personality import, the Admin app, start at log-on, sandboxed skills (phase 8), Linux skills through an optional WSL2 (phase 9) and an installer anyone can use (phase 10).

Out (each needs its own decision later): auto-update, backups, ARM64, requiring WSL. An equivalent installer for Linux comes later.

### 2.2 One code base

* Same repository and `main`. No fork, no long-lived Windows branch.
* Platform code goes behind a small interface with one file per platform. Do not scatter `if sys.platform` or `#ifdef Q_OS_WIN` through neutral code.
* **Linux behaviour must not change.** Moving Linux code behind an interface is a refactor, and the Linux tests must still pass.
* No new third-party dependency where `ctypes` or the Win32 API will do.

### 2.3 Overlay

The Qt/QML client stays. A C++ `SurfaceHost` class takes over everything QML now does through `LayerShellQt.Window`: layer, position, screen, input region and keyboard focus. QML calls it with output-local coordinates, as it does today. This is needed because QML cannot import a module conditionally.

| Need | Linux (unchanged) | Windows |
| --- | --- | --- |
| Surface | layer-shell overlay layer | `FramelessWindowHint \| Tool \| WindowStaysOnTopHint`, transparent clear colour |
| Position and screen | margins and `setScreen` | `setPosition` in virtual-desktop coordinates |
| No focus stealing | keyboard interactivity none/on demand | `WindowDoesNotAcceptFocus` (or `WS_EX_NOACTIVATE`) except while the input bar is open |
| Click-through | `QWindow::setMask` | `QWindow::setMask`, same mechanism. It also clips drawing outside the mask, not just input, so the region must track every visible pixel, as the Linux side already does |
| Global shortcuts | KF6GlobalAccel | `RegisterHotKey`; for hold-to-talk, poll `GetAsyncKeyState` until release |

* No low-level keyboard hook. It sees every keystroke and tends to be flagged by security software.
* The Windows default shortcuts cannot copy Linux: `Win+Alt+D` and `Win+Alt+M` are already used by Windows and the Game Bar. Use `Ctrl+Alt+D` and `Ctrl+Alt+M`, configurable, and tell the user when registration fails.
* While another application is full screen on the companion's monitor, hide the companion. Being always on top must not cover games or video.
* CMake finds LayerShellQt and KF6 only on Linux.

### 2.4 Presence

Split `desktop_bridge.py` into the neutral part (state machine, payload types) and two sources, `linux_kde` and `windows`, that deliver the same `WindowState`, `ScreenInfo` list and presence signals. Placement logic does not change.

The Windows source runs inside the brain, on its own thread with a message loop:

| Signal | API |
| --- | --- |
| Active window and its moves | `SetWinEventHook` (foreground, location change), debounced like the KWin script |
| Window rectangle | `DwmGetWindowAttribute(DWMWA_EXTENDED_FRAME_BOUNDS)`, which excludes the invisible resize border |
| Monitors | `EnumDisplayMonitors`, `GetMonitorInfo`, `GetDpiForMonitor` |
| Idle | `GetLastInputInfo` |
| Lock and unlock | `WTSRegisterSessionNotification` |

* Ignore the overlay's own windows by process id, and also minimised, cloaked and shell windows.
* **Coordinates:** Win32 gives physical pixels; Qt positions in scaled units. The source must be per-monitor DPI aware and report in the overlay's coordinate space: `monitor_origin + (physical - monitor_origin) / scale`. Cover this with unit tests, including two monitors at different scales.
* If a signal is unavailable, report `User_Active`, as the Linux bridge does.
* Until this exists, `presence.dbus_service_name = ""` keeps the bridge off. Replace that D-Bus-named switch with a neutral one when the split is made, keeping the old key working.

### 2.5 Skills and sub-agents: AppContainer, failing closed

**Until phase 8** skills are off on Windows:

* One capability check (for example `sandbox_available()`) is false.
* Imported skills are not offered to the model, scripts and the `run` tool never execute, skill import is refused, and sub-agent delegation is unavailable.
* Built-in in-process tools (appearance, gestures and the like) keep working.
* The Admin app and the companion say plainly that skills are not available yet.
* Unix-only modules are not imported on Windows.

**Phase 8** builds the native Windows binding of the skills ADR's sandbox requirements with **AppContainer** for isolation and **Job Objects** for limits. Both are part of Windows and work without administrator rights, so users install nothing extra. The mapping below is the design, settled by spike S3 (`docs/WINDOWS_PORT_FINDINGS.md` has how).

| Requirement | Windows mechanism |
| --- | --- |
| Files | An AppContainer sees none of the user's files by default. Grant the skill package and each approved path to the run's own AppContainer SID, and remove the grants afterwards, also after a crash. Check what "all application packages" can read, and use a less-privileged AppContainer if that is too much |
| Never grantable | The profile root, `AppData`, Windows and program folders for writing, `deploy_dir`, the program's own folder, links judged by their target |
| Temporary folder | A private folder per run. There is no unprivileged size limit: watch its size and stop the run over the limit |
| Environment | An explicit, minimal environment block |
| Processes and desktop | AppContainer isolation plus the Job Object's UI restrictions (clipboard, desktop, system settings) |
| Network | No capability grant makes a bare AppContainer process able to reach the network; there is no native "approved web access" mode for one. Instead: the run gets an inherited control pipe, over which the brain opens each connection itself, applies the skills ADR's network/local-network policy, and hands the live, already-connected socket to the already-running sandboxed process (`DuplicateHandle`); the skill never calls `connect()` itself |
| Lifetime | Job Object with kill-on-close, no breakaway |
| Memory | Job notification limits, then pause by suspending the job's processes. Keep the thresholds of the skills ADR |
| CPU and processes | Below-normal priority, CPU rate control, active process limit |

* Programs a skill needs (node, uv) go through the same "may this program be shown to it" question as on Linux.
* **There is no "run unsandboxed" setting.** If a requirement cannot be met, stop and record a decision.

#### Audit on Windows

Record **everything that can be recorded without administrator rights**: what was granted, processes started with their arguments, limit events, exit, and whatever can be had about files and network without administrator rights. What needs administrator rights is **not tracked** in this release.

* The audit settings and the approval prompt say what is not recorded, so a short log is not mistaken for a quiet run.
* "A run that cannot be recorded does not start" applies to what Windows does record.
* **Network is the one exception to "less than Linux records": the brain-mediated design (the Network row above) sees every connection a run makes before it happens**, since it is the one making the real `connect()` call on the run's behalf -- host, port, protocol, and whether it was allowed, with no packet-sniffing needed. It does not see the bytes exchanged afterwards (the live socket is handed to the run directly), so it cannot report what Linux's `flow.progress`/`http.request` events do. Whether the brain's own approval of a `local`/`bundled` skill's network request (§2 "Network approval") may rely on this is unchanged from the skills ADR.
* Later, not in this port: if the user turns on detailed logging, ask for administrator access then. That changes the skills ADR's no-administrator rule and needs its own decision.

#### Skills that need Linux

Many skills assume a Unix shell and tools. Deskmate identifies them and **refuses to import them** unless WSL2 is installed, set up and allowed.

* One check, in the importer, used by the Admin app, chat and the command line alike. It runs again on update, and when an installed skill is loaded.
* Signs of needing Linux: shell scripts or `sh`/`bash` first lines; shell syntax or Unix-only commands in the instructions' command blocks; Unix paths; a declared platform. Declaring the `Bash` tool alone is not a sign, since a cross-platform command-line program does that too.
* Three results: **runs on Windows**; **needs Linux** (blocked without WSL2, with the reason and the evidence shown); **cannot tell** (import allowed, with a warning that it may not work).
* A skill already installed that needs Linux is disabled, with the reason, while WSL2 is not available.
* Tests use real examples of each result. A wrong "runs on Windows" fails safely: the run happens in AppContainer and errors.

#### WSL2 for Linux skills (optional, phase 9)

* Never required, and never used until the user allows it in the Admin app. Deskmate does not install WSL; it explains how, since that needs administrator rights and a restart.
* Linux skills run inside the user's WSL2 distribution under the **existing Linux sandbox**, so its requirements and full audit apply there. If the distribution lacks anything the sandbox needs, nothing runs and the message says what is missing.
* WSL can see Windows drives and start Windows programs. The sandbox must expose neither, and must not reach the Windows host over the network. Prove each in tests before enabling it.

### 2.6 Paths and files

* One resolver, used by brain, Admin app and sidecar. Windows: `%LOCALAPPDATA%\deskmate\` for `config.toml`, `auth_token` and `status.env`. This matches what the overlay already asks Qt for. `DESKMATE_CONFIG_FILE` and `DESKMATE_AUTH_TOKEN_FILE` still override.
* `deploy_dir` and `workspace_dir` must be on a local disk, never a network share (SQLite).
* The profile folder is already private to the user, so POSIX mode checks are skipped on Windows rather than imitated.
* QML turns paths into URLs with a proper local-file conversion on both platforms.
* Text files are read and written as UTF-8: launch with `PYTHONUTF8=1`, and pass `encoding="utf-8"` in code that is touched.
* Add `.gitattributes` so shell scripts and unit files keep LF.

### 2.7 Child processes

* `brain/process.py` (process groups, `SIGKILL`) is used only by the skills code, so it is not needed for this release. Do not port it speculatively.
* Blender, Piper and Rhubarb are started with `asyncio.create_subprocess_exec`. Check that the event loop uvicorn picks on Windows supports subprocesses, and that a timeout kills the child and its children.
* Look up executables by configured path; do not assume Unix names.

### 2.8 Admin app, start-up and logs

* A small service-control interface (is running, restart, recent log lines) with a systemd version and a Windows version.
* Windows uses **Task Scheduler tasks at log-on**, not Windows services: the overlay and the presence source need the user's desktop session.
* Each process logs to a rotating file under `%LOCALAPPDATA%\deskmate\logs\`.
* `deploy\windows\install.ps1` does what `install.sh` does: checks tools, seeds config and catalogs, registers the tasks. It is safe to run again.
* The resource sidecar already has a `psutil` backend; follow processes by port, not by unit.

### 2.9 Tests and release

* Add a GitHub Actions workflow that runs `pytest` on `ubuntu-latest` and `windows-latest` for every pull request.
* A test that needs POSIX is skipped on Windows with a stated reason. It is never deleted or weakened.
* Add the Windows overlay build and its Qt tests once phase 4 builds.
* Release as `feat:` (a minor version). Nothing breaks.

### 2.10 Installer

For people who are not developers: download, run, answer a few questions.

* One per-user installer (Inno Setup), no administrator rights.
* It carries its own Python runtime and packages, the built overlay with its Qt libraries, Rhubarb and the speech server at a fixed version. Nothing assumes git, Python or Qt on the machine.
* Speech and transcription models are downloaded on first run. The default is the Pocket model with preset voices, which needs no account. Voice cloning is an optional step with the user's own Hugging Face account.
* Blender is not bundled. It is detected, and offered as a download when the user wants new looks.
* A first-run page in the Admin app sets up the language model (a local server address, with an optional key, or a cloud key) and tests it. The optional key for a local server does not exist yet: add it to `llm.local` and the classifier. The installer carries no one's addresses, keys, voices or personal models; only content whose licence allows redistribution.
* Check the licence of everything shipped before the first release.
* Upgrading keeps the user's data. Uninstalling asks before deleting it.

## 3. Phases

Work in order. Each phase ends with its check passing, then stops for review.

| # | Work | Done when |
| --- | --- | --- |
| 0 | Tools installed, repository cloned to a local disk, test CI added | Linux CI is green; the Windows failures are listed |
| 1 | **Overlay spikes** (throwaway code, outside the repository) | S1 and S2 below are answered and written into `docs/WINDOWS_PORT_FINDINGS.md` |
| 2 | Brain starts: guard Unix imports, skills capability off, path resolver | `brain.main` runs; `/chat` answers from the local model; tests pass on both platforms |
| 3 | Voice: Pocket TTS, Piper, faster-whisper, Rhubarb | A spoken reply in English and in Spanish with lip-sync data; a spoken question is transcribed |
| 4 | Overlay on Windows | The avatar renders transparently, passes clicks around it, speaks, drags, and answers both shortcuts; Linux overlay unchanged |
| 5 | Presence source | It avoids the active window, moves between monitors, and reacts to idle and lock |
| 6 | Blender builds, model-bundle import, personality import | The imports succeed on a clean install and a new look builds |
| 7 | Admin app, install script, start at log-on | After a reboot the companion starts by itself and the Admin app shows its state and logs |
| 8 | Native skill sandbox (spike S3 first) and the needs-Linux check | Every requirement in the skills ADR is met or has a recorded decision; escape attempts fail in tests; a Linux skill is refused with its reason |
| 9 | Optional WSL2 execution for Linux skills | With WSL2 allowed, a Linux skill imports and runs in the Linux sandbox; it cannot see Windows files, programs or the host; without WSL2 it stays blocked |
| 10 | Installer and first-run setup | On the Windows 11 test machine, a clean install reaches a talking companion with no developer tools |

**S1, click-through.** A transparent, always-on-top Qt Quick 3D window with a moving model. Try `QWindow::setMask` first (on Windows it also clips what is drawn, so the region must cover every visible pixel, including the bubble and sound waves). If clipping or cost is a problem, toggle `WS_EX_TRANSPARENT` from a cursor hit test.

**S2, transparency and cost.** Which Qt render backend (D3D11, D3D12, Vulkan) gives correct per-pixel alpha on the test GPU, and what idle CPU, GPU and memory cost. Watch memory over at least an hour.

**S3, sandbox.** At the start of phase 8: run a script in an AppContainer and try to read the profile, reach `localhost` and the local network, and outlive the job. List what can be audited without administrator rights.

If S1 or S2 cannot be made to work with Qt, stop and revisit the presentation client before doing phases 2 onwards.

## 4. Alternatives rejected

* **A new native Windows client** (WinUI, Godot, Tauri). A second renderer to keep in step with every overlay feature. Reconsider only if S1 or S2 fails.
* **Brain in WSL2, overlay on Windows.** Reuses the sandbox, but window sensing, audio and install would cross the boundary, and the user would have to run WSL.
* **Running skills unsandboxed on Windows.** Imported skills are third-party code.
* **WSL2 as the only skill sandbox.** It would reuse the Linux sandbox, but every user would have to install WSL, which needs administrator rights and a restart. It is optional instead (2.5).
* **Windows Sandbox.** Not available on Home editions.

## 5. Open questions

1. **Code signing.** An unsigned installer makes Windows warn the user. A certificate costs money.
