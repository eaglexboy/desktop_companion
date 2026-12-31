// @ts-check
// Skills tab, "On its own": what the companion asked for while alone and was refused, and approving
// it for idle use (not for your own requests), dismissing it, or stopping what it is doing now.
// (status_page/app.py, /api/idle)
import { getJson, write } from "./api.js";
import { delegate, el } from "./dom.js";
import { esc } from "./util.js";
import { on } from "./bus.js";

/**
 * @typedef {{
 *   id: number,
 *   skill_id: string,
 *   tool_name: string,
 *   target: string,
 *   description: string,
 *   status: string,
 *   count: number,
 *   reason: string,
 *   last_seen: number,
 *   flagged: boolean,
 * }} Wish
 *
 * @typedef {{
 *   id: number,
 *   ref: string,
 *   name: string,
 *   summary: string,
 *   url: string,
 *   why: string,
 *   status: string,
 *   ts: number,
 * }} Suggestion
 *
 * @typedef {{
 *   used: number,
 *   limit: number | null,
 *   left: number | null,
 * }} Budget
 *
 * @typedef {{
 *   task_id: string,
 *   started_at: number,
 *   kind: string,
 *   status: string,
 *   summary: string,
 *   error: string,
 *   turns: number,
 *   tokens: number,
 * }} Run
 *
 * @typedef {{
 *   ts: number,
 *   kind: string,
 *   text: string,
 * }} Thought
 *
 * @typedef {{
 *   ts: number,
 *   step: number,
 *   action: string,
 *   input: string,
 *   output: string,
 * }} LogLine
 *
 * @typedef {{
 *   enabled: boolean,
 *   backend: string,
 *   budget: {
 *     local: Budget,
 *     cloud: Budget,
 *   },
 *   running: Array<string>,
 *   wishes: Array<Wish>,
 *   suggestions: Array<Suggestion>,
 *   runs: Array<Run>,
 *   thoughts: Array<Thought>,
 * }} Idle
 *
 * @typedef {{
 *   path: string,
 *   size: number,
 *   modified: number,
 * }} HomeFile
 *
 * @typedef {{
 *   folder: string,
 *   files: Array<HomeFile>,
 * }} Home
 *
 * @typedef {{
 *   path: string,
 *   text: string,
 *   cut: boolean,
 * }} FileText
 *
 * @typedef {{
 *   run: Run,
 *   prompt: string,
 *   thoughts: Array<Thought>,
 *   log: Array<LogLine>,
 *   files: Array<HomeFile>,
 *   wishes: Array<Wish>,
 *   suggestions: Array<Suggestion>,
 * }} RunDetail
 */

/** @type {Array<Wish>} */
let wishes = [];
/** @type {Array<Suggestion>} */
let suggestions = [];
/** @type {Array<HomeFile>} */
let files = [];
/** The file being read, by its path in the folder. */
let openFile = "";
/** @type {Array<Run>} */
let runs = [];
/** The run being read, by its task id; it is fetched again on every refresh, so a run in progress fills in. */
let openRun = "";
/** The last HTML put in the run's modal: an unchanged refresh leaves it, and where the reader scrolled, alone. */
let shownRun = "";
/** A file of the open run being read: its path and text. */
let runFile = { path: "", text: "" };

// Live updates: the brain says when something starts and ends (events "idle.*" on the stream). The
// module hears them whether or not the Skills tab is open; while something is going on and the tab is
// shown, the section refreshes every few seconds, and it stops when the end comes in or the tab is left.
const REFRESH_MS = 5_000;
let working = false; // something started and no end has come in
let shown = false; // the Skills tab is the one on screen
let loading = false;
let again = false; // something came in while a load was under way: look once more
/** @type {ReturnType<typeof setInterval> | null} */
let timer = null;

function follow() {
  const wanted = working && shown;
  if (wanted && timer === null) timer = setInterval(load, REFRESH_MS);
  if (!wanted && timer !== null) {
    clearInterval(timer);
    timer = null;
  }
}

/** @param {Budget} b */
const spent = (b) =>
  `${b.used.toLocaleString()} of ${b.limit === null ? "no limit" : b.limit.toLocaleString()}`;

