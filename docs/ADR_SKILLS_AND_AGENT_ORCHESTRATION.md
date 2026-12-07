# Architecture Decision Record: Extensible Skills & Sub-Agent Orchestration Framework

* **Status:** Accepted. Phases 1 to 3 are built (2026-12-02); the abilities of §5 are proposed, not built.
* **Date:** 2026-09-30 (amended 2026-10-26: adopt the open Agent Skills standard, §4 and §9; skill activation and context budget, §4 "Skill Activation & Context Budget"; amended 2026-11-30: network approval and resource limits, and sandbox requirements stated apart from their platform bindings, §4.2; one phase numbering, §4.7 and §8)
* **Deciders:** Architecture & Core Engineering Team
* **Supersedes:** None
* **Related:** [ADR_MCP_INTEGRATION.md](ADR_MCP_INTEGRATION.md)

---

## 1. Context & Executive Recommendation

As a desktop companion, Deskmate requires capabilities beyond conversational dialogue. Users expect the companion to:

1. **Execute Skills:** Perform specialized actions on the local desktop (e.g., window control, media control, file operations, web research, script automation).
2. **Spawn Autonomous Sub-Agents:** Delegate long-running or multi-step goals (e.g., *"Research this topic and summarize it,"* *"Watch this build and notify me when it fails,"* *"Audit this repository, fix formatting, and run the test suite"*) to focused worker agents while the main companion remains responsive to user interaction.

### The Core Architectural Dilemma: Heterogeneous Compute & Starvation Risk

* **Compute Heterogeneity:** Users run Deskmate across vastly different hardware—from laptops running a single quantized 7B model locally on Ollama or vLLM, to multi-GPU workstations with concurrent inference slots (e.g., vLLM with continuous batching on a dedicated AI rig), to cloud-only setups using commercial APIs (Claude, OpenAI) governed by strict Requests-Per-Minute (RPM) and Tokens-Per-Minute (TPM) rate limits.
* **The Starvation Invariant:** The companion's primary interactive loop (voice STT/TTS and real-time dialogue) must **never freeze, lag, or become unresponsive** because a background sub-agent is saturating local VRAM or exhausting cloud API quotas.
* **Task Complexity Spectrum:** Tasks range from **zero-LLM deterministic pipelines** (e.g., *"Run script A, then script B, then parse stdout"*) to **heavy multi-turn cognitive loops** requiring planning, reflection, and tool execution.

### The Decision:

