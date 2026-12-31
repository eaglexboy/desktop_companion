// @ts-check
// Skills tab, "Plans": a job the companion split into tasks, drawn as the graph it runs along
// (a task waits for what it depends on), with each task's state, and a Stop for the whole plan.
// The only write is the cancel (status_page/app.py, /api/agent-plans).
import { getJson, write } from "./api.js";
import { delegate, el } from "./dom.js";
import { esc } from "./util.js";
import { on } from "./bus.js";

const BASE = "/api/agent-plans";
const REFRESH_MS = 3_000;
const NODE_W = 168;
const NODE_H = 44;
const GAP_X = 52;
const GAP_Y = 14;

/**
 * @typedef {{
 *   task_id: string,
 *   status: string,
 *   goal: string,
 *   depends_on: Array<string>,
 *   track: string,
 *   elapsed_s: number | null,
 *   error: string,
 * }} PlanTask
 * @typedef {{
 *   plan_id: string,
 *   status: string,
 *   goal_description: string,
 *   completed_tasks: number,
 *   total_tasks: number,
 *   percent: number,
 *   planner_task: string | null,
 *   oversight: {
 *     level?: string,
 *   },
 *   tasks: Array<PlanTask>,
 * }} Plan
 */

/** @type {ReturnType<typeof setInterval> | null} */
let timer = null;

/**
 * Where each task sits: a column by how many tasks must finish before it, a row within the column.
 * @param {Array<PlanTask>} tasks
 * @returns {Map<string, { col: number, row: number }>}
 */
export function layout(tasks) {
  const byId = new Map(tasks.map((t) => [t.task_id, t]));
  /** @type {Map<string, number>} */
  const depth = new Map();
  /** @param {string} id @param {Set<string>} seen @returns {number} */
  const columnOf = (id, seen) => {
    const known = depth.get(id);
    if (known !== undefined) return known;
    const task = byId.get(id);
    if (!task || seen.has(id)) return 0;
    seen.add(id);
    const needs = task.depends_on.filter((d) => byId.has(d));
    const col = needs.length
      ? 1 + Math.max(...needs.map((d) => columnOf(d, seen)))
      : 0;
    depth.set(id, col);
    return col;
  };
  /** @type {Map<string, { col: number, row: number }>} */
  const spots = new Map();
  /** @type {Array<number>} */
  const used = [];
  for (const t of tasks) {
    const col = columnOf(t.task_id, new Set());
    used[col] = (used[col] ?? 0) + 1;
    spots.set(t.task_id, { col, row: used[col] - 1 });
  }
  return spots;
}

/** @param {Array<PlanTask>} tasks */
function graph(tasks) {
  const spots = layout(tasks);
  const cols = Math.max(0, ...[...spots.values()].map((s) => s.col)) + 1;
  const rows = Math.max(0, ...[...spots.values()].map((s) => s.row)) + 1;
  const width = cols * NODE_W + (cols - 1) * GAP_X;
  const height = rows * NODE_H + (rows - 1) * GAP_Y;
  const x = (/** @type {number} */ c) => c * (NODE_W + GAP_X);
  const y = (/** @type {number} */ r) => r * (NODE_H + GAP_Y);
  const edges = tasks
    .flatMap((t) =>
      t.depends_on.map((d) => {
        const from = spots.get(d);
        const to = spots.get(t.task_id);
        if (!from || !to) return "";
        const x1 = x(from.col) + NODE_W;
        const y1 = y(from.row) + NODE_H / 2;
        const x2 = x(to.col);
        const y2 = y(to.row) + NODE_H / 2;
        const mid = (x1 + x2) / 2;
        return `<path class="dag-edge" d="M${x1} ${y1} C${mid} ${y1} ${mid} ${y2} ${x2} ${y2}"/>`;
      }),
    )
    .join("");
  const nodes = tasks
    .map((t) => {
      const at = spots.get(t.task_id);
      if (!at) return "";
      const label = t.goal.length > 24 ? `${t.goal.slice(0, 23)}…` : t.goal;
      const note = t.track === "script" ? `${t.status} · script` : t.status;
      return `<g class="dag-node ${esc(t.status)}" transform="translate(${x(at.col)} ${y(at.row)})">
        <title>${esc(t.goal)}${t.error ? ` — ${esc(t.error)}` : ""}</title>
        <rect width="${NODE_W}" height="${NODE_H}" rx="6"/>
        <text x="10" y="18">${esc(label)}</text>
        <text x="10" y="35" class="dag-state">${esc(note)}</text></g>`;
    })
    .join("");
  return `<svg class="dag" viewBox="0 0 ${width} ${height}" width="${width}" height="${height}" role="img"
    aria-label="The tasks of the plan and what each waits for">${edges}${nodes}</svg>`;
}

/** @param {Plan} p */
function card(p) {
  const live = p.status === "running" || p.status === "planning";
  const level = p.oversight?.level
    ? ` · ${esc(p.oversight.level)} oversight`
    : "";
  return `<div class="plan">
    <div class="plan-head"><b>${esc(p.goal_description)}</b>
      <span class="muted">${esc(p.status)} · ${p.completed_tasks} of ${p.total_tasks} tasks done${level}</span>
      <span class="sp"></span>${live ? `<button type="button" data-cancel-plan="${esc(p.plan_id)}">Stop plan</button>` : ""}</div>
    <progress max="100" value="${p.percent}" aria-label="plan progress"></progress>
    <div class="dag-wrap">${graph(p.tasks)}</div></div>`;
}

async function load() {
  const box = el("plansList");
  try {
    const data = /** @type {{ plans: Array<Plan> }} */ (await getJson(BASE));
    const shown = data.plans.slice(0, 5);
    box.hidden = !shown.length;
    box.innerHTML = shown.map(card).join("");
  } catch {
    box.hidden = true;
  }
}

export function initPlans() {
  delegate(el("plansList"), "click", "[data-cancel-plan]", async (button) => {
    try {
      await write(
        "POST",
        `${BASE}/${encodeURIComponent(button.dataset.cancelPlan ?? "")}/cancel`,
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
    timer = null;
    if (name === "skills") {
      load();
      timer = setInterval(load, REFRESH_MS);
    }
  });
}
