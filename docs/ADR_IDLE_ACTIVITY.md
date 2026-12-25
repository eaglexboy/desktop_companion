# Architecture Decision Record: Idle Activity

* **Status:** Accepted and built (2026-12-25).
* **Related:** [ADR_SKILLS_AND_AGENT_ORCHESTRATION.md](ADR_SKILLS_AND_AGENT_ORCHESTRATION.md)

## 1. Context

While nobody is using the computer the companion does nothing. The user wants it to be able to do whatever it likes in that time, using skills, without that becoming a way to get access nobody approved, to spend money unseen, or to startle the user.

## 2. Decision

`[idle] enabled` (off by default) lets the daemon start **one ordinary agent task** at a time whose goal is "do whatever you would like", flavoured with the personality's mood and traits, and what it did and was refused lately. Everything the agent runtime already enforces still applies: only **enabled** skills are offered, the sandbox and permission broker run as always, and the Inference Capacity Governor runs it at `BACKGROUND` priority, so the companion's own turns come first.

Differences from a task the user asks for (`brain/idle/`):

1. **Nobody is asked anything.** `ApprovalDesk.ask` consults a context-variable gate (`brain/idle/gate.py`) set for that one task. Access the user already gave ("Always allow") passes as usual, before any question. For a question that would have been shown:
   * access an *idle approval* covers (same skill files, same item, a folder covers what is inside) is allowed once;
   * anything else is **refused and written to the wish list** (`idle_wishes`);
   * questions that are not about a skill's access (plans, steps, memory) are refused without a wish, and a skill that is flagged and not reviewed gets no wish, as it could not be "always allowed" either.
2. **The user approves wishes, in the Admin app (Skills, "On its own"), for next time.** An approval is a separate, idle-only grant: it is not an "always allow" for the user's own requests, it lapses when the skill's files change, and the model cannot give it. Dismissed wishes stay dismissed.
3. **It stays quiet.** No progress or completion is broadcast, nothing is spoken, it is left out of the job count, `state_line` and the "busy" animation, and it may not propose plans. Its outcome goes only to a private log (`idle_thoughts`, shown in the Admin app; `[idle] monologue`). It does not move the avatar: nobody would see it.
4. **It stops the moment the user is back**: chat or voice input, interaction mode, or presence turning active (`AppState.note_activity` cancels idle tasks), and each check re-tests this.
5. **Budgets.** Tokens are counted per backend kind over a rolling 24 hours (planner-free: the task's own usage). `cloud_token_budget_per_day` defaults to 20 000 (0 = none allowed); `local_token_budget_per_day` defaults to unlimited. A run is capped to what is left, and not started with under 3 000 left. With `backend = "auto"` a spent cloud budget falls back to the local model. `backend` defaults to `"local"`, so nothing leaves the machine unless the user says so. A cooldown (`cooldown_s`) and `max_runs_per_day` space the runs.

## 3. Consequences

* A skill that needs no access beyond its sandbox runs without any approval, as for any task; access is where the gate bites.
* The first idle runs mostly produce wishes; usefulness grows as the user approves them.
* The idle goal is limited to the task goal length (1000 characters); the personality, recent outcomes and recent refusals are clipped to fit.