1. **Defer Full Agent/Skill Execution to V2+:** V1 remains dedicated to the core on-screen companion experience, presence evasion, and low-latency voice dialogue.
2. **Adopt the 3-Track Skill Model:** Partition abilities into **Deterministic Script Pipelines** (Track 1: `"script"`), **Single-Turn Tool Augmentations** (Track 2: `"tool"`), and **Autonomous Cognitive Sub-Agents** (Track 3: `"agent"`).
3. **Implement the Inference Capacity Governor (ICG):** A dynamic scheduler that manages LLM concurrency slots, reserves VIP Priority 0 for the interactive companion, and automatically throttles or queues background sub-agents based on runtime backend capabilities.
4. **Hierarchical Work Plan (DAG) Orchestration:** Sub-agents cannot recursively spawn further agents directly. If a complex task requires multiple workers, the agent proposes a structured **Work Plan (Task DAG)** back to the Companion Supervisor. The Companion coordinates, resolves dependencies, and schedules worker agents according to ICG capacity.
5. **Dedicated Task Fallback for Single-Slot Setups:** When only a single local inference slot exists with no cloud fallback, the companion offers conversational delegation into a focused, non-concurrent mode rather than silently failing.
6. **Sandboxing & Permission Pre-Approval:** Run terminal and disk scripts in an unprivileged sandbox enforced by the operating system (on Linux, Bubblewrap) with persistent user pre-approval policies (`"allow_once"`, `"always_allow"`, `"deny"`). Fail fast if the sandbox is unavailable; fallbacks needing containers or administrator rights are rejected as anti-patterns for an unprivileged desktop daemon (§4, platform bindings).
7. **Adopt the Agent Skills open standard (`SKILL.md`) for third-party skills** ([agentskills.io](https://agentskills.io/specification)) instead of a bespoke manifest, so the companion can use skills written by others. Our own settings ride in the spec's `metadata` map under `deskmate.*` keys. Imported skills are untrusted, vetted on import, and **inert until the Track 3 runtime and sandbox exist** (§4, §9).
8. **Budget the context skills consume.** Skills are enabled and pinned explicitly (imports start disabled), only a bounded set of one-line stubs ever enters the companion's prompt, selection escalates from local keyword search to the routing model only when several candidates remain, and a skill's full instructions load into the agent that runs it, never the companion, which supervises by clearing plans and checking at checkpoints (§4, "Skill Activation & Context Budget"). The model can never enable a skill.
9. **Define V1 Non-Breaking Accommodations:** Reserve tool routing interfaces, concurrency configuration keys (`max_parallel_slots`, `max_concurrency`, `max_script_workers`), and task state event schemas in V1 to ensure V2 introduces zero breaking changes.

---

## 2. Task Complexity Spectrum & Execution Tracks

Skills and delegated goals are categorized into three distinct execution tracks based on their compute and concurrency demands:

```
┌─────────────────────────────────────────────────────────────────────────────────┐
│                           Task Complexity Spectrum                              │
├───────────────────────┬─────────────────────────┬───────────────────────────────┤
│ Track 1: Script       │ Track 2: Tool           │ Track 3: Agent                │
│ (track = "script")    │ (track = "tool")        │ (track = "agent")             │
├───────────────────────┼─────────────────────────┼───────────────────────────────┤
│ • Zero LLM inference  │ • 1 LLM turn (Tool Call)│ • Multi-turn reasoning loops  │
│ • Pure Python / Bash  │ • Synchronous execution │ • Independent goal reflection │
│ • Local CPU process   │ • Injected into dialogue│ • Background worker task      │
│ • Bounded process pool│ • VIP Companion turn    │ • Governed by ICG slots       │
│ • E.g.: "Mute audio", │ • E.g.: "What's the     │ • E.g.: "Audit repo, fix bugs,│
│   "Run git pull &&    |  weather in Tokyo?",    |   write tests, report back"   │
│    make build"        |  "Search docs for X"    │                               │
└───────────────────────┴─────────────────────────┴───────────────────────────────┘
```

### Track 1: Deterministic Script Pipelines (`track = "script"`)

* **Mechanics:** Executed via an asynchronous OS subprocess worker pool (`asyncio.create_subprocess_exec`) sandboxed by the operating system (§4, "Sandboxing").
* **Resource Profile:** Consumes negligible CPU/RAM; consumes **zero LLM inference slots**.
* **Scheduling:** Bounded by a standard process pool concurrency limit configured via `[skills] max_script_workers = 4`. Does not interact with or block LLM rate limiters.

### Track 2: Single-Turn Conversational Tool Calls (`track = "tool"`)

* **Mechanics:** Standard Function Calling / Tool Calling exposed directly to `router.py`.
* **Resource Profile:** Executes synchronously within the user's ongoing conversation turn.
* **Scheduling:** Handled directly within the primary companion's VIP inference turn (Priority 0). Does not interact with ICG slot allocation.

### Track 3: Autonomous Multi-Turn Sub-Agents (`track = "agent"`)

* **Mechanics:** An isolated worker context spawned with a specific goal prompt, a scoped set of allowed tools, a step budget, and a token budget.
* **Resource Profile:** Makes repetitive, asynchronous calls to the LLM pool over minutes or hours.
* **Scheduling:** Must be strictly scheduled, throttled, or paused by the **Inference Capacity Governor (ICG)**.

---

## 3. The Inference Capacity Governor (ICG)

The Inference Capacity Governor manages inference concurrency, guaranteeing that background tasks never degrade foreground conversational latency.

```
                                  ┌────────────────────────┐
                                  │   Inference Capacity   │
                                  │     Governor (ICG)     │
                                  └───────────┬────────────┘
                                              │
                      ┌───────────────────────┴───────────────────────┐
                      ▼                                               ▼
      ┌───────────────────────────────┐               ┌───────────────────────────────┐
      │   Local Inference Tier        │               │   Cloud Provider Tier         │
      │   (vLLM / Ollama / llama.cpp) │               │   (Anthropic / OpenAI / etc.) │
      └───────────────┬───────────────┘               └───────────────┬───────────────┘
                      │                                               │
             Configured Slot Pool                           Rate Limit Semaphores
             • Capacity: N slots                            • Token Bucket (TPM / RPM)
             • Slot 0: COMPANION VIP                        • Provider Priority Queue
             • Slots 1..N-1: Sub-Agents                     • Concurrency Cap per Provider
                      │                                               │
                      └───────────────────────┬───────────────────────┘
                                              │
                                              ▼
                              ┌────────────────────────────────┐
                              │ Priority Request Dispatcher    │
                              ├────────────────────────────────┤
                              │ Priority 0: Companion VIP      │ (Preempts immediately*)
                              │ Priority 1: User-Requested Task│ (Next available worker slot)
                              │ Priority 2: Background Agent   │ (Throttled during dialogue)
                              └────────────────────────────────┘
```

*\*Note: Priority 0 preempts immediately under all standard operating conditions. The sole, user-consented carve-out is Dedicated Task Mode (§3.3), where the user explicitly agrees to reassign Slot 0 temporarily to a background task.*

### 1. Determining Concurrency Limits & Scheduling Pseudocode

The daemon configures available inference concurrency slots authoritatively via configuration, avoiding runtime load-probing that could transiently starve the model:

#### A. Local Backend Architecture (`[llm.local]`)

Local inference engines have fixed hardware limits (GPU VRAM, compute cores, KV-cache allocations):

* **Configuration Key:** The setting `[llm.local] max_parallel_slots = N` (default `1`) is **authoritative and required**.
  * On single-stream backends (e.g. lightweight desktop Ollama or llama-server), `max_parallel_slots = 1`.
  * On continuous-batching servers (e.g., `vLLM` running on multi-GPU setups such as a dedicated AI server), `max_parallel_slots` is configured to match the server's sustained parallel sequence capacity (e.g. `4` or `8`).
* **The "Zero-Starvation" Invariant (VIP Reservation):**
  $$\text{SubAgentSlots}_{\text{local}} = \max\left(0, \text{MaxParallelSlots}_{\text{local}} - 1\right)$$
  * **Slot 0 is permanently reserved for the Companion.**
  * If $\text{MaxParallelSlots}_{\text{local}} = 1$, **no sub-agent is permitted to run in parallel in the background on the local LLM.**

#### B. Cloud Backend Discovery & Rate Limiting (`[llm.cloud.<provider>]`)

* Configured via `[llm.cloud.<provider>] max_concurrency` (default `4`).
* The ICG maintains an asynchronous token-bucket rate limiter tracking estimated tokens per minute (TPM) and requests per minute (RPM).
* If a provider returns HTTP 429 (Rate Limit), the ICG immediately backs off and pauses sub-agent execution while allowing high-priority companion turns to failover to secondary providers.

#### C. Concrete Scheduler Loop Pseudocode

```python
import asyncio
from typing import Optional

class InferenceCapacityGovernor:
    def __init__(self, max_parallel_slots: int):
        self.max_slots = max_parallel_slots
        # task_id -> slot_index (0: Companion VIP, 1..N-1: Sub-Agents)
        self.active_slots: dict[str, int] = {}
        self.dialogue_active: bool = False
        self._capacity_event = asyncio.Event()
        self._capacity_event.set()

    def set_dialogue_state(self, active: bool) -> None:
        """Triggered on interaction_state changes or status_update == 'speaking'."""
        self.dialogue_active = active
        if not active:
            self._capacity_event.set()

    async def acquire_slot(self, priority: int, task_id: str, timeout_s: float = 60.0) -> int:
        """
        Acquires an inference slot based on priority:
          Priority 0: Companion VIP (slot 0, non-blocking)
          Priority 1: User-Requested Worker Task (slot 1..N-1, waits for worker free)
          Priority 2: Background Sub-Agent (slot 1..N-1, waits for idle dialogue + worker free)
        """
        if priority == 0:
            # Companion VIP permanently claims Slot 0
            self.active_slots[task_id] = 0
            return 0

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s

        while True:
            # Priority 2 waits until dialogue is completely idle
            # All sub-agents require at least one worker slot (1 .. max_slots - 1) to be free
            max_worker_slots = max(0, self.max_slots - 1)
            active_worker_count = len([s for s in self.active_slots.values() if s > 0])

            throttle_condition = (priority == 2 and self.dialogue_active) or (active_worker_count >= max_worker_slots)

            if not throttle_condition:
                # Find lowest free worker slot in range [1, max_slots - 1]
                taken_slots = set(self.active_slots.values())
                for candidate in range(1, self.max_slots):
                    if candidate not in taken_slots:
                        self.active_slots[task_id] = candidate
                        # Correctly count only worker slots when clearing capacity event
                        active_workers = len([s for s in self.active_slots.values() if s > 0])
                        if active_workers >= max_worker_slots:
                            self._capacity_event.clear()
                        return candidate

            # Check timeout budget
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError(f"Task {task_id} timed out waiting for capacity slot.")

            self._capacity_event.clear()
            try:
                await asyncio.wait_for(self._capacity_event.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                raise TimeoutError(f"Task {task_id} timed out waiting for capacity slot.")

    def release_slot(self, task_id: str) -> None:
        """Frees the acquired slot and signals waiting workers."""
        if task_id in self.active_slots:
            del self.active_slots[task_id]
            self._capacity_event.set()
```

### 2. Active Dialogue Throttling

Background Priority 2 agent calls are dynamically throttled or queued when the user is actively interacting. "Active Dialogue" is explicitly tied to existing signals:

* **Active Input:** The client reports `interaction_state: "active"` (text input bar open or microphone recording).
* **Active Audio Output:** The daemon is in `status_update: "speaking"` (TTS audio is playing back).

When either condition is true, background sub-agent requests wait in the ICG queue until both return to `idle`.

### 2a. As built (2026-12-01; `brain/capacity.py`)

`InferenceCapacityGovernor` follows the design above, with these differences from the pseudocode, which is kept only as an illustration:

* **Nothing polls.** Waiters are kept in order (priority, then first come) and are woken when something they wait for changes: a slot is released, the user starts or stops typing or talking, a provider's pause ends, or the minute window moves (one timer for the next such moment).
* **Backends are named.** `acquire(priority, task_id, backend)` takes `"local"` or a cloud provider's name; each has its own slots. One slot per backend is the companion's, so a cloud provider with `max_concurrency = 1` has no room for agents either. A companion turn (priority 0) never waits and never counts against the agents.
* **Rate limits.** `rate_limited(backend, retry_after_s)` (for an HTTP 429) holds agents off that provider for that long; `[llm.cloud.<p>] requests_per_minute` and `tokens_per_minute` (0 = none) do the same by counting over the last minute. `record_tokens` adds what a finished request really used. The companion is never held back by any of these.
* **Dialogue state** comes from two signals the brain already has: the overlay's `interaction_state` (input bar open or microphone recording) and speech, which starts when the first chunk of an utterance is sent and ends on the overlay's `speech_finished`. Speech the overlay never reports finished stops counting after 120 s, so a crashed overlay cannot hold agents back for ever.
* **Dedicated Task Mode** is `enter_dedicated` / `cancel_dedicated`, allowed only where `needs_dedicated_mode()` is true (one local slot, no cloud backend). While it lasts, a companion turn raises `DedicatedModeActive`, which is where the canned gesture goes. Cancelling calls the task's own stop function and gives the slot back.
* A timeout, a cancelled wait and a failing task all leave the queue and release the slot (tests).
* The governor lives on `AppState.capacity`, is re-configured when `config.toml` is reloaded, and its state is in `GET /api/status` under `capacity`.
* **The companion's slot is lent while it is idle (2026-12-01).** With one local slot an agent would never run, even with the companion silent. A task that passes `on_preempt` to `acquire` may be given slot 0 on loan (`[llm.local] lend_companion_slot`, default true) when there is no free worker slot and the companion is neither in a turn, nor being typed or talked to, nor speaking. The loan ends the instant a companion turn asks for its slot, the input bar opens, or speech starts: the governor removes the lease and calls `on_preempt`, which cuts off the agent's request in flight; the agent asks for a slot again and repeats that one request (a cut-off request is not a turn). A stop function that raises does not hold the companion up. The user's own tasks go first, but a loan is never given during dialogue, whatever the priority. This replaces the single-slot case of Dedicated Task Mode for everyday use; Dedicated Task Mode remains for `lend_companion_slot = false`.
* **Who calls it.** A companion turn takes a priority-0 lease around its model request (`pipeline.py`); an agent takes a lease for each model request it makes (`agents/loop.py`) and holds it only while the request is in flight. The pools tell the governor about a 429 (`Retry-After`, else 30 s, at most an hour) and about the estimated tokens of each answer (`LLMPool.on_rate_limited`, `on_usage`).

### 3. The Single-Slot Fallback: "Dedicated Task Mode"

When a user requests a Track 3 agentic task on a hardware setup where `max_parallel_slots = 1` and no cloud tier is configured:

1. **Immediate Conversational Proposal (Fail-Fast with Escalation):**
   The companion does not silently hang or queue forever. It immediately informs the user:
   > *"I don't have enough spare compute to run that in the background right now without freezing our conversation. Do you want me to dedicate myself to this task, and I'll come back and let you know when it's done?"*
2. **User Acceptance & Dedicated Execution (Preemption Carve-Out):**
   If the user agrees (*"Yes, go ahead"*):
   * This represents an explicit, user-consented carve-out to the standard Priority 0 preemption rule.
   * The companion temporarily allocates **Slot 0** to the agentic task.
   * The companion transitions to **`status_update: "thinking"`** (or specialized `task_busy` animation), appearing focused on its work.
3. **Canned Ambient Guard during Dedicated Execution:**
   * If the user attempts to interact (typing or tapping the avatar) while the companion is in dedicated mode, the companion does **not** invoke LLM inference or preempt the active task.
   * The overlay plays a canned non-verbal gesture (e.g., briefly glancing up with a *"Give me just a second, still finishing this up..."* quick audio cue or speech bubble).
4. **Immediate Task Cancellation:**
   * The user can cancel the dedicated task at any time (via `Escape`, pressing a visual cancel button on the interaction bar, or pressing global shortcut `toggle_interaction`).
   * The task is immediately cancelled, any pending LLM or child processes are terminated, and Slot 0 is restored to interactive conversation.

---

## 4. Skill Architecture & Extensibility Standard

Deskmate has two kinds of skill, deliberately kept apart:

| | **Typed actions** (today) | **Agent Skills** (`SKILL.md`, this ADR) |
|---|---|---|
| Defined by | Python `Skill(...)` registered in `brain/skills/builtin.py` | A directory with a `SKILL.md`, per the open standard |
| Author | Us | Anyone (community repos, the user) |
| What it is | A validated function the reply format can call: `{"do":[{"skill":...}]}` | Markdown instructions (+ optional `scripts/`, `references/`, `assets/`) an agent follows with its tools |
| Runs in | The companion's single reply turn (Track 2-like) | A Track 3 agent loop, or Track 1 when the skill is a script pipeline |
| Status | Live | Parsed, vetted, catalogued, and run by agents once enabled |

The typed actions stay as they are. They are the companion's own body (gestures, memory, appearance) and are not worth wrapping in markdown.

### 1. Skill Format: Agent Skills (`SKILL.md`)

Skills live in `<deploy_dir>/skills/<source>/<name>/` (override with `[skills] dir`); `<source>` is where the skill came from (`local`, or a label derived from its repository). The package layout and frontmatter are exactly the standard's:

```
pdf-tools/
├── SKILL.md        # required: YAML frontmatter + markdown instructions
├── scripts/        # optional executable code (not installed by default)
├── references/     # optional docs, loaded on demand
├── assets/         # optional templates and data
├── LICENSE         # the upstream license, always preserved
└── .source         # ours: provenance written by the importer
```

```markdown
---
name: pdf-tools                      # required; 1-64 chars, a-z 0-9 and single hyphens; matches the directory
description: Extract text from PDFs. Use when the user mentions PDFs.   # required; 1-1024 chars
license: Apache-2.0                  # optional
compatibility: Requires poppler-utils    # optional, <= 500 chars
allowed-tools: Bash(pdftotext:*) Read    # optional, experimental in the spec; a request, never a grant
metadata:                            # optional free-form map; our settings live under deskmate.*
  deskmate.track: agent              # script | tool | agent   (default: agent)
  deskmate.allow_network: "false"    # string "true" only; anything else is false
---
# Steps
1. ...
```

**Progressive disclosure** (from the standard, and it matters for small local models): at startup only `name` + `description` (about 100 tokens each) enter the catalog; the body is loaded when a skill is activated; `references/` and `assets/` are read on demand. A catalog of hundreds of skills must never be pasted into the companion's prompt.

**Our extensions** are only ever read from `metadata` keys prefixed `deskmate.`, so a skill remains valid for every other implementation. Absent keys mean the most restrictive reading, which is why an unmodified community skill is always safe to *load*.

**Third-party skills will not have these keys**, and nothing adds them: the importer does not edit a skill's files. Such a skill is an `agent` skill with no standing grants; the agent follows its instructions, and whatever access it needs is approved at run time or in advance (§3). The keys are for skills written with this companion in mind:

| Key | Meaning | Default |
|---|---|---|
| `deskmate.track` | `script`, `tool` or `agent` (§2) | `agent` |
| `deskmate.requires_desktop_presence` | needs the on-screen companion | `false` |
| `deskmate.allow_network`, `allow_local_network`, `allow_terminal_exec` | sandbox grants a script skill asks for | `false` |
| `deskmate.allow_filesystem_read`, `allow_filesystem_write` | comma-separated path roots | none |

These replace the former `skill.toml` `[permissions]` table; the §2 enforcement and §3 approval flow are unchanged. A skill's own request (`allowed-tools`, `deskmate.*`) is only ever an *ask*, never a grant. Grants come from the user's pre-approval decision; the one exception is low-level network access, which the companion may approve (below).

### 1a. Import Flow, Trust Tiers & Vetting

`python -m brain.skills.importer <https-git-url | dir> [--skill NAME]` (implemented in `brain/skills/importer.py`):

1. **Fetch** shallowly over https only, with symlinks checked out as plain files, a sanitized environment and no prompts.
2. **Discover** every `SKILL.md` in the repository; **validate** each strictly against the standard. Anything invalid is reported and skipped, and one bad skill never blocks the rest. Tolerated deviations (directory name differs from `name`, `allowed-tools` written as a list) become warnings.
3. **Refuse** packages containing symlinks, larger than 20 MiB, or whose instructions match a prompt-hijack pattern (`prompt_override`, `identity_override`, `jailbreak`, `delimiter_injection`) unless the user passes `--accept-findings`.
4. **Label**, not refuse, command-shaped text (`curl ... | sh`, `POST http://`), `allowed-tools` naming `Bash`/`Write`/`Edit`, and any `scripts/` directory. Reason: measured on 231 real community skills these are ordinary in tool documentation, and a regex cannot tell documentation from an attack. They set the trust tier to `flagged` and are enforced at *run* time by the sandbox and permission flow.
5. **Install** to `<source>/<name>/` without `scripts/` unless `--with-scripts`; never overwrite without `--force`; copy the upstream `LICENSE`; write `.source` (origin, commit, license, tier, findings).

| Tier | Meaning | Run policy (Phase 2) |
|---|---|---|
| `bundled` | ships with Deskmate | normal |
| `local` | the user wrote or placed it | normal |
| `imported` | fetched from a source; scanned clean | instructions only; no scripts |
| `flagged` | imported with findings, scripts or dangerous tools | every dangerous call asks first; never `always_allow` without an explicit user act |

**Task folders (2026-12-03).** A real web page did not survive the flow: the helper saw only the ends of a command's output and each sandbox's `/tmp` vanished with it. A task now has a scratch folder its commands share and a read-only folder holding whole outputs. Decision: no permission is asked for either, since they start empty and hold only the task's own work; handing them to another task still is.

**Vetted skills and unseen files (2026-12-03).** The user can vouch for a flagged skill's files (typed name; lapses on any change) so that it can be "always allowed", which keeps the rule that nothing a skill or model does widens its own access. And a failed run says what the sandbox hid, to the helper and the user, so a missing grant is not guesswork.

**Programs the user installed for themselves (2026-12-03).** A skill's command usually names a program (`firecrawl`, `node`, `uv`) that the user installed with nvm, cargo, pipx, Homebrew or into `/opt`, none of which the sandbox shows. The daemon finds it as the user's own shell would, works out the smallest set of files it needs (its file or package or virtual environment, the interpreter on its first line, the links by which it is found), and asks the user, in words, before showing those read-only. Decisions: the model and the skill can only name a program, never choose a folder; the system's commands stay first on the sandbox's search path; keys, the deployment and the code are never shown; and an approved program that needs more than its own files fails openly instead of being given its whole install. This works for a program installed for one user or for the system, on any Linux the sandbox runs on. macOS and Windows have no Bubblewrap: a program finder is not the missing piece there, a different sandbox is, and that is not designed here.

Imported skills arrive **disabled** and are inert until the user enables them. They appear on the status page (`/api/skills` -> `installed`, `rejected`) so the user can see what is installed and why anything was refused. Skills are third-party instructions fed to a model: the sandbox in §2 and the approval flow in §3 are prerequisites for running them, not enhancements.

### 2. Sandboxing & Security Enforcement Mechanism

To prevent unconstrained or accidental destructive actions:

1. **OS-Level Isolation for Subprocess Scripts (Track 1):**
   Skills with `track = "script"` or `allow_terminal_exec = true` run inside a sandbox enforced by the operating system. These requirements hold on **every platform**; how Linux meets them, and what another platform has to provide, is in "Platform bindings" below.
   * **Unprivileged.** Deskmate runs as an ordinary user-level background service. The sandbox must never need administrator or root rights, nor access to a service that has them.
   * **Fail closed.** If the platform's sandbox is missing or cannot start, the runner raises a diagnostic error that says what to install, and nothing runs. There is no unsandboxed fallback, and the installer lists the prerequisite.
   * **Files.** The skill sees the system's programs and libraries read-only, its own package read-only, a private and size-limited temporary directory, only the minimum of device access, and the paths granted for that run (read-only unless write is granted). System settings, other users' files and the rest of the home directory are not visible. Any further exception is read-only, as narrow as the platform allows, and listed in its binding.
   * **Never grantable,** whatever is approved: system locations, anything that exposes the user's session control channels, the home directory as a whole and its hidden or application-settings content (keys, tokens, configuration), and the daemon's own protected paths (its state and code). Links are judged by where they lead.
   * **Environment and processes.** Nothing of the daemon's environment reaches the skill (it holds API keys). The skill cannot see or signal other processes, take input control of a terminal or desktop session, or create further isolation contexts to get around these limits.
   * **Network** is absent unless approved. An approved run gets a network of its own: it reaches outside hosts but never this machine (its `localhost`, its other addresses, its local control channels), and no other device on the local network unless that was asked for explicitly and approved. If this cannot be set up in full, the run does not start. Every local service Deskmate runs still requires authentication (§4, 4.2).
   * **Lifetime.** When a run ends, times out or is cancelled, every process it started ends with it, including ones that tried to detach.

   **Network approval** (decided 2026-11-30). Network access is off for every run. It is turned on only when a run really needs it *and* it is approved. The need can come from the skill (`deskmate.allow_network`, or a declared tool such as `WebFetch`), from the agent asking while it runs, or from the user's request; third-party skills carry no `deskmate.*` keys, so declaring it is never required. A skill is meant to reach what it is trying to reach and nothing else on the user's network.
   * **Not limited to particular sites:** an approved run may reach any outside host.
   * **Local network access is a separate, explicit request** (`deskmate.allow_local_network`, the agent asking, or the user naming it). It is never implied by network access, only the user can approve it, and an approval of "the web" does not include it.
   * **The companion may approve on its own** only for a `local` or `bundled` skill that asks for network access and has no filesystem grants (nothing to send out). Everything else needs the user. The rule is deterministic; no model call can widen it (§4.5).
   * **Protocols are watched, not enforced** (decided 2026-11-30). The aim is that a run approved for web requests does not also get SSH, and that each further protocol needs approval. Port rules were prototyped on Linux (`nftables` inside the run's namespace, without privileges): they hold against the skill and block other services on their usual ports, but a port is not a protocol (an SSH server listening on an approved 443 was reached). That is no guarantee, so they are **not** used: a granted network keeps the limits above, carries any protocol, and everything it does is recorded for a monitor to check. A guarantee would need something like firewall rules with traffic tagging, or a proxy as the only way out; to be revisited.
   * **Audit log** (built 2026-11-30; format in [SPEC_BRAIN.md](SPEC_BRAIN.md), "Skill audit log"). Every sandboxed run records what it was granted, what happened to it (paused, extra memory asked for, stopped, exit) and, if networked, every connection attempt including refused ones, the names looked up, the protocol first spoken on each connection with its server name, and the traffic totals. Requests on unencrypted web connections are recorded with their address, query parameters included, to show whether a skill asks for things by path or passes data in parameters; inside encrypted connections nothing is read (that would take a decrypting proxy). Changes to which skills are enabled are recorded too. A run that cannot be recorded does not start, and one that can no longer be watched or recorded is stopped. A background process is to monitor the log for anomalies (not part of this work).
   * **Files and programs** (decided and built 2026-12-01). The audit also records the files a run opens, looks at and changes (including attempts that failed), the programs it starts with their arguments, and the local sockets it uses; never file contents or environment values. The record is taken from outside the sandbox, where the skill cannot reach it, and the sandbox refuses whatever would get around it. Because it is voluminous it has levels: `full` (default), `reduced` (without routine reads of the system's own files) and `off`, set generally and per skill so that it can be lowered as a skill earns trust. Lowering it is the user's decision only, never the companion's or a skill's. Runs, grants and network records are not affected by the level. It costs about 0.1 s to start a run and slows file-heavy work.
   * Nothing is granted network access except through the approval flow (§3), which every run goes through (`runtime.py`).

   **Resource limits** (decided 2026-11-30). One set of limits covers all concurrent runs together, enforced by the operating system without privileges. If they cannot be applied, nothing runs.
   * **Memory is soft-capped** at 25% of the memory *available* when the first run starts, and fixed until none is left running. Above the cap the runs are slowed rather than killed, and must not push the desktop into swapping. Only memory the system cannot simply reclaim counts towards a decision (not file cache).
   * At 90% of the cap for 5 s: new runs wait and every run but the largest is paused. Still there 5 s later (or at once with a single run): the largest is paused too and the user is asked whether it may exceed the cap. Yes raises the cap for as long as that run lasts; no stops it. Until the user answers, however long that takes, the runs stay paused (changed 2026-12-01; the backstop below still applies). A spoken "yes" is not an answer (4.2). The overlay asks (§3); it is connected through `runtime.py`.
   * **CPU:** skills have a lower priority than everything else, so they slow down only when something else wants the processor, plus a ceiling recomputed twice a second: all cores but one in eight, less what the rest of the system is using, never under one core.
   * **Processes and threads** are limited to a quarter of what the user's session has left when the runs start, between 64 and 128 per core.
   * **Backstop:** if the system's available memory falls under 5% of the total (at least 1 GiB), the largest run is stopped, approved or not. A raise is never offered beyond that floor.
   * Time spent waiting or paused does not count against a run's time limit.
   * The thresholds above are starting values, to be tuned on real tasks. The limits cover sandboxed processes, not the model server or the brain itself (the former is §3's concern).

   **Platform bindings.** The requirements above are the decision; the mechanisms below are how a platform satisfies them. A platform supports skill execution only once it meets all of them.

   *Linux (implemented: `brain/skills/sandbox.py` and `brain/skills/limits.py` over `brain/process.py`, called through `brain/skills/runtime.py`).*

   | Requirement | Mechanism |
   |---|---|
   | Sandbox | **Bubblewrap** (`bwrap`), the standard unprivileged sandbox (the foundation of Flatpak). `deploy/install.sh` checks for the `bubblewrap` package. Missing: `RuntimeError("Bubblewrap ('bwrap') is required for sandboxed skills. Install 'bubblewrap' via your system package manager.")` |
   | Rejected alternatives | `chroot` needs root (`CAP_SYS_CHROOT`). Docker adds a heavy daemon and a root-equivalent socket. |
   | Files | Read-only binds of `/usr` and the `/bin`, `/sbin`, `/lib*` links; minimal `/dev`; private `/tmp` (256 MiB). Exceptions, all read-only: `/etc/alternatives` (symlinks many commands resolve through) and, only with network access, those listed under Network. |
   | Never grantable | System trees (`/etc`, `/boot`, `/root`, `/usr`, `/proc`, `/sys`, `/dev`, and `/run`, which holds the D-Bus sockets), the home directory and its dot-files, protected paths passed by the caller. |
   | Environment and processes | Empty environment; separate process, IPC and user namespaces; new terminal session; further user namespaces disabled. |
   | Network | Own, empty network namespace (`--unshare-all`), never shared with the host. If granted (`brain/skills/network.py`): the host's own addresses and, without local network access, private and special-purpose ranges and every network the host has a route to, are routed to a dead-end (`dummy`) interface, so traffic is dropped yet visible (a refused connection times out); a watcher (`brain/skills/netwatch.py`, a packet socket inside the namespace) starts; only then is `slirp4netns --disable-host-loopback --enable-seccomp` attached and the command released. Own `/etc/resolv.conf` and `/etc/hosts`; `/etc/nsswitch.conf` and `/etc/ssl/certs` read-only. `deploy/install.sh` checks for the `slirp4netns` package; the kernel must offer `dummy` interfaces. IPv4 only. |
   | File and program audit | `strace` outside the sandbox, around `bwrap`, writing to a pipe read by the daemon (`brain/skills/trace.py`); a seccomp filter (`brain/skills/seccomp.py`) refuses `io_uring`, seccomp listeners, untraced children and unknown processor architectures. |
   | Lifetime | Process namespace and `--die-with-parent`; the runner sends `SIGTERM`, then `SIGKILL`. |
   | Shared limits | One systemd user slice, `deskmate_skills.slice`, each run in its own scope. Needs a systemd user manager. |
   | Memory | `MemoryHigh` with `MemorySwapMax=0`; anonymous and shared memory are counted. Pause by cgroup freeze. |
   | CPU and processes | `CPUWeight=20` (default 100), `CPUQuota`, `TasksMax`. |
   | Not yet covered | System call filtering of the skill. With network access: a host address that changes during a run is not re-blocked (private ranges stay blocked without local access); a service published on the network's public address is reachable like any internet address; the network helper and watcher are outside the shared resource limits; IPv6-only destinations are unreachable, and attempts that have no route at all (IPv6) are not recorded. |

   *Windows and macOS: not designed.* Each needs its own binding before skills may run there. Starting points to evaluate, none of them verified: on Windows, AppContainer for isolation and Job Objects for limits; on macOS, the system's application sandbox, with the means of enforcing shared resource limits still to be found. Where a platform has no equivalent for a requirement (a soft memory cap, say), that is a new decision to record here, not something to drop silently.

2. **In-Process Python Tool Path Validation (Track 2/3):**
   * Python-based file utilities must validate paths against declared `allow_filesystem_read` / `allow_filesystem_write` roots:
     ```python
     resolved = Path(user_path).expanduser().resolve()
     if not any(resolved.is_relative_to(Path(root).expanduser().resolve()) for root in allowed_roots):
         raise PermissionError(f"Access to path '{resolved}' is outside allowed skill boundaries.")
     ```

### 3. Permission Pre-Approval Flow & Revocation Lifecycle

Actions involving irreversible disk modification, terminal execution, or credential access require user consent:

```
Sub-Agent                  Brain Daemon (ICG)                 Overlay Client / User
    │                              │                                     │
    │── Call dangerous tool ──────►│                                     │
    │   (e.g., git clean -fd)      │── Check permission cache ───────────│
    │                              │   [If unapproved:]                  │
    │                              │── agent_permission_request ────────►│
    │                              │   (task_id, tool, preview)          │
    │                              │                                     │
    │   [Task suspended on Event]  │                                     │ [User selects:]
    │                              │                                     │ 1. Allow Once
    │                              │                                     │ 2. Always Allow
    │                              │                                     │ 3. Deny
    │                              │◄── agent_permission_response ───────│
    │                              │                                     │
    │◄── Execute or abort ─────────│── Persist "always_allow" to DB ─────│
```

**Approval in advance** (decided 2026-11-30). The user may approve network and file access with the request itself, before the task needs it: *"Research <topic>, and if you need to search the web that's OK."* *"Find <subject> in my documents. You can read all the files in /path/to/documents."*

* Such a grant covers **that task only** and ends with it. It is not an "always allow".
* It is exactly as wide as what was said: the named folders, read-only unless the user said they may be changed; network only if the user allowed it. Anything further is asked for as usual.
* The paths that can never be granted (§2) stay refused.
* Only the user's own request can grant. Text from a skill, a file, a web page, a tool result or a model reply never does.
* **Confirmation.** The folders and permissions are read from the request by fixed rules (decided 2026-12-01, instead of by a model), which can still misread it. So the companion shows what it understood (for example *"read /path/to/documents; no web access; this task only. Allow?"*) and waits for a click or a typed answer before starting.
  * **Spoken requests are always confirmed this way.** A spoken "yes" is not accepted (§4, 4.2).
  * **Typed requests** are too, unless the user sets `[skills] typed_counts_as_approved = true` (default `false`); then the typed request is itself the approval. The daemon decides how a request arrived from the channel it came in on, never from its content. The setting is changed in `config.toml`, or later in the companion's own settings page; the Admin app only shows it. An unauthenticated program cannot pose as the user typing: the channel requires the access token.

1. **Permission Decision Options:**
   * **Allow Once:** Authorizes the single tool call currently pending.
   * **Always Allow:** Authorizes the tool call and registers the tuple `(skill_id, tool_name, target_pattern)` in SQLite table `skill_permissions`. Future calls matching this signature execute automatically.
   * **Deny:** Aborts the tool call immediately; returns a permission denied error string to the sub-agent.
2. **No timeout** (decided 2026-12-01, replacing 60 seconds): a question stays on screen until the user answers it, so that someone who stepped away can answer on return. It ends unanswered, which is **Deny**, only if what asked it is cancelled or the daemon stops. A task's and a plan's time limits stop while a question of theirs is open (decided 2026-12-04, `brain/skills/work_clock.py`).
3. **Revocation Semantics & Lifecycle:**
   * Complex time-based TTL cache expiration is unneeded enterprise overhead for a personal companion.
   * Permissions granted as `"always_allow"` persist in SQLite until explicitly revoked by the user via conversational instruction (*"Forget my permissions for git"*), on the Admin app's Skills page, or via administrative endpoint `DELETE /api/skills/{skill_id}/permissions` (`DELETE /api/skills/permissions` for every skill).
   * When revoked, the corresponding rows are unlinked from SQLite table `skill_permissions`, forcing subsequent dangerous tool calls to prompt the user again.

**As built for script skills** (2026-12-01; `brain/skills/permissions.py`, `approval.py`):

* **What is asked about** is what a run may touch: each folder or file (read, or read and change), the internet, and the local network. Enabling a skill is what allows it to run at all. Per-command questions belong to the agent's tools (Phase 2).
* **Order:** the task's advance approval; an earlier "always allow"; the companion (internet only, under the rules in §2); then the user. The local network is a separate question. One "no" refuses the whole run. What can never be granted is refused without asking.
* **"Always allow" is tied to the skill's files as they were.** `skill_permissions` has a `fingerprint` column; after any change to the skill's folder it is asked about again. A skill that changes while a question is open does not run. A path covers what is inside it, permission to change covers reading, and paths are shown and matched as where they really lead.
* **`flagged` skills** are not offered "always allow".
* **Asking:** a window beside the companion with Deny, Allow once and Always allow, which stays until answered. It takes no keyboard input, ignores clicks for the first moment, will not allow before the whole list has been shown, and draws everything as plain text. Only an overlay client's answer is accepted; the model and speech have no way to give one. A daemon stop or a cancelled run is a no. A reconnecting overlay is sent the open questions. At most 20 wait at once.
* **Typed answers** are taken from the overlay's input bar only (not `POST /chat`). The whole message must be an answer ("yes", "allow once", "always allow", "no"; also in Spanish); anything else is ordinary conversation. It answers the question that has waited longest, which is the one shown; a "yes" within a second of it appearing is not taken for it. A typed answer does not require the list to have been scrolled. A spoken answer is refused, and the companion says so.
* **Chat does not hold up answers:** the daemon runs each client's chat turns beside its message loop, in order, so a turn waiting on a question cannot block the answer.
* **Approval in advance** (`advance.py`, `grant_for_request`): rules in English and Spanish, with no model call. A sentence counts only if it gives permission ("you can", "it's OK to") and contains no negation; a folder or file ("`/path`", "`~/path`", "my documents") only if the sentence says to read or change it; questions, quoted words, code blocks and messages over 1000 characters give nothing. What is missed is asked for when needed. Try a sentence with `python -m brain.skills.manage read-approval "..."`. **Not connected to chat yet:** there are no tasks to attach a grant to until Phase 2 starts them.
* **Extra memory** (§2) uses the same window, without "always allow".
* **Revoking only narrows,** so it needs no confirmation:
  * Telling the companion, by voice or typing (`revoke.py`, rules, no model call): "forget my permissions for pdf-tools", "revoke internet access from arxiv", "stop letting git read files", "forget all permissions". The message must start with the instruction.
  * The Admin app's Skills page lists every saved permission and revokes one, a skill's, or all. It cannot give any.
  * `python -m brain.skills.manage permissions` / `forget <skill>`, and the API above.
  * Revoking affects saved "always allow" answers only. It does not stop the companion approving internet access by itself for a `local` or `bundled` skill that asks for no files (§2).
* **Audit:** `permission.*` records; if a grant cannot be recorded nothing is granted (a revocation still happens).
* **Shared run path (`runtime.py`, 2026-12-01):** `SkillRuntime.run(skill, command, access, task)` is the one way a skill's command is run. It resolves the skill (installed and enabled, else refused before anything is asked), has the broker decide what it may touch, and runs the command in the sandbox under the shared limits, with the audit log. The deployment folder and the code are never grantable. Phase 2's agent tools call this; nothing else starts a skill's command. **Not built yet:** the agent tools and the connection of advance approval to real requests.

### 4. Skill Activation & Context Budget

**Problem.** A catalog can be far larger than any prompt. Measured on 227 published community skills (the Hermes Agent and Anthropic repositories; tokens estimated as characters ÷ 4):

| Content | Tokens |
|---|---|
| Name + description of all 227 (the standard's "metadata" tier) | about 6,000 |
| Median / largest single description | about 18 / about 250 |
| Full instructions (`SKILL.md` bodies) of all 227 | about 580,000 |
| A 13,700-skill catalog (OpenClaw scale; extrapolated) | about 360,000 for names and descriptions alone |

Even the metadata tier alone does not fit a small local model on every turn, so "progressive disclosure" of bodies is necessary but not sufficient. The cost of skills in the prompt must be **independent of how many are installed**.

#### 4.1 Invariants

1. **O(budget), not O(N).** The tokens spent on skills in any prompt never exceed a budget derived from the active backend's context size (4.4), however many skills are installed. Enforced where the prompt is assembled, and covered by a test with a catalog far larger than the budget.
2. **Disabled means absent.** A disabled skill costs zero tokens and cannot be reached by any call, including a model that guesses its name (the registry already behaves this way for typed actions).
3. **The model cannot enable skills.** Enabling a skill widens what the companion may do, so only the user can do it, with an explicit confirmation (4.2). A model reply, a tool result or a skill's own text can never enable anything. *Disabling* is safe and needs no confirmation.
4. **Skill search never costs an LLM call on ordinary dialogue.** The keyword search is local and runs only when a request looks like it needs a skill. A model call happens only to choose between several remaining candidates (4.3), uses the small routing model first, and never delays a plain conversational turn.
5. **Over budget degrades visibly.** Lowest-ranked entries are dropped and a `skill.context` event records what was dropped. Text is never silently truncated mid-instruction.

#### 4.2 State: installed, enabled, pinned

Three independent facts per skill, not one switch:

| Fact | Meaning | Who sets it | Default |
|---|---|---|---|
| **installed** | on disk under `<skills dir>/<source>/<name>/` | the importer | |
| **enabled** | eligible to be offered at all | the user (invariant 3) | `local`/`bundled`: yes. **`imported`: no.** `flagged`: no, and the UI says why |
| **pinned** | always shown to the companion as a one-line stub | the user | no |

Exposure levels, each strictly more expensive than the last:

| Level | What is in context | When |
|---|---|---|
| L0 absent | nothing | not enabled |
| L1 discoverable | nothing per skill; one fixed hint line naming `find_skill` and the categories of enabled skills (4.3) | enabled, not pinned |
| L2 stub | `name: first sentence of description`, capped at 160 chars | pinned, or returned by this turn's search |
| L3 activated | the full `SKILL.md` body | loaded into the agent that runs the task |
| L4 resource | one `references/` or `assets/` file | the activated skill asks for it |

State is stored in SQLite (§6, `skill_state`), not in `config.toml`, so it can change at runtime without a restart.

**Confirming an enable.** Enabling needs a confirmation the user can give **without a microphone**: a typed answer or a click. **A spoken "yes" is never accepted**, for any skill: it can be produced by anyone in earshot or by the companion's own speaker. A spoken request may *start* an enable ("turn on the arxiv skill"); the companion then asks for the typed or clicked confirmation. A `flagged` skill requires the stronger form, the skill's name typed out. A confirmation not given within 60 seconds leaves the skill disabled.

Where that confirmation happens: the **CLI** (`python -m brain.skills.manage enable <id>`, which asks you to type the answer), the brain's **`POST /api/skills/state`** (the call refuses unless `confirmed` is true, plus `confirm_text` equal to the skill name for `flagged` ones; the client is responsible for really asking), and later the **overlay** (typed in the input bar or a click on the prompt). The **status page stays read-only**, as its own spec requires: it shows each skill's state and the token meter but has no switches. The model cannot reach any of these: no typed action can change skill state, and a test asserts it.

**API authentication** (decided and built 2026-11-30): the brain's API and WebSocket require an access token, and the Admin app a one-time sign-in per browser ([SPEC_BRAIN.md](SPEC_BRAIN.md), [SPEC_STATUS_PAGE.md](SPEC_STATUS_PAGE.md)). Without it any local process, a networked skill included, could enable a skill. The token file is in the user's hidden config directory, which a sandbox can never be granted; a runner given a custom `auth_token_file` must list it as protected.

**Identity and name clashes.** The canonical identifier is always `<source>/<name>` (for example `hermes-agent/arxiv`). It is what `skill_state`, pins, logs and task records store, and it never changes. People and the model use a short form:

* The bare `name` works only while it is unique among installed skills.
* When two installed skills share a name, the bare name becomes ambiguous (the companion asks) and the **static suffix `@<source>`** is always valid: `pdf@hermes-agent`, `pdf@anthropics-skills`.
* The suffix is the source label chosen at install time, so it is fixed by the install, not by what else is installed. The user may set a short `alias` per skill (`skill_state.alias`).
* *Why static, not a dynamic counter (`pdf`, `pdf-2`):* a counter depends on install order and would silently change what an old reference means. A suffix drawn from the source never shifts under an existing reference. The default label should be the repository name alone (`hermes-agent`), falling back to `owner-repo` only when two sources would collide.

#### 4.3 Selection without listing

```
user request ──► keyword search over enabled skills (name + description + tags + category)
                        │  local, in-memory index, no model call
                        ├─ 0 candidates ──────────────► answer without a skill
                        ├─ 1 candidate ───────────────► select it
                        ├─ 2 or more candidates, and the top score beats the runner-up by winner_margin
                        │                              ► select the top one
                        └─ close candidates (no clear leader)
                                                       ► routing model chooses among their stubs
                                                         (main model only if the routing model is
                                                          unavailable or not confident)
                        ▼
   model proposes use_skill(<id>); the registry validates it (enabled, exists)
                        ▼
   Supervisor starts a Track 3 task whose context holds ONLY that skill (L3)
```

* **Least context first.** The cheapest mechanism that works is used, and each step escalates only if the previous one leaves more than one option. The rule is deterministic and unit-tested without any model: **one candidate wins outright; with more, the leader wins if its score is at least `winner_margin` times the runner-up's, however many candidates there are; otherwise the routing model chooses**, and it sees at most `search_top_k` stubs. `winner_margin` starts at 1.5. (Changed 2026-12-01: the original rule sent every search with more than three candidates to the routing model, and the first measurement showed that was nearly all of them; accepting about 5% wrong picks on the cases it now skips was decided by the user. A wrong pick runs nothing by itself: the skill's own permission questions still apply.)
* **Send enough, let the model ask for more.** Context is assembled for the smallest eligible backend window, and what is sent is a small, ranked, bounded set. A model that needs more calls `find_skill` again with a different query or category, or asks for a reference file (L4). Pulling is cheap; over-sending is not.
* **Categories first, skills second.** Many catalogs (Hermes among them) group skills by category. The importer records each skill's `category` (its parent path inside the source) in `.source`; categories are indexed as tags and the L1 hint lists the categories of enabled skills (at most `max_hint_categories`, inside the budget), so the model can narrow before it searches: `find_skill(query, category?)`.
* **Index:** a small in-memory BM25 index over the metadata tier, rebuilt on install, enable or disable. Pure Python, no new dependency. Embeddings are a later option, justified only by measurement.
* **As built (2026-12-01; `search.py`, `selection.py`):** the index covers name (counted 3 times), tags (2), category (2) and description (1), with a light stemmer and English and Spanish filler words removed; only enabled skills are in it. It is rebuilt when a skill's state changes and at least every 30 s (skills are installed from outside the daemon). `decide` is the fixed rule above. `SkillCatalog` provides `find` (stubs that fit the catalog budget, whole stubs only, the rest reported as dropped, a `skill.context` event each time), `use` (the body of an enabled skill, refused if disabled or larger than the activation budget of the smallest backend), `reference` (one text file under `references/` or `assets/`, never a link or anything outside) and `select` (the rule, then the routing model through `Router.routing_chat`; its answer counts only if it names one of the candidates, otherwise the main model chooses from the same candidates). `python -m brain.skills.manage search "..."` shows what a request finds; `recall <queries.toml>` measures recall@k. **Not built yet:** putting `find_skill` and `use_skill` into the model's prompt and replies (nothing could run the chosen skill before the agent runtime exists), and the recall measurement itself, which needs the 227-skill corpus and a list of queries with the skill each should find. The catalog notices an install, removal, enable or disable made from outside the daemon (the importer, `manage`) at once, with no restart: it rebuilds when a folder under the skills folder changes or a skill's state changes, and in any case every 30 s.
* **Quality depends on descriptions.** The standard asks authors to say what a skill does *and when to use it*. The user may add search tags in `metadata` (`deskmate.tags`).
* **Typed actions are counted too.** The built-in actions' prompt block is accounted against the same budget; it is small, but not exempt. Built-ins keep their own `[skills] disabled` list (4.7): turning one off is a different decision from turning off a third-party skill.

#### 4.4 Context size and budget configuration

Budgets must scale with the backend actually answering. Context size is a property of the backend: fixed for local inference (the hardware is the limit), different for each cloud model. It is recorded in config, not guessed, and **the same field exists on every backend, local or cloud, so the budget code is identical wherever the model runs**:

```toml
[llm.local]
context_tokens = 8192            # set to the real value of the loaded model (e.g. llama-server -c)

[llm.cloud.anthropic]            # per provider; a per-model table is allowed where one provider serves several
context_tokens = 200000

[skills]
catalog_fraction = 0.03          # share of the backend's context that stubs may use
catalog_token_cap = 400          # ...never more than this, however large the window
activation_fraction = 0.25       # share a worker may spend on the activated skill body
winner_margin = 1.5              # leader must beat the runner-up by this factor to skip the routing model
max_pinned = 8
max_active_skills = 1            # skills loaded into one worker at a time
search_top_k = 5
max_hint_categories = 12
```

The budget is `min(cap, fraction × context_tokens)`. Because the router can fail over between local and cloud, the prompt is assembled for the **smallest eligible window** and the model pulls more when it needs it (see "Send enough", 4.3). The same `context_tokens` value is what a future **session-compaction** feature needs to know when to summarise history; compaction is a separate decision, out of scope here.

#### 4.5 The companion as supervisor

When a task uses a skill, the **agent** owns the skill: it loads the body, decides how to apply it, and its context holds the instructions (4.3). The companion does not execute the skill and does not micromanage steps. It is the supervisor, with three jobs:

1. **Clear the plan before execution.** The agent first states what it is about to do (for Track 3, the `propose_work_plan` contract in §5, or a short step list for a single task). The companion checks it before anything runs. Deterministic checks come first: the skills and tools named are enabled and in the task's allowed set; the plan is within the turn, token and time budgets; nothing in it needs a permission that has not been granted. Only if those pass, and only when the plan is large or touches something sensitive, does a model read it to ask "does this match what the user asked for?" It may approve, ask the agent to revise, or ask the user.
2. **Track what is done and what is pending.** Task and step state is recorded (`plans`, `tasks`, `task_logs`, §6). The companion can answer "how is that going?" from this record without asking the agent, and shows progress through `agent_task_progress` events.
3. **Intervene at defined checkpoints only.** Between plan approval and completion the companion does not review each step. The checkpoints are the ones that already exist: a dangerous call raising a permission request (the Permission Pre-Approval Flow above), a budget being exhausted, a step failing, and the user cancelling. At each, the companion decides whether to continue, pause, ask the user or stop.

The principle is the same as in 4.3: deterministic checks first, a small model next, the main model last.

**What counts as a "big" or "sensitive" plan (proposed; to be tuned).** Both are task-relative, so neither is a fixed number. The approach:

1. **A deterministic floor.** Every tool belongs to a risk class (`read`, `write`, `exec`, `network`, `credentials`, `irreversible`; the sandbox grants already name most of them). A plan's oversight level is computed from what it contains: any `irreversible` or `credentials` step, or `exec`/`write` outside the task's own working area, sets `high`; any `write`, `exec` or `network` sets `normal`; read-only sets `low`. Size is judged against the task's own budgets and history (a plan notably larger than its declared `max_turns`, or than the median for that skill, is bumped one level), not against a global constant.
2. **The model may only raise it.** After the floor is computed, the supervisor (routing model first) may escalate the level based on context ("this touches the user's tax folder"). It can never lower it below the floor, so a mistaken or manipulated model call cannot make a risky plan quieter.
3. **The level tells the agent how often to report.** It becomes part of the task envelope: `oversight = {level, report_every_steps, approve_before: [risk classes]}`. `low`: report at completion. `normal`: report at each milestone. `high`: approval before each step in the listed risk classes, plus a periodic heartbeat. The agent reports; the companion does not poll.
4. **Escalation during the run.** A failed step, a budget at 80%, or an unexpected tool request raises the level for the rest of the task.

#### 4.6 Observability

* Per turn, a `skill.context` event: `{pinned, offered, activated, tokens_used, budget, dropped}`.
* The status page (read-only) shows each skill's state (installed, enabled, pinned, tier, exposure level), a meter of skill tokens against budget, and the dropped list. This is how you notice trouble before the model degrades. Changes are made with the CLI or the brain API (4.2).
* `GET /api/skills` carries `id`, `enabled`, `pinned`, `exposure` and `stub_tokens` per skill, and a `budget` summary.

#### 4.7 Phasing, decisions and what is still open

| Phase | Scope |
|---|---|
| **V1 (now)** | `context_tokens` on every backend; `skill_state` table; enable/pin through the CLI and brain API with typed confirmation (status page read-only); stub builder and token estimator; importer records `category` and uses repository-name source labels; the budget meter. Imported skills stay inert and are not put in the prompt, so the meter reports what *would* be sent. Invariant 1-3 tests. |
| **Phase 1** | Script skills (`track = "script"`, `local` and `bundled` only): sandbox and resource limits, API authentication, permission and network approval, and the shared run path (`runtime.py`). A stand-alone script runner (and so the `deskmate.entrypoint` decision, open item 4) was dropped on 2026-12-01: Phase 2's agent runs a skill by following `SKILL.md`. |
| **Phase 2** | Skill selection (keyword index, `find_skill` / `use_skill`, routing-model disambiguation; voice-started enables) and agents (the capacity governor of §3, worker-scoped activation L3/L4, plan clearing and checkpoints in 4.5). Imported skills can run from here. **Built 2026-12-01: see "Agents, as built" below.** First run against a real model 2026-12-02. |
| **Phase 3** | Hierarchical orchestration (§5). **Built 2026-12-02** and run against a real model on a scratch brain (a plan of two script tasks and one agent task completed and was announced once): see "Phase 3: groundwork done and plan" and "Plans, as built" below. |
| **Later, if measured necessary** | Embeddings; usage-based ranking; session compaction (its own ADR). |

**Decided (2026-10-26):**

| # | Decision |
|---|---|
| 1 | Imports start **disabled**; the user enables each one. |
| 2 | Context size is a **config value on every backend**, local and cloud alike (`context_tokens`); budgets are fractions of it with absolute caps. |
| 3 | The **agent owns the skill** and loads it; the companion supervises: it clears the plan, tracks progress and intervenes at checkpoints, not per step (4.5). |
| 4 | **Least context first:** keyword search; one candidate wins; two or three go by score margin; more than three go to the routing model, then the main model only if needed. |
| 5 | Built-in typed actions keep their **separate** `[skills] disabled` list. |
| 6 | Enabling is confirmed by a **typed or clicked answer**; a spoken "yes" is **never** accepted; flagged skills need the name typed (4.2). |
| 7 | Name clashes use a **static `@<source>` suffix** on a never-changing `<source>/<name>` id; the user may set an alias (4.2). |
| 8 | **Categories** are recorded and used to narrow search (4.3). |
| 9 | `max_pinned = 8` and 160-character stubs are starting values, to be tuned. |
| 10 | **Send enough, let the model ask for more:** assemble for the smallest eligible window; the model pulls more by calling `find_skill` or asking for a reference. |
| 11 | The status page stays **read-only** for skill state; skill switches live in the CLI and brain API (and later the overlay). Revoking saved permissions is allowed there (2026-12-01, §3). |

**Still open (to settle while building):**

1. **Plan oversight levels (4.5):** the risk classes, the thresholds that bump a level, and the default reporting cadence per level are proposals and need to be tried on real tasks.
2. **`winner_margin` value and the routing model's prompt** need a query set against the community corpus. **First measurement (2026-12-01):** 204 skills from the Hermes Agent and Anthropic repositories (as installed by the importer), 64 queries written by us in plain language (so not independent of the descriptions; a real user's wording will do worse). **recall@5 = 60/64 = 0.94.** With the rule as written (more than 3 candidates always go to a model), 56 of 64 queries need the routing model, and the margin hardly matters (1.0 to 2.0 changes only 4 outcomes). Applying the margin to any number of candidates would select 39 of 64 without a model at 1.5, 37 of them right (2 wrong), or 51 right and 5 wrong at 1.1. **Decided:** the margin applies to any number of candidates (`max_auto_candidates` is removed). Re-measure with queries not written from the descriptions, and once the routing model's own accuracy is known.
3. **Per-model context sizes** for a cloud provider that serves several models: one `context_tokens` per provider entry is enough while an entry names one model, which is the current config shape.
4. **Script entry point:** not needed while Phase 2 runs a skill by following `SKILL.md`. Only a no-model script run would need one (proposal: `metadata` key `deskmate.entrypoint`, a path inside the skill, no arguments); revisit if that mode is ever wanted.
5. **Syscall filtering** in the sandbox: only what the audit needs is refused today. Whether to add a general hardening filter, and which.

#### Agents, as built (2026-12-01; `brain/agents/`)

* **`store.py`**: `tasks` and `task_logs` in `state.db` (§6 columns, plus `oversight` and `priority`); a task still running when the daemon stopped is marked failed on the next start. The `plans` table came with Phase 3.
* **`loop.py`**: one agent answers each turn with one JSON action: `plan` (required first), `find_skill`, `use_skill`, `read_reference`, `run`, `done`, `fail`. `run` is `SkillRuntime.run`, so every command goes through the sandbox, the permission questions, the network rules and the audit log; the agent must have loaded the skill first. A skill's text and a command's output are shown to the model as data. The system prompt tells it that other assistants' tool names (`Bash`, `Read`, `Write`) all mean `run`. Context is kept inside 70% of the smallest window: loaded skill instructions and the goal stay, the oldest results are dropped first. Each result says what turns and tokens are left, and with about three replies left tells the helper to finish with what it has. A search that matched nothing (exit 1, no error, `grep` or `rg`) is not a failed command, so it raises no oversight. Three unreadable answers in a row fail the task; each is recorded in the task log. A local server is asked for the helper's replies in JSON mode (`response_format`): the local model sometimes opened a reply with its `<tool_call>` tag, which the server took for a tool call and answered as empty, and sometimes escaped a search pattern in a way that is not JSON (replayed failures, 2026-12-04: 10 of 50 unusable without it, 0 of 50 with it). A server that refuses the field is asked without it; it is also left off when `[llm.local] reasoning` is on, which has not been tried with it. Cloud providers are not asked. The helper is also told that the summary must give the answer by itself, and that it must not claim to have read or done more than its results show (seen 2026-12-04: a summary that only announced the answer, and an answer claiming all six parts of a page after reading five). Those two are instructions only. Length is also checked (decided 2026-12-05): the helper marks its answer `fact`, `summary`, `digest` or `full`. `digest` is what is asked for by "what does this page (file, message) say?": 150-250 words of what it says, told as facts, with the whole answer saved for the user to read. `full` is only for being asked to hear all of it; it leaves out references, links and menus and is told to stop at 1200 words and say what was left out, because a whole page in one reply ran past the reply limit (3000 tokens) and the run ended with nothing said (2026-12-05). Outside its bounds a reply is sent back once to be written again (`_within_length`): a `summary` over 100 words (it is told 80), a `digest` over 300, or a `digest` under 130 when the longer `answer` shows there is more to tell. The check counts words; it does not judge whether they tell the content or only list its topics. Nothing is ever cut: the first stands unless the rewrite ends as a sentence and is nearer what was asked, and the longer text is kept. A plan's worker is not checked. A rewrite is told to keep any statement that something was not read or done (instructions only). Wording alone was not enough: it left concise page summaries at 119-302 words (2026-12-04), and "what does it say" at 41-102 spoken words, often a table of contents (2026-12-05). What the check cannot see is a helper that picks the wrong length. **Open (2026-12-06, left for later):** a `full` answer is not spoken in full. In both test runs (English and Spanish) the helper put 1700-1800 words in `answer` and spoke a 32-76 word introduction. Speaking the saved text instead would be about ten minutes of speech and would meet the 6000-character guard on what is said. The system prompt names the computer's system and processor (`host.py`). The helper's first message lists the enabled skills (id and stub, as data, within the catalog budget): without it the local model made up a skill name before searching (2026-12-04). This is not the Abilities of §5: nothing is grouped or ordered. A plan step lists the `programs` it will start, and a plan naming one this computer does not have is sent back. The programs a `bash -c` line starts are looked for as the command's own first word is. The helper is told never to install or download a program. A `run` that cannot run (no skill loaded, a program not present, shell syntax as separate parts, a folder that is never shown) is refused before the user is asked anything; one naming no skill uses the only one loaded. Budgets: `[agents] max_turns` (25), `max_tokens` (200000, the whole task, estimated), `reply_tokens` (3000, one reply), `timeout_s` (time waiting for the user's answer does not count). One model request may take `request_timeout_s` (180), not the provider's `timeout_s`, which is set for chat replies; a request that still times out fails the task with "the model did not answer in time".
* **Asking again** (decided 2026-12-04): while no job is running or waiting, the prompt says so and the same is put after the user's message (not shown or stored), asking for `start_task` again. Measured on the local model, for a repeated request: after a finished job a new one was started 7 of 16 times with neither, 12 with the prompt line, 13 with the note as well; after a job only promised, 10, 10 and 15. It is not certain.
* **"Always allow" a program on a step** (decided 2026-12-04, `brain/skills/step_programs.py`): a step question offers it when the step needs only `exec` (no network, nothing written outside the task's folder) and every program it starts is certain. A `bash -c` line is read strictly: `$`, backticks, brackets, background `&` and here-documents mean no offer, and so do shells, interpreters and programs that run others (`python`, `node`, `npx`, `xargs`, `env`, `sudo`...). `sed`, `awk` and `find` can start other programs and are offered all the same: with no network and no writes the sandbox bounds what any of them can do. Saved per program, for every skill's tasks (the user's choice: allowing `grep` allows `grep` whoever calls it), so it is tied to no skill's files and flagged skills use it too. `manage forget-program <program>` takes it back, as does forgetting all permissions. It changes nothing about the folder, network and skill questions.
* **The end of a task** (`report.py`, decided 2026-12-04): `done` carries `kind` (`answer` or `action`), a `summary` that is said in full (a guard cuts it at a sentence end past 6000 characters) and an optional `answer`. With no summary (or only the word "done"), the `answer` is what is said. The helper is told the language the user asked in and writes its `name`, `summary`, `answer` and failure reason in it, whatever language the pages are in; the end is told in that language even if the user has spoken another since (2026-12-04). A web address is shown whole and said as its site's name. For an answer the companion says it; for an action, "Finished: <name>", where `name` is a few words for the job that `done` also carries (a request that lists its steps is tiresome to hear back; with no name, or one over 100 characters, the first sentence of the request is used). Something looked up that is over 200 characters is saved to `<workspace>/agent_tasks/<id>/answer.md` so it can be read as well as heard (as is anything with more in `answer` than is said); that, or a file the task changed in a folder the user let it change, is named. For something looked up, in a document file type (`.md`, `.txt`, `.csv`, `.pdf` and the like, never anything that runs), the companion asks whether to open it; the next message answers (a plain yes or no, handled without a model, within ten minutes). A task of a multi-task plan has no report of its own: the plan's end is said as before.
* **`plan.py`**: the plan is cleared before anything runs (4.5). Deterministic floor: irreversible or credentials, or a write outside the task's own folder (`<workspace>/agent_tasks/<id>`), is `high`; any write, command or network use is `normal`; reading only is `low`; a plan using 80% of its turns is bumped one level. Differences from the proposal in 4.5: a command is `normal`, not `high`, because it runs in a sandbox that grants nothing the user did not allow; steps may not exceed `max_turns`. A reviewer (the routing model) reads a plan that is not `low` and may only raise the level. Levels set `report_every_steps` (0, 3, 1) and `approve_before`: `high` asks the user before each write, exec, network, credentials or irreversible step (an ordinary question with a click or typed answer). During the run the level rises once for a tool outside the plan (not `find_skill` or `use_skill`, which run nothing; decided 2026-12-04), a failed command, and 80% of the budget.
* **`manager.py`**: `start` returns at once; the agent runs as an asyncio task. `cancel` cuts off the model request, stops the sandboxed process, and gives the slot back. While any task runs and the user is not in conversation, the overlay is sent `status_update: thinking` (its existing thinking pose); it is sent `idle` when the last task ends or the user starts talking. `agent_task_progress` and `agent_task_complete` are broadcast with `task_id`, `plan_id` (null), description, percent. When a task ends the companion says so (not for a cancel), by voice unless the user is talking.
* **What the user allowed with the request** (advance approval, §3) is read from the user's own message at the start of the turn (`agents/request.py`), never from the model's `goal`; the user confirms it with a click before the agent starts, and it counts for that task only. Refused, the task fails before the model is asked.
* **The companion's actions:** `start_task(goal)`, `task_status(task?)`, `cancel_task(task?)`; the prompt carries one line (`SkillCatalog.hint`) naming the enabled skills (their categories when there are more than `max_hint_categories`) and saying that such a job goes to `start_task` even if it is a single step (changed 2026-12-04: with only the category `skills`, which was a folder name, the local model started a task for 7 of 12 plain web questions, and 11 of 12 with names). The companion never loads or runs a skill itself, and no action can enable one.
* **Dedicated Task Mode** is asked only where nothing else is possible (one local slot, no cloud, no loan): "Dedicate the companion to this task?", with a click or typed answer. While handed over a companion turn gets the canned "Give me just a second" line and a thinking gesture, and no model call. A message that is only "stop", "cancel", "never mind" (or the Spanish ones) takes the companion back and stops the task, as does the Stop button on the status page. The overlay's tray menu has "Stop the task (…)" while a task works (it sends `task_cancel`, which stops every task and takes the companion back). Escape still only closes the input bar: it is not a stop key, because the bar closes for many reasons.
* **Observability:** `GET /api/tasks`, `GET /api/tasks/{id}` (with its log), `POST /api/tasks/{id}/cancel`; `tasks` in `GET /api/status`; the Admin app's Skills tab has a Tasks panel (state, goal, turns and tokens, oversight level, what holds work back) with a Stop button, its only write.
* **Backend and tokens:** `[agents] backend` (`auto`, `local`, `cloud`) picks where a task's requests go. A task's token count is what the provider reported when it does (local and cloud clients report it), else four characters a token.
* **Overlay:** it keeps the task's current description (`agent_task_progress`) for the tray menu and tooltip and clears it on `agent_task_complete`; the body uses the thinking pose.
* **Not built:** an animation of its own for a working agent (the thinking pose is used).

#### Phase 3: groundwork done and plan (2026-12-01)

**Groundwork already in place (nothing user-visible changes):**
* `brain/agents/dag.py`: parses the planner's `tasks` list (ids, goals, track, skills, `depends_on`, per-task budgets with defaults), validates it (at most 8 tasks, no duplicate id, no unknown dependency, no cycle, every named skill enabled, total turns and tokens and the longest dependency chain's time within a ceiling), orders it (dependencies first, equal plans give equal orders), and says what is `ready` and what is `blocked_by_failure`. Pure functions, tested without a model.
* `plans` table, and `tasks.plan_id`, `parent_task_id`, `depends_on` now written and read by `TaskStore` (`create_plan`, `update_plan` recounts finished tasks, `get_plan`, `plan_tasks`). `Task.view()` carries `plan_id` and `depends_on`.
* Events already carry `plan_id` (null for a single task); the overlay and the Tasks panel already show a task by description.
* Workers cannot spawn: the agent tool list (`brain/agents/plan.py` `TOOLS`) has no spawn or plan tool, and the companion's `start_task` is the only way to start one.

**Work, in order** (each step is shippable on its own):
1. **Roles (built 2026-12-02).** `AgentRun` takes a `role`: `solo` (today), `planner`, `worker`. Only a planner has the `propose_work_plan` tool; the tool list is chosen by role in one place, with a test that no other role can name it. A solo agent that finds the job too big may switch to planner by calling the tool, so there is still one entry point (`start_task`). As built: `plan.tools_for(role)` is the single place that decides; the tool is only accepted once something can run a plan (`Dependencies.propose`, set in step 2), so until then the agent is not told it exists.
2. **`propose_work_plan` (built 2026-12-02, `brain/agents/proposal.py`; offered to agents since step 3).** Calls `dag.parse` and `dag.validate` with the ceiling from `[agents]` (new `max_plan_tasks = 8`, `max_plan_turns`, `max_plan_tokens`), then clears the plan as a whole: the oversight floor of `plan.py` computed over every task's declared steps (the highest wins), the reviewer may only raise it. At `high` the user is asked once for the whole plan (a list of the task goals), not per task; each task still asks before its own risky steps. The reply to the planner is the ADR's `plan_id` / `execution_graph` object. As built: every task may carry its own declared `steps`; a task that declares none counts as one command, so a plan is never below `normal`; a `script` task carries a `command` list and one skill (stored with the task); the plan and its tasks are written as `pending` with stored ids and the planner's task as their parent; a plan refused twice makes the planner do the job itself.
3. **`PlanRunner`** (built 2026-12-02, `brain/agents/runner.py` and the manager; the plan tool is now offered to agents, `[agents] plans = true`; tested with scripted models only until the scratch run below). Registers the plan and tasks in the store, starts every `ready` task through the existing manager, so each runs the same loop, takes slots from the capacity governor and appears in the Tasks panel. With one slot the ready tasks simply run one after another. A failed or cancelled task marks everything downstream cancelled with the reason "a task it needed did not finish" (`blocked_by_failure`). The plan is `completed` when every task is, `failed` otherwise, `cancelled` when the user stops it. A plan running when the daemon stops is marked failed on the next start (as tasks are now).
4. **Results between tasks** (built 2026-12-02: a task's first message carries what the tasks it needs found, as data; a result longer than the summary is written to `result.txt` in the task's own folder and the summary names the path, which the later task reads only by asking for it). A task that depends on others gets their summaries (bounded, e.g. 1,000 characters each) in its first message, labelled as data. Larger results are written by the earlier task to its own folder and named in the summary; the later task is told that path and needs its own permission to read it.
5. **What the user allowed** (built: read once when the plan starts, shared by its tasks) with the request (the advance grant) applies to every task of the plan started from that request, and to nothing else; it is read once, when the plan starts.
6. **Companion side** (built 2026-12-02). `task_status` and `cancel_task` accept a plan id; the companion says briefly when each milestone finishes at `normal` and `high` oversight (`report_every_steps`) and once at the end at `low`. `agent_task_progress.percent` for a plan counts finished tasks over total.
7. **Admin app** (built 2026-12-02; the DAG is drawn as a graph, not only a list). A Plans view: the DAG as a list with each task's state and dependencies, and a Stop for the whole plan (`POST /api/plans/{id}/cancel`); `GET /api/plans`, `GET /api/plans/{id}`.
8. **Tests and exit criteria** (section 8, Phase 3): a lead planner calls `propose_work_plan` and gets a `plan_id`; the supervisor runs tasks in dependency order and in parallel where slots allow; a failure blocks only what depends on it; cancelling a plan stops its running tasks and releases their slots; a bad plan (cycle, unknown skill, over budget) is refused with a reason the planner can correct.

**Decisions (2026-12-01, from the user):**
* **Track `script`: yes.** A `script` task carries an explicit `command` (list) and one `skill`, runs through `SkillRuntime.run` with no model call, is held to the same permission questions, and counts as `exec` for the oversight floor. The planner picks whichever track needs the least model interaction: a fixed, known command is a `script`, anything that needs judgement between steps is an `agent`.
* **Track `tool`: no code of its own.** It is an `agent` task, but not capped at two turns: a task that has to repeat the same tool many times may, within its own turn, token and time budgets. Repetition is queued, not recursive: work waits as rows in the task database and only `max_running` asyncio tasks exist at once, so there is no stack of suspended coroutines. The queue is bounded by `[agents] max_queued` (default 16; a new task past it is refused with the reason). A job that loops over many items is one looping task, not many queued ones.
* **Lent-slot interruptions: accepted.** A plan's tasks are interrupted when the user speaks; the Tasks panel shows why a task waits.
* **Limits are configuration.** `[agents] plan_max_tasks = 8`, `plan_max_turns = 150`, `plan_max_tokens = 1200000`, `plan_max_chain_s = 1800` (0 = no limit) and `plan_timeout_s` (0 = off) bound a plan; `timeout_s` still bounds each task by itself. Both levels exist; either can be raised or turned off.
* **Telling the user how long.** `notify_over_s` (default 60): when tasks like the new one usually take longer, `start_task` hands the companion that fact and it tells the user. The estimate is the median of the last completed tasks (three needed), else a running task's own pace after two turns; it is never shown as a promise. For a plan the same is done along the longest chain once the plan runner exists.
* **Admin page.** The Tasks card shows a ticking run clock, the time limit, an estimated time left (or "taking longer than usual" / "no estimate yet"), how many tasks wait, and a Log button per task with every step the agent took (action, input, output).

**Risks:** a small local model may not produce a valid DAG (mitigation: the refusal reason goes back to it, and one corrected retry is allowed before the task falls back to running as a single agent); a plan's cost is the sum of its tasks (mitigation: the ceiling and the up-front question at `high`).

### 5. Abilities: which skills can do a job (proposed 2026-12-04, not built)

**Problem.** The helper finds a skill by matching words (4.3) and is shown at most `search_top_k` (5) stubs. As skills that do the same job accumulate, a suitable one can be missed because its author worded it differently, and which one is chosen depends on how its description reads. Programs on the computer (`curl`, `wget`) are not seen at all unless a skill wraps them: every command runs inside a skill.

**Proposal.** Group skills by what they can do.

1. **A short, fixed list of abilities**, kept by Deskmate. A first list: `read a web page`, `search the web`, `read documents`, `work with files`, `work with images, audio or video`. An ability is added when two installed skills need it, not in advance.
2. **A skill is given abilities when it is added.** Deskmate suggests them from the description and the user confirms or changes them in the Admin app. A skill may have none. Nothing in a skill assigns one by itself: its text is its author's, so it is only the basis of a suggestion.
3. **Kept by Deskmate, not in the skill** (`state.db`, beside `skill_state`), so it works for any author's skill and survives updates. An update that changes the description raises the suggestion again and does not change what the user chose.
4. **The user orders the skills of an ability.** A new one goes last. A skill the user names in the request comes first for that task.
5. **The helper is given the list in its first message**, names only, with no search needed:

   ```
   read a web page: firecrawl, curl
   search the web: firecrawl
   ```

   Only skills that are enabled, and whose programs this computer has, are listed. The helper loads the first with `use_skill`, and moves to the next if the result is unusable. `find_skill` stays, for a job that fits no ability.
6. **Permissions do not change.** An ability allows nothing: enabling, sandbox, network and step questions are as before, for each skill separately.
7. **Size.** The list counts against the catalog budget (4.4). Names are cheap; if it does not fit, the lowest in each order are left out first.

**Limits.** The order is advice to the model. The daemon cannot tell reliably that a page came back useless, so the helper decides when to try the next skill; a small model may stop too soon. The assignment is only as good as the user's confirmation.

**Rejected.** *A built-in page reader:* it duplicates what a small skill (`examples/skills/curl`) does; reconsider if reading a page must work with no skill installed. *Permission groups* (allow or block a whole kind, as OpenClaw's tool groups do): a different problem, and abilities could carry it later. *Letting the model choose among programs:* programs are not skills and have no instructions or permissions of their own.

**Build when** two enabled skills really overlap. **Check first, with `examples/skills/curl` and Firecrawl both enabled and no abilities:** for a set of plain requests ("summarize this page"), which skill the helper picks, whether it picks the other when asked by name, and whether it moves on when the first fails.

---

## 5. Sub-Agent Lifecycle & Hierarchical Orchestration

When a complex goal is assigned, Deskmate prevents unconstrained recursion while allowing multi-agent decomposition by employing a **Hierarchical Work Plan (Directed Acyclic Graph)** model:

```
User: "Audit this repository, clean up obsolete assets, and update the docs."
  │
  ▼
Companion (Executive Supervisor)
  ├─ 1. Spawns Planning Agent: goal="Create execution plan for repo cleanup"
  │     │
  │     ▼
  │   Lead Agent #1 (Planner)
  │     └─ Proposes Work Plan (DAG) via tool: propose_work_plan(plan=[...])
  │
  ├─ 2. Companion validates Plan & registers Task DAG with ICG:
  │     • Task A: "Scan repository for unused assets" (Track 3)
  │     • Task B: "Run git clean on approved assets" (Track 1, depends_on: [Task A])
  │     • Task C: "Update docs/ASSETS.md with manifest" (Track 3, depends_on: [Task A])
  │
  ├─ 3. ICG Schedules Execution:
  │     • Dispatches Task A (Worker #1)
  │     • Upon Task A completion, dispatches Task B and Task C concurrently (subject to ICG slots)
  │
  ▼
Companion: "All tasks completed! Unused assets were pruned and docs were updated."
```

### 1. The Work Plan Validation Contract (`propose_work_plan`)

Sub-agents are workers and are **programmatically barred from invoking `spawn_agent` directly**. When a lead planner decomposes a multi-step task, it invokes the built-in tool:

```json
// Tool Call: propose_work_plan
{
  "summary": "Decompose repository audit and documentation update",
  "tasks": [
    {
      "task_id": "step_1_scan",
      "goal": "Scan codebase for unreferenced assets",
      "track": "agent",
      "skills": ["file_search", "code_analysis"],
      "depends_on": [],
      "max_turns": 8,
      "max_tokens": 16000,
      "timeout_s": 120.0
    },
    {
      "task_id": "step_2_prune",
      "goal": "Prune identified asset files",
      "track": "script",
      "skills": ["git_tools"],
      "command": ["git", "clean", "-n"],
      "depends_on": ["step_1_scan"],
      "timeout_s": 30.0
    },
    {
      "task_id": "step_3_docs",
      "goal": "Update documentation table",
      "track": "agent",
      "skills": ["file_write"],
      "depends_on": ["step_1_scan"],
      "max_turns": 5,
      "max_tokens": 8000,
      "timeout_s": 60.0
    }
  ]
}
```

The Supervisor validates the DAG (checking for circular dependencies, unknown skill dependencies, and overall budget caps) and registers the plan in SQLite, returning an explicit response payload:

```json
// propose_work_plan Supervisor Response:
{
  "plan_id": "plan_987",
  "status": "approved",
  "total_tasks": 3,
  "execution_graph": {
    "step_1_scan": {"status": "ready", "slot_tier": "agent"},
    "step_2_prune": {"status": "blocked", "waiting_on": ["step_1_scan"]},
    "step_3_docs": {"status": "blocked", "waiting_on": ["step_1_scan"]}
  }
}
```

### 2. Safety & Lifecycle Invariants

1. **Centralized DAG Scheduling by Companion Supervisor:**
   * Only the primary Companion Supervisor and the ICG evaluate and approve work plans.
   * The ICG validates the total aggregate budget (max turns, tokens, and wall-clock timeout) and enforces DAG dependency ordering.
   * Tasks with met dependencies execute in parallel if slots allow (`SubAgentSlots > 1`), or sequence automatically on constrained hardware.
2. **Strict Budget Limits:**
   * Every individual task is assigned hard limits: `max_turns` (default 10), `max_tokens` (default 32k), and `timeout_s` (default 300s).
   * Aggregate plan limits prevent cascading cost overruns: maximum total tasks per plan = `8`.
3. **Overlay Visual Synchronization:**
   * When agents are working, the daemon emits `agent_task_progress: {task_id, plan_id, description, percent}` over WebSocket.
   * The desktop overlay client maps this to V2+ **Agentic Tool Execution Animations** without blocking normal idle movements.
4. **Comprehensive Cancellation:**
   * The user can cancel active tasks or entire plans at any time (*"Stop that scan"*, pressing `Escape` during dedicated mode, or via `POST /tasks/{task_id}/cancel`).
   * Cancellation immediately issues `task.cancel()` to the worker's `asyncio.Task` (instantly terminating pending HTTP requests to local/cloud LLMs), releases ICG concurrency reservations, and asks any sandboxed child processes to stop, then forces them (on Linux, `SIGTERM` then `SIGKILL`).

---

## 6. Persisted State Schema (`state.db`)

In V2, sub-agent tasks, DAG dependencies, logs, and pre-approved permissions are tracked in SQLite within `<deploy_dir>/state.db`:

```sql
CREATE TABLE IF NOT EXISTS plans (
    plan_id TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    status TEXT NOT NULL,                -- "planning", "executing", "completed", "failed", "cancelled"
    goal_description TEXT NOT NULL,
    total_tasks INTEGER NOT NULL,
    completed_tasks INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    plan_id TEXT,                        -- Optional reference to parent DAG plan
    parent_task_id TEXT,                 -- Direct parent task if spawned via work plan
    depends_on TEXT,                     -- JSON array of task_ids that must complete before execution
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    status TEXT NOT NULL,                -- "pending", "ready", "running", "paused", "completed", "failed", "cancelled"
    track TEXT NOT NULL,                 -- "script", "tool", "agent"
    goal_description TEXT NOT NULL,
    skill_manifests TEXT NOT NULL,       -- JSON array of required skill IDs
    assigned_provider TEXT,
    turns_used INTEGER DEFAULT 0,
    max_turns INTEGER DEFAULT 10,
    max_tokens INTEGER DEFAULT 32000,
    tokens_used INTEGER DEFAULT 0,
    timeout_s REAL DEFAULT 300.0,
    result_summary TEXT,
    error_message TEXT,
    FOREIGN KEY(plan_id) REFERENCES plans(plan_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS task_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    ts REAL NOT NULL,
    step_number INTEGER NOT NULL,
    action_name TEXT NOT NULL,
    input_payload TEXT,
    output_payload TEXT,
    FOREIGN KEY(task_id) REFERENCES tasks(task_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS skill_state (
    skill_id TEXT PRIMARY KEY,           -- "<source>/<name>", e.g. "hermes-agent/arxiv"
    enabled INTEGER NOT NULL DEFAULT 0,  -- 1 = eligible to be offered
    pinned INTEGER NOT NULL DEFAULT 0,   -- 1 = always shown as a stub (requires enabled)
    alias TEXT,                          -- optional user-chosen short name
    changed_by TEXT NOT NULL,            -- "default", "cli", "api", "overlay"
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS skill_permissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    skill_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    target_pattern TEXT NOT NULL,        -- Regex or path prefix matching authorized operations
    decision TEXT NOT NULL,              -- "always_allow"
    fingerprint TEXT NOT NULL,           -- digest of the skill's files when approved
    created_at REAL NOT NULL,
    UNIQUE(skill_id, tool_name, target_pattern)
);
```

---

## 7. The Four V1 Non-Breaking Accommodations

To ensure V1 code seamlessly accommodates V2 skills, DAG work plans, and sub-agents without breaking architectural rewrites, the following lightweight hooks are incorporated into the V1 specifications:

1. **Dynamic Tool Registration Interface in `router.py`:**
   Expose an extensible tool registration hook `register_tool(name: str, description: str, parameters: dict, handler: Callable)` in `router.py`, allowing V2 skills to plug in dynamically alongside V1's hardcoded `change_appearance` and `revert_appearance`.
2. **Subprocess Execution Utility in `brain/`:**
   Standardize background subprocess execution on `asyncio.create_subprocess_exec` with environment sanitization (already implemented for `blender_gen.py`), making it reusable for Track 1 script skills.
3. **Reserved Concurrency Configuration Keys:**
   Reserve `max_parallel_slots = 1` under `[llm.local]`, `max_concurrency = 4` under `[llm.cloud.<provider>]`, and `max_script_workers = 4` under `[skills]` in `config.example.toml` and [SPEC_BRAIN.md](SPEC_BRAIN.md).
4. **Task State & Permission Event Skeletons:**
   Reserve `agent_task_progress` (including `plan_id`), `agent_task_complete` (including `plan_id`), `agent_permission_request`, and `agent_permission_response` in the WebSocket IPC protocol taxonomy as recognized but unhandled V1 event types.

---

## 8. Actionable Exit Criteria & Automated Testing Matrix

* **V1 Readiness:**
  * Agent Skills are parsed and validated (`brain/skills/agentskills.py`), vetted and installable (`importer.py`, `safety.py`), listed on the status page, and never executed.
  * `context_tokens` is configurable per backend; skill enable/pin state persists in `skill_state`; imports start disabled and enabling needs a typed or clicked confirmation; the CLI and brain API change it and the (read-only) status page shows state and tokens spent on skills against the budget.
  * With a catalog 100x larger than the budget, the skills portion of the prompt stays within `catalog_token_budget` (test).
  * A disabled skill cannot be reached by any call; nothing in a model reply or tool result can enable one (tests).
  * `router.py` exposes open tool registration.
  * Config parses reserved concurrency keys (`max_parallel_slots`, `max_concurrency`, `max_script_workers`).
  * Subprocess utilities are centralized.
  * IPC schema reserves task and permission event envelopes.
  * System verifier checks that the platform's sandbox, or its package prerequisite, is available (Linux: `bwrap`).

* **Phase 1 (Script Skills):**
  * Track 1 deterministic skills load from `<deploy_dir>/skills/`.
  * Companion executes media and system commands via tool calls inside the platform's sandbox (Linux: Bubblewrap).
  * Sandboxed runs share the resource limits of §4.2: over the memory cap they are throttled, then the user is asked, and refusal stops the run.
  * State-changing endpoints are authenticated.
  * Permission decisions persist in SQLite; `DELETE /api/skills/{id}/permissions` clears cache cleanly.
  * No run has network access without an approval.
  * A missing sandbox raises a descriptive diagnostic failure directing the user to install it (Linux: `bwrap`), and nothing runs.

* **Phase 2 (Skill Selection & Agents):**
  * Keyword index, `find_skill`/`use_skill` and routing-model disambiguation; the body loads only into the agent that runs the task; the companion clears plans before execution.
  * recall@5 on the 227-skill community corpus measured and recorded before any embedding work.
  * Inference Capacity Governor enforces slot reservations via `acquire` / `release` (built; called by companion turns and agents).
  * Priority 0 VIP Companion turns preempt immediately without blocking on background tasks.
  * Background Priority 2 sub-agent requests wait when `interaction_state == "active"` or `status_update == "speaking"`.
  * Dedicated Task Mode activates when slots $= 1$, triggers canned ambient gesture on user interaction attempt, and cancels cleanly on `Escape` key.
  * Task cancellation triggers both `asyncio.Task.cancel()` on pending HTTP LLM loops and termination of subprocess children, forced if they do not stop (Linux: `SIGTERM`/`SIGKILL`).

* **Phase 3 (Full Hierarchical Orchestration):**
  * Lead planner invokes `propose_work_plan`, receiving `plan_id` and registered DAG execution graph.
  * Supervisor schedules tasks based on dependency graph and ICG slot capacity.
  * WebSocket emits `agent_task_progress` with `plan_id`, and overlay visualizes progress.

---

## 9. Amendment 2026-10-26: Open Standard & Prior Art

**Why the change.** The original §4 specified a bespoke `skill.toml`. Skills are now an open standard with a large community catalog (Anthropic's reference skills, Hermes Agent, and others). A private format would cut the companion off from all of it for no gain, since the standard's `metadata` map carries everything we needed.

**What running the importer on real skills found:** run against the Hermes Agent and Anthropic skill repositories, the importer found 231 skills and installed 227 (141 `imported`, 86 `flagged`). Four were refused: two as suspected prompt injection, one with an underscore in its name, one with a description over 1024 characters (since 2026-12-02 a description of up to 8192 characters is accepted with a warning: invisible characters are removed from it, the whole text is scanned, and only the standard's first 1024 characters can reach the search index and only its first sentence the model). The scan as inherited from [OpenJarvis](https://openjarvis.stanford.edu/) refused 38 of the 231, almost all false positives on tool documentation, so its command-shaped patterns were downgraded (see `brain/skills/safety.py`).

**What is not decided here.** Most community skills assume an agent with shell, file and web tools and use Claude Code's tool names (`Bash`, `Read`, `Write`...). Running them needs the Phase 2 runtime, a tool-name translation layer onto our own tools, and the sandbox. The OpenJarvis `ToolTranslator` table is the reference starting point for that mapping. MCP is the other source of tools: [ADR_MCP_INTEGRATION.md](ADR_MCP_INTEGRATION.md).

**Attribution.** Parts of the importer, scanner and parser are adapted from [OpenJarvis](https://openjarvis.stanford.edu/) (Apache-2.0, Copyright 2025 The OpenJarvis Authors); see [`NOTICE`](../NOTICE) and the header of each file.


#### First run against a real model (2026-12-02, scratch brain)

A scratch brain (own ports, storage and D-Bus name, the live model server, one test skill) ran a real task end to end: the companion started it, the agent planned, loaded the skill, asked permission, ran the command and the companion spoke the result. Two bugs the scripted tests could not show were found and fixed: the first model request held no user message (the chat template refused it), and a command that failed on a path the sandbox hides gave the agent no clue why, so it hunted for the file instead of asking to `read` it (the failure now says so). A directory that is itself a skill also crashed the importer; fixed.


#### Plans, as built so far (2026-12-02)

A solo agent that finds a job to be several jobs calls `propose_work_plan` after its own plan. The proposal is checked and cleared (`proposal.py`), stored, and the planner's turn ends; the planner's row stays `running` while its plan runs (so it shows in the Tasks panel with a clock, and Stop on it stops the whole plan). `PlanRunner` starts each task when everything it depends on has completed, through the ordinary manager (places, slots, queue); a task whose dependency failed or was cancelled is cancelled with "a task it needed did not finish"; the plan ends `completed`, `failed` or `cancelled`, `plan_timeout_s` bounds the whole plan, and a plan running when the daemon stops is marked failed at the next start. Each task of a plan runs as a `worker` (it cannot plan); a `script` task runs its one command through the skill runtime with no model call. The companion speaks once, when the plan ends, using the planner's task, and not for each task. `task_status` and `cancel_task` take a plan id or its planner's task id; a plan's progress (finished tasks over total) is sent for its planner's task; at `normal` oversight the companion says a word after every third finished task and at `high` after each (never for the last: the end says it), at `low` only at the end; before a plan starts the companion says how long it expects it to take when the longest chain of model-driven tasks is over `notify_over_s`; the plan's oversight is stored with it. The admin page has a Plans area with the graph and a Stop plan button.

**Past replies carry their actions (2026-12-02).** The conversation shown to the model used to give every earlier reply as `{"say": …, "do": []}`, so after a few turns the model copied that and promised work ("On it!") without calling `start_task`. Each assistant turn now stores the actions it ran (`reply_actions`, SPEC_BRAIN) and the history shows them.

**Hub adapter (ClawHub), built.** `brain/skills/hub_clawhub.py` is the first hub source: search and browse through ClawHub's public read API, download a skill as a ZIP from the fixed host `clawhub.ai`, unpack it defensively (no path outside the folder, no links, 500 files, 30 MiB), then the same preview, scan, README window and disabled install as a git source. Skills install under `clawhub/` with `clawhub:<version>` as their provenance and the skill's ClawHub page as origin. A skill ClawHub keeps on GitHub is refused with a pointer to its repository address; a listing from another hub (skills.sh) is shown but not importable. ClawHub's own verdict is shown, not trusted. `openclaw/skills` on GitHub, which OpenJarvis points at, no longer exists publicly. Not built: updates, other hubs, translation of another agent's tool names.

**Updates, built.** `brain/skills/updates.py` reads each installed skill's `.source` and asks its source: ClawHub by version, a git repository by `git ls-remote` and, only when the repository moved, one shallow clone to compare the skill's own files (so a busy repository does not report every skill as changed). `SkillImporter.preview_update` fetches the chosen ones and the usual scan and detail window show them with what changed; installing replaces the copy through the importer (`force`), keeps `scripts/` only if it had been installed, keeps enabled/pinned (state is stored apart from the files), refuses a new version whose instructions look like prompt injection unless accepted, and switches the skill off when it now asks for more (new dangerous tools, or newly flagged). A skill whose name changed upstream is not updated in place. Not built: automatic or scheduled checks, rollback to the previous copy.

**Skill settings, built.** `brain/skills/needs.py` lists the variables a skill reads: the ones it declares (our `deskmate.env`, OpenClaw's `requires.env`/`primaryEnv`), then names that look like settings (`*_API_KEY`, `*_URL`, `*_TOKEN`...) found in its files and, noted at install in `.source` as `env_hints`, in its repository's README. Found names are suggestions, never required. `brain/skills/skill_env.py` keeps the values in `<deploy_dir>/skill_env.json` (0600), written from the Skills page; names that change how a program starts or connects are refused. `SkillRuntime.run` adds only that skill's values to its sandbox environment, which still starts from nothing; the audit log records names, never values. Not built: values for a skill's setup that is not a variable (a program to install, a login), and a `needs setup` badge.
