// @ts-check
// Skills tab, "Tasks": what the companion's helpers are working on, and stopping one. The only write
// is the cancel (status_page/app.py, /api/agent-tasks); tasks are started by talking to the companion.
import { getJson, write } from "./api.js";
import { delegate, el } from "./dom.js";
import { esc } from "./util.js";
import { on } from "./bus.js";

const BASE = "/api/agent-tasks";
const REFRESH_MS = 3_000;

/**
 * @typedef {{
 *   task_id: string,
 *   status: string,
 *   goal: string,
 *   turns: string,
 *   tokens: string,
 *   created_at: number,
 *   summary: string,
 *   error: string,
 *   provider: string | null,
 *   started_at: number | null,
 *   finished_at: number | null,
 *   elapsed_s: number | null,
 *   timeout_s: number,
 *   eta_s: number | null,
 *   oversight: {
 *     level?: string,
 *   },
 * }} Task
 * @typedef {{
 *   ts: number,
 *   step: number,
 *   action: string,
 *   input: string | null,
 *   output: string | null,
 * }} LogLine
 * @typedef {{
 *   dialogue_active: boolean,
 *   dedicated: boolean,
 *   backends: Record<string, {
 *     slots: number,
 *     agent_slots: number,
 *     agents_running: number,
 *     agents_waiting: number,
 *     on_loan: number,
 *     paused_for_s: number,
 *   }>,
 * }} Capacity
 */

/** @type {Array<Task>} */
let tasks = [];
/** The task shown in the modal, by id, and the full task and log last fetched for it. */
let openTask = "";
/** @type {{ task: Task, log: Array<LogLine> } | null} */
let detail = null;
/** The last HTML put in the modal, so an unchanged refresh leaves it (and its scroll positions) alone. */
let shownHtml = "";
const GOAL_CHARS = 140;

/** @param {string} text @param {number} n */
const short = (text, n) =>
  text.length > n ? text.slice(0, n).trimEnd() + "…" : text;
/** When the list was fetched, so the clocks can keep counting between refreshes. */
let fetchedAt = Date.now();
/** @type {ReturnType<typeof setInterval> | null} */
let tick = null;

/** @param {number} seconds */
function clock(seconds) {
  const s = Math.max(0, Math.round(seconds));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const pad = (/** @type {number} */ n) => String(n).padStart(2, "0");
  return h ? `${h}:${pad(m)}:${pad(s % 60)}` : `${m}:${pad(s % 60)}`;
}

/** @param {Task} t @returns {string} */
function timing(t) {
  if (t.elapsed_s === null) return "waiting for a place";
  const live = t.status === "running";
  const since = live ? (Date.now() - fetchedAt) / 1_000 : 0;
  const ran = t.elapsed_s + since;
  let text = `<span data-clock="${esc(t.task_id)}">${clock(ran)}</span>`;
  if (live) {
    text += ` of at most ${clock(t.timeout_s)}`;
    if (t.eta_s !== null) {
      const left = t.eta_s - since;
      text +=
        left > 0
          ? `<br>about ${clock(left)} left`
          : "<br>taking longer than usual";
    } else {
      text += "<br>no estimate yet";
    }
  }
  return text;
}

/** @param {Array<LogLine>} lines */
function logView(lines) {
  if (!lines.length) return '<div class="empty">Nothing logged yet.</div>';
  return (
    '<pre class="task-log">' +
    lines
      .map(
        (l) =>
          `${esc(new Date(l.ts * 1_000).toLocaleTimeString())}  #${l.step} ${esc(l.action)}\n` +
          (l.input ? `  > ${esc(l.input)}\n` : "") +
          (l.output ? `  < ${esc(l.output)}\n` : ""),
      )
      .join("") +
    "</pre>"
  );
}
/** @type {ReturnType<typeof setInterval> | null} */
let timer = null;

/** @param {Capacity} c */
function capacityLine(c) {
  const parts = Object.entries(c.backends).map(([name, b]) => {
    const bits = [`${b.agents_running} running`];
    if (b.on_loan) bits.push("using the companion's slot");
    if (b.agents_waiting) bits.push(`${b.agents_waiting} waiting`);
    if (b.paused_for_s) bits.push(`paused ${b.paused_for_s} s by the provider`);
    return `${esc(name)}: ${bits.join(", ")}`;
  });
  const why = c.dedicated
    ? " The companion is dedicated to a task."
    : c.dialogue_active
      ? " Background work waits while you talk to the companion."
      : "";
  return parts.join(" · ") + why;
}

/** @param {string} id */
async function fetchLog(id) {
  const data = /** @type {Task & { log: Array<LogLine> }} */ (
    await getJson(`${BASE}/${encodeURIComponent(id)}`)
  );
  detail = { task: data, log: data.log };
}

/** @param {string} title @param {string} text */
const block = (title, text) =>
  `<h3>${esc(title)}</h3><pre class="task-text">${esc(text)}</pre>`;

