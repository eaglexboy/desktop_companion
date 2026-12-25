// @ts-check
// Skills tab, "On its own": what the companion asked for while alone and was refused, and approving
// it for idle use (not for your own requests), dismissing it, or stopping what it is doing now.
// (status_page/app.py, /api/idle)
import { getJson, write } from "./api.js";
import { delegate, el } from "./dom.js";
import { esc } from "./util.js";
import { on } from "./bus.js";

/**
 * @typedef {{ id: number, skill_id: string, description: string, status: string, count: number,
 *   reason: string, last_seen: number }} Wish
 * @typedef {{ used: number, limit: number | null, left: number | null }} Budget
 * @typedef {{ enabled: boolean, backend: string, budget: { local: Budget, cloud: Budget },
 *   running: string[], wishes: Wish[], thoughts: { ts: number, kind: string, text: string }[] }} Idle
 */

/** @type {Wish[]} */
let wishes = [];

/** @param {Budget} b */
const spent = (b) =>
  `${b.used.toLocaleString()} of ${b.limit === null ? "no limit" : b.limit.toLocaleString()}`;

/** @param {Idle} data */
function render(data) {
  wishes = data.wishes;
  el("idleStop").hidden = data.running.length === 0;
  el("idleBudget").textContent =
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
        <td>${esc(w.description)}<br><span class="muted">${esc(w.reason)}</span></td>
        <td class="muted">${w.count}×, ${esc(new Date(w.last_seen * 1_000).toLocaleString())}</td>
        <td>${approved ? "approved for idle use" : "waiting"}</td>
        <td>${
          approved
            ? `<button type="button" data-idle="${index}" data-decision="pending">Take back</button>`
            : `<button type="button" data-idle="${index}" data-decision="approved">Approve for idle use</button>
               <button type="button" data-idle="${index}" data-decision="dismissed">Dismiss</button>`
        }</td></tr>`;
    };
    el("idleWishes").innerHTML =
      '<table class="t"><tr><th>skill</th><th>wanted to</th><th>asked</th><th>state</th><th></th></tr>' +
      shown.map(row).join("") +
      "</table>";
  }
  el("idleThoughts").innerHTML = data.thoughts.length
    ? data.thoughts
        .map(
          (t) =>
            `<div>${esc(new Date(t.ts * 1_000).toLocaleString())}: ${esc(t.text)}</div>`,
        )
        .join("")
    : "Nothing yet.";
}

/** @param {unknown} error */
function fail(error) {
  el("idleNote").textContent =
    error instanceof Error ? error.message : String(error);
}

async function load() {
  try {
    render(/** @type {Idle} */ (await getJson("/api/idle")));
    el("idleNote").textContent = "";
  } catch (error) {
    el("idleWishes").innerHTML =
      '<div class="empty">Could not load this.</div>';
    fail(error);
  }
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
  el("idleStop").addEventListener("click", () =>
    send("POST", "/api/idle/stop"),
  );
  on("tab", (/** @type {string} */ name) => {
    if (name === "skills") load();
  });
}