/** @param {Idle} data */
function render(data) {
  wishes = data.wishes;
  working = data.running.length > 0; // what the brain says now settles what the events suggested
  el("idleStop").hidden = !working;
  el("idleBudget").textContent =
    (working ? "Working on something now. " : "") +
    (data.enabled ? "On" : "Off") +
    `. Model: ${data.backend}. Tokens in the last 24 hours: local ${spent(data.budget.local)}, cloud ${spent(data.budget.cloud)}.`;
  const shown = wishes.filter((w) => w.status !== "dismissed");
  if (!shown.length) {
    el("idleWishes").innerHTML =
      '<div class="empty">Nothing is waiting for your approval.</div>';
  } else {
    const row = (/** @type {Wish} */ w) => {
      const index = wishes.indexOf(w);
      const approved = w.status === "approved";
      return `<tr>
        <td><b>${esc(w.skill_id)}</b></td>
        <td>${esc(w.description)}${
          w.tool_name === "run_file"
            ? ` <button type="button" data-file="${esc(w.target)}">Read it</button>`
            : ""
        }${
          w.flagged
            ? `<br><span class="muted">The safety check found something in this skill. Read its files, then on the computer run: python -m brain.skills.manage vet ${esc(w.skill_id)} (it asks you to type the skill's name). After that it can ask again.</span>`
            : ""
        }<br><span class="muted">${esc(w.reason)}</span></td>
        <td class="muted">${w.count}×, ${esc(new Date(w.last_seen * 1_000).toLocaleString())}</td>
        <td>${approved ? "approved for idle use" : w.flagged ? "review its files first" : "waiting"}</td>
        <td>${
          approved
            ? `<button type="button" data-idle="${index}" data-decision="pending">Take back</button>`
            : `${
                w.flagged
                  ? ""
                  : `<button type="button" data-idle="${index}" data-decision="approved">Approve for idle use</button> `
              }<button type="button" data-idle="${index}" data-decision="dismissed">Dismiss</button>`
        }</td></tr>`;
    };
    el("idleWishes").innerHTML =
      '<table class="t"><tr><th>skill</th><th>wanted to</th><th>asked</th><th>state</th><th></th></tr>' +
      shown.map(row).join("") +
      "</table>";
  }
  suggestions = data.suggestions || [];
  renderSuggestions();
  runs = data.runs;
  renderRuns();
  el("idleThoughts").innerHTML = data.thoughts.length
    ? data.thoughts
        .map(
          (t) =>
            `<div>${esc(new Date(t.ts * 1_000).toLocaleString())}: ${esc(t.text)}</div>`,
        )
        .join("")
    : "Nothing yet.";
}

function renderSuggestions() {
  const shown = suggestions.filter(
    (s) => s.status !== "dismissed" && s.url.startsWith("https://clawhub.ai/"),
  );
  el("idleSuggestions").innerHTML = shown.length
    ? '<table class="t"><tr><th>skill</th><th>why</th><th>suggested</th><th></th></tr>' +
      shown
        .map(
          (s) => `<tr>
        <td><b>${esc(s.name)}</b><br><a href="${esc(s.url)}" target="_blank" rel="noopener noreferrer">${esc(s.ref)}</a></td>
        <td>${esc(s.why)}<br><span class="muted">${esc(s.summary)}</span></td>
        <td class="muted">${esc(new Date(s.ts * 1_000).toLocaleString())}</td>
        <td><button type="button" data-suggestion="${s.id}">Dismiss</button></td></tr>`,
        )
        .join("") +
      "</table>"
    : '<div class="empty">No suggestions.</div>';
}

function renderRuns() {
  if (!runs.length) {
    el("idleRuns").innerHTML = '<div class="empty">It has not run yet.</div>';
    return;
  }
  const row = (/** @type {Run} */ r, /** @type {number} */ i) => `<tr>
    <td class="muted">${esc(new Date(r.started_at * 1_000).toLocaleString())}</td>
    <td>${esc(r.status || "starting")}${r.status === "running" ? " …" : ""}<br><span class="muted">${esc(r.kind)}${r.tokens ? ` · ${r.tokens.toLocaleString()} tokens` : ""}</span></td>
    <td>${esc((r.summary || r.error || "").slice(0, 200))}</td>
    <td>${r.task_id ? `<button type="button" data-run="${i}">View</button>` : ""}</td></tr>`;
  el("idleRuns").innerHTML =
    '<table class="t"><tr><th>started</th><th>state</th><th>how it ended</th><th></th></tr>' +
    runs.map(row).join("") +
    "</table>";
}

/** @param {RunDetail} d */
function runHtml(d) {
  /** @type {Array<{ ts: number, html: string }>} */
  const items = d.thoughts.map((t) => ({
    ts: t.ts,
    html:
      t.kind === "thinking"
        ? `<details open><summary><b>Thinking</b> <span class="muted">${esc(new Date(t.ts * 1_000).toLocaleTimeString())}</span></summary><pre style="white-space:pre-wrap">${esc(t.text)}</pre></details>`
        : `<div><b>${esc(t.kind)}</b> <span class="muted">${esc(new Date(t.ts * 1_000).toLocaleTimeString())}</span><br>${esc(t.text)}</div>`,
  }));
  for (const l of d.log)
    items.push({
      ts: l.ts,
      html: `<div><b>#${l.step} ${esc(l.action)}</b> <span class="muted">${esc(new Date(l.ts * 1_000).toLocaleTimeString())}</span><pre style="white-space:pre-wrap">${l.input ? `> ${esc(l.input)}\n` : ""}${l.output ? `< ${esc(l.output)}` : ""}</pre></div>`,
    });
  items.sort((a, b) => a.ts - b.ts);
  const sent = d.prompt
    ? `<details><summary><b>Sent to the model at the start</b></summary><pre style="white-space:pre-wrap">${esc(d.prompt)}</pre></details>`
    : "";
  const made = d.files.length
    ? `<h3>Files created or updated</h3><table class="t"><tr><th>file</th><th>size</th><th>changed</th><th></th></tr>${d.files
        .map(
          (f) =>
            `<tr><td>${esc(f.path)}</td><td class="muted">${f.size.toLocaleString()} bytes</td><td class="muted">${esc(new Date(f.modified * 1_000).toLocaleString())}</td><td><button type="button" data-run-file="${esc(f.path)}">${runFile.path === f.path ? "Hide" : "Read"}</button></td></tr>`,
        )
        .join("")}</table>`
    : '<h3>Files created or updated</h3><div class="empty">No files.</div>';
  const asked = d.wishes.length
    ? `<h3>Asked for approval in this run</h3><table class="t"><tr><th>skill</th><th>wanted to</th><th>state</th><th></th></tr>${d.wishes
        .map((w) => {
          const approved = w.status === "approved";
          const decide = (
            /** @type {string} */ decision,
            /** @type {string} */ label,
          ) =>
            `<button type="button" data-wish="${w.id}" data-decision="${decision}">${label}</button> `;
          return `<tr><td><b>${esc(w.skill_id)}</b></td><td>${esc(w.description)}${
            w.tool_name === "run_file"
              ? ` <button type="button" data-run-file="${esc(w.target)}">${runFile.path === w.target ? "Hide" : "Read it"}</button>`
              : ""
          }${
            w.flagged
              ? '<br><span class="muted">The safety check found something in this skill: review its files first.</span>'
              : ""
          }</td><td>${esc(approved ? "approved for idle use" : w.status === "dismissed" ? "dismissed" : w.flagged ? "review its files first" : "waiting")}</td><td>${
            approved
              ? decide("pending", "Take back")
              : (w.flagged || w.status === "dismissed"
                  ? ""
                  : decide("approved", "Approve for idle use")) +
                (w.status === "dismissed"
                  ? decide("pending", "Ask again")
                  : decide("dismissed", "Dismiss"))
          }</td></tr>`;
        })
        .join("")}</table>`
    : '<h3>Asked for approval in this run</h3><div class="empty">Nothing.</div>';
  return (
    made +
    asked +
    (runFile.path
      ? `<h3>${esc(runFile.path)}</h3><pre class="task-text">${esc(runFile.text)}</pre>`
      : "") +
    "<h3>What it did and thought</h3>" +
    (items.length || sent
      ? sent + items.map((i) => i.html).join("")
      : '<div class="empty">Nothing recorded for this run (yet).</div>')
  );
}