/** Fills the modal. Skipped when nothing changed; otherwise the log keeps where the reader had scrolled to. */
function showDetail() {
  if (!detail || detail.task.task_id !== openTask) return;
  const { task, log } = detail;
  el("taskDetailTitle").textContent = `${task.task_id} · ${task.status}`;
  const html =
    block("Input", task.goal) +
    block("Output", task.error || task.summary || "Nothing yet.") +
    `<h3>Log</h3>${logView(log)}`;
  if (html === shownHtml) return;
  const body = el("taskDetailBody");
  const logBox = body.querySelector(".task-log");
  const top = logBox ? logBox.scrollTop : 0;
  const atEnd = logBox
    ? logBox.scrollHeight - logBox.clientHeight - logBox.scrollTop < 4
    : false;
  body.innerHTML = html;
  shownHtml = html;
  const fresh = body.querySelector(".task-log");
  if (fresh) fresh.scrollTop = atEnd && top > 0 ? fresh.scrollHeight : top;
}

/** @param {Task} t */
function row(t) {
  const running = t.status === "running" || t.status === "pending";
  const outcome = t.error || t.summary;
  const level = t.oversight?.level
    ? ` · ${esc(t.oversight.level)} oversight`
    : "";
  return `<tr>
    <td><b>${esc(t.task_id)}</b><br><span class="muted">${esc(
      new Date(t.created_at * 1_000).toLocaleTimeString(),
    )}</span></td>
    <td><span class="dot ${t.status === "completed" ? "ok" : running ? "warn" : "bad"}" style="display:inline-block"></span> ${esc(t.status)}</td>
    <td title="${esc(t.goal)}">${esc(short(t.goal, GOAL_CHARS))}${outcome ? `<br><span class="muted">${esc(short(outcome, GOAL_CHARS))}</span>` : ""}</td>
    <td class="muted">${timing(t)}</td>
    <td class="muted">turns ${esc(t.turns)}<br>tokens ${esc(t.tokens)}${level}</td>
    <td><button type="button" data-log="${esc(t.task_id)}">View</button>
    ${running ? `<button type="button" data-cancel="${esc(t.task_id)}">Stop</button>` : ""}</td></tr>`;
}

async function load() {
  try {
    const data =
      /** @type {{ enabled: boolean, queued?: number, tasks: Array<Task>, capacity: Capacity }} */ (
        await getJson(BASE)
      );
    tasks = data.tasks;
    fetchedAt = Date.now();
    if (openTask && el("taskDetail", HTMLDialogElement).open) {
      if (tasks.some((x) => x.task_id === openTask)) {
        await fetchLog(openTask).catch(() => {});
        showDetail();
      }
    }
    el("tasksNote").textContent = data.enabled
      ? capacityLine(data.capacity) +
        (data.queued ? ` ${data.queued} waiting for a place.` : "")
      : "Tasks are turned off ([agents] enabled = false).";
    el("tasksTable").innerHTML = tasks.length
      ? '<table class="t"><tr><th>task</th><th>state</th><th>goal</th><th>time</th><th>budget</th><th></th></tr>' +
        tasks.map(row).join("") +
        "</table>"
      : '<div class="empty">No tasks yet. Ask the companion to do something with your skills.</div>';
  } catch {
    el("tasksTable").innerHTML =
      '<div class="empty">Could not load the tasks.</div>';
  }
}

/** Keeps the run clocks of the running tasks counting between refreshes. */
function render() {
  const table = el("tasksTable");
  for (const span of table.querySelectorAll("[data-clock]")) {
    const t = tasks.find((x) => x.task_id === span.getAttribute("data-clock"));
    if (t && t.elapsed_s !== null && t.status === "running")
      span.textContent = clock(t.elapsed_s + (Date.now() - fetchedAt) / 1_000);
  }
}

export function initTasks() {
  delegate(el("tasksTable"), "click", "[data-log]", async (button) => {
    const id = button.dataset.log ?? "";
    openTask = id;
    detail = null;
    shownHtml = "";
    el("taskDetailTitle").textContent = id;
    el("taskDetailBody").innerHTML = '<div class="empty">Loading…</div>';
    el("taskDetail", HTMLDialogElement).showModal();
    try {
      await fetchLog(id);
      showDetail();
    } catch {
      el("taskDetailBody").innerHTML =
        '<div class="empty">Could not load that task.</div>';
    }
  });
  const dialog = el("taskDetail", HTMLDialogElement);
  el("taskDetailClose").addEventListener("click", () => dialog.close());
  dialog.addEventListener("click", (event) => {
    if (event.target === dialog) dialog.close();
  });
  dialog.addEventListener("close", () => {
    openTask = "";
  });
  delegate(el("tasksTable"), "click", "[data-cancel]", async (button) => {
    try {
      await write(
        "POST",
        `${BASE}/${encodeURIComponent(button.dataset.cancel ?? "")}/cancel`,
      );
    } catch (error) {
      el("tasksNote").textContent =
        error instanceof Error ? error.message : String(error);
      return;
    }
    await load();
  });
  on("tab", (/** @type {string} */ name) => {
    if (timer) clearInterval(timer);
    if (tick) clearInterval(tick);
    timer = tick = null;
    if (name === "skills") {
      load();
      timer = setInterval(load, REFRESH_MS);
      tick = setInterval(render, 1_000);
    }
  });
}
