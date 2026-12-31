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
3. **It stays quiet** (the one exception is asking the user for an approval, section 3). No progress or completion is broadcast, nothing is spoken, it is left out of the job count, `state_line` and the "busy" animation, and it may not propose plans. Its outcome goes only to a private log (`idle_thoughts`, shown in the Admin app; `[idle] monologue`). It does not move the avatar: nobody would see it.
4. **It stops the moment the user is back**: chat or voice input, interaction mode, or presence turning active (`AppState.note_activity` cancels idle tasks), and each check re-tests this.
5. **Budgets.** Tokens are counted per backend kind over a rolling 24 hours (planner-free: the task's own usage). `cloud_token_budget_per_day` defaults to 20 000 (0 = none allowed); `local_token_budget_per_day` defaults to unlimited. A run is capped to what is left, and not started with under 3 000 left. With `backend = "auto"` a spent cloud budget falls back to the local model. `backend` defaults to `"local"`, so nothing leaves the machine unless the user says so. A cooldown (`cooldown_s`) and `max_runs_per_day` space the runs.

## 3. Asking the user (amended 2026-12-29)

Its thoughts stay private, but it may speak when it needs the user's input. When a wish is pending, the user is at the computer (the desktop is active, or presence is unknown) and has not talked to the companion for `min_idle_s`, nothing is running, and the limits allow, it asks the user to approve that skill for idle use. The user sees a normal permission prompt (Approve is "Always allow", but it records only the idle-only approval of section 2.2; Deny is "not now") and, unless `ask_aloud` is off, hears one line such as "Excuse me, sir. Can you approve the pdf-tools skill as part of my idle skills list?".

* **When:** at most `ask_max_per_day` questions a day, `ask_cooldown_s` apart; a skill the user declined is not asked about again for `ask_reask_s`; an unanswered question is withdrawn after `ask_timeout_s` and counts toward the daily limit only. It never asks while a task is running, and not when the user is away or locked.
* **Who it calls:** a name found in the user's (global) memory notes, pinned notes first; else "sir" or "ma'am" from the gender noted for the user; else nothing.
* **Wording:** by the local model, only while `local_token_budget_per_day` is unset (so it costs nothing), and only from the skill's name, never its description. A reply that does not name the skill, is long, or holds links is replaced by the fixed line. What is being asked for is always listed on screen from the permission system's own text, whatever the model said.
* **Answers:** only by click or typed text, as for every permission question; nothing said aloud approves anything.

The brain announces what it does on the event stream (`idle.started`, `idle.ended`, `idle.stopped`, `idle.wished`, `idle.asking`, `idle.decided`). The Admin app listens at all times, so it knows a run is going even if the Skills tab is not open; while something is going on and the tab is shown, the "On its own" section refreshes every 5 seconds, and it stops when the end comes in or the tab is left. Opening the tab always loads it once and asks the brain what is running.

## 3.1 Seeing what it thought (amended 2026-12-29)

With `[idle] think = true` (the default), a run on the **local** model is asked to think whatever `[llm.local] reasoning` says, and with `think_token_limit` unset the request carries no `max_tokens` at all, so nothing is cut short: the model's own context is the limit, and `[idle] request_timeout_s` (30 minutes) replaces the agents' usual request timeout for it. Each request's thinking is kept whole, with its line breaks, in `idle_thoughts` tied to the run's task id (`monologue = true`), next to the task's own step log. The Admin app's "On its own" section lists the runs; **View** shows the thinking and the steps in time order, and refreshes while the run goes on. The thinking still also goes to the Thinking tab as before.

* A cloud model is never given an uncapped request, and is not asked to think this way: the setting applies to the local model only.
* The thinking of a request appears when that request ends (the server is not streamed), so a long request shows nothing until it is done.
* Thinking is private and large; the log keeps the newest 300 requests' thinking and 300 short notes.

## 3.2 Flagged skills, and its own folder (amended 2026-12-30)

**A flagged skill is listed, not hidden.** When the safety check found something in a skill and the user has not reviewed its files, the skill gets no standing approval, so the refused request is still put on the wish list, marked "review its files first". It has no Approve button (the brain answers 409 if asked), and the companion does not ask about it aloud. Once the user has reviewed the skill, its next refusal is an ordinary wish.

**Its own folder.** `[idle] home_dir` (default `companion_home` in the workspace, `home_max_mb = 200`) is given only to runs the companion started on its own, and its commands see it at `/home/companion`, readable and writable without asking. It is where files it wants to keep live (a task's `/tmp/task` is emptied when the task ends). The Admin app lists and shows them ("What it kept"). When it is full it is simply not shown to commands, and the model is told.

**Writing is the brain's doing, running needs approval.** The companion keeps a file with a `save` action (path inside its folder, text up to 100 000 characters, optionally appended): the brain itself writes it, only as a plain file inside the folder, never through a link, never executable, and not past the size limit. No sandbox is involved and nothing is asked.

* **No code on the command line.** A command that gives an interpreter its program as text (`python3 -c`, `bash -c`, `node -e`, `perl -e`, an awk program, however wrapped in `env`, `timeout` ...) is refused for a run on its own. That closes the way of writing and running code in one step. Programs that are already there (`curl`, a skill's own commands) run as usual.
* **A file it wrote is run only once approved.** A command that would run one (the program itself, a script given to an interpreter, a path a shell is told to run or `source`) is refused unless the user approved that very file. The refusal puts a wish on the list, `Run the file it wrote: <path>`, tied to the file's SHA-256, with a **Read it** button; approving covers that content only, and an edited file needs approving again. A file in `/tmp/task` can never be approved, since it is gone when the task ends.
* This reads the command as it will be started; it is not the sandbox, which stays what limits harm. A program that is already there may still run code it is given in some other way (a program that evaluates a file or a URL); the sandbox and the skill's approved access are what bound that.

## 3.3 Skills it would like to have (amended 2026-12-30)

When it wants to do something and no installed skill fits, it may look the public skill hub (ClawHub) up with a `suggest_skill` action, only in a run it started on its own (`[idle] suggest_skills`, on by default). A search sends only its search words and leaves out the hub's "suspicious" skills. It can then leave a link to one skill for the user, with a sentence of why.

* **The link is the brain's.** Only a skill the search listed in that very run can be suggested, and the address is built from the hub's owner and name, never written by the model. At most 3 a run and 10 a day; one already listed (even dismissed) is not suggested again.
* **Nothing is installed.** It cannot download, import, enable or run it. The Admin app (Skills, "On its own", "Skills it would like to have") shows the name, why, and a link to the hub's page; the user reads it, imports it as any other skill if they want it (it then goes through the usual safety checks and is used from the next run), or dismisses it.
* Stored in `idle_suggestions`; announced on the event stream as `idle.suggested`.

## 4. Consequences

* The first idle runs mostly produce wishes; with questions on, the user can approve them as they appear instead of visiting the Admin app.
* Languages other than English and Spanish use the English question until their locale file has the `idle.*` and `ask.idle.*` lines.
* A skill that needs no access beyond its sandbox runs without any approval, as for any task; access is where the gate bites.
* The first idle runs mostly produce wishes; usefulness grows as the user approves them.
* The idle goal is limited to the task goal length (1000 characters); the personality, recent outcomes and recent refusals are clipped to fit.