async function showRun() {
  const box = el("idleRun");
  const dialog = el("idleRunDialog", HTMLDialogElement);
  if (!openRun || !dialog.open) return;
  try {
    const d = /** @type {RunDetail} */ (
      await getJson(`/api/idle/runs/${encodeURIComponent(openRun)}`)
    );
    if (openRun !== d.run.task_id) return; // closed or switched while it loaded
    el("idleRunTitle").textContent =
      new Date(d.run.started_at * 1_000).toLocaleString() +
      ` · ${d.run.status || "starting"}`;
    const html = runHtml(d);
    if (html === shownRun) return;
    const top = dialog.scrollTop;
    box.innerHTML = html;
    shownRun = html;
    dialog.scrollTop = top;
  } catch (error) {
    box.innerHTML = '<div class="empty">Could not load that run.</div>';
    shownRun = "";
    fail(error);
  }
}

/** @param {Home} home */
function renderHome(home) {
  files = home.files;
  el("idleHomeFolder").textContent = home.folder;
  el("idleHome").innerHTML = files.length
    ? '<table class="t"><tr><th>file</th><th>size</th><th>changed</th><th></th></tr>' +
      files
        .map(
          (f, i) => `<tr>
    <td>${esc(f.path)}</td>
    <td class="muted">${f.size.toLocaleString()} bytes</td>
    <td class="muted">${esc(new Date(f.modified * 1_000).toLocaleString())}</td>
    <td><button type="button" data-file="${esc(f.path)}">${openFile === f.path ? "Hide" : "Read"}</button></td></tr>`,
        )
        .join("") +
      "</table>"
    : '<div class="empty">Nothing yet.</div>';
}

async function showFile() {
  const box = el("idleFile");
  box.hidden = !openFile;
  if (!openFile) return;
  try {
    const f = /** @type {FileText} */ (
      await getJson(`/api/idle/home/file?path=${encodeURIComponent(openFile)}`)
    );
    box.textContent = f.text + (f.cut ? "\n… (cut here)" : "");
  } catch (error) {
    box.textContent = "Could not read that file.";
    fail(error);
  }
}

/** @param {unknown} error */
function fail(error) {
  el("idleNote").textContent =
    error instanceof Error ? error.message : String(error);
}

async function load() {
  if (loading) {
    again = true;
    return;
  }
  loading = true;
  try {
    render(/** @type {Idle} */ (await getJson("/api/idle")));
    renderHome(/** @type {Home} */ (await getJson("/api/idle/home")));
    await showRun();
    await showFile();
    el("idleNote").textContent = "";
  } catch (error) {
    el("idleWishes").innerHTML =
      '<div class="empty">Could not load this.</div>';
    fail(error);
  } finally {
    loading = false;
    follow();
    if (again) {
      again = false;
      load();
    }
  }
}

/**
 * @param {{
 *   type: string,
 * }} event one brain event
 */
function heard(event) {
  if (!event.type.startsWith("idle.")) return;
  if (event.type === "idle.started") working = true;
  if (event.type === "idle.ended" || event.type === "idle.stopped")
    working = false;
  follow();
  // a start, an end, a wish, a question or an answer: one look now, if the section is on screen
  if (shown) load();
}

/**
 * @param {"POST" | "PUT" | "DELETE"} method
 * @param {string} url
 * @param {unknown} [body]
 */
async function send(method, url, body) {
  try {
    await write(method, url, body);
  } catch (error) {
    fail(error);
    return;
  }
  await load();
}

export function initIdle() {
  delegate(el("idleWishes"), "click", "[data-idle]", (button) => {
    const w = wishes[Number(button.dataset.idle)];
    if (!w) return;
    send("POST", `/api/idle/wishes/${w.id}`, {
      decision: button.dataset.decision,
    });
  });
  delegate(el("idleSuggestions"), "click", "[data-suggestion]", (button) => {
    send("POST", `/api/idle/suggestions/${button.dataset.suggestion}`, {
      decision: "dismissed",
    });
  });
  delegate(el("idleRuns"), "click", "[data-run]", (button) => {
    const r = runs[Number(button.dataset.run)];
    if (!r) return;
    openRun = r.task_id;
    shownRun = "";
    runFile = { path: "", text: "" };
    el("idleRun").innerHTML = '<div class="empty">Loading…</div>';
    el("idleRunTitle").textContent = "Run";
    el("idleRunDialog", HTMLDialogElement).showModal();
    showRun();
  });
  const dialog = el("idleRunDialog", HTMLDialogElement);
  el("idleRunClose").addEventListener("click", () => dialog.close());
  dialog.addEventListener("click", (event) => {
    if (event.target === dialog) dialog.close();
  });
  dialog.addEventListener("close", () => {
    openRun = "";
    shownRun = "";
    runFile = { path: "", text: "" };
  });
  delegate(el("idleRun"), "click", "[data-wish]", async (button) => {
    await send("POST", `/api/idle/wishes/${button.dataset.wish}`, {
      decision: button.dataset.decision,
    });
  });
  delegate(el("idleRun"), "click", "[data-run-file]", async (button) => {
    const path = button.dataset.runFile ?? "";
    if (runFile.path === path) {
      runFile = { path: "", text: "" };
      shownRun = "";
      await showRun();
      return;
    }
    try {
      const f = /** @type {FileText} */ (
        await getJson(`/api/idle/home/file?path=${encodeURIComponent(path)}`)
      );
      runFile = {
        path,
        text: f.text + (f.cut ? "\n… (cut here)" : ""),
      };
      shownRun = "";
      await showRun();
    } catch (error) {
      fail(error);
    }
  });
  const readFile = (/** @type {HTMLElement} */ button) => {
    const path = button.dataset.file || "";
    openFile = openFile === path ? "" : path;
    renderHome({ folder: el("idleHomeFolder").textContent || "", files });
    showFile();
    el("idleFile").scrollIntoView({ block: "nearest" });
  };
  delegate(el("idleHome"), "click", "[data-file]", readFile);
  delegate(el("idleWishes"), "click", "[data-file]", readFile);
  el("idleStop").addEventListener("click", () =>
    send("POST", "/api/idle/stop"),
  );
  on("stream", heard);
  on("tab", (/** @type {string} */ name) => {
    shown = name === "skills";
    if (shown) load();
    follow();
  });
}
