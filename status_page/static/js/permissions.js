// @ts-check
// Skills tab, "Saved permissions": what skills are always allowed, and taking it back. The only
// writes of the tab, and they only ever remove (status_page/app.py, /api/skill-permissions).
import { getJson, write } from "./api.js";
import { delegate, el } from "./dom.js";
import { esc } from "./util.js";
import { on } from "./bus.js";

const BASE = "/api/skill-permissions";

/**
 * @typedef {{
 *   skill_id: string,
 *   tool_name: string,
 *   target: string,
 *   description: string,
 *   created_at: number,
 *   in_force: boolean,
 * }} Permission
 */

/** @type {Array<Permission>} */
let saved = [];

/** @param {string} id */
const path = (id) => id.split("/").map(encodeURIComponent).join("/");

function render() {
  el("permissionsForgetAll").hidden = saved.length === 0;
  if (!saved.length) {
    el("permissionsTable").innerHTML =
      '<div class="empty">No skill is always allowed anything.</div>';
    return;
  }
  const row = (/** @type {Permission} */ p, /** @type {number} */ i) => {
    const first = saved.findIndex((q) => q.skill_id === p.skill_id) === i;
    const state = p.in_force
      ? '<span class="dot ok" style="display:inline-block"></span> in force'
      : '<span class="dot warn" style="display:inline-block"></span> <span title="The skill changed or was removed, so it is asked about again">lapsed</span>';
    return `<tr>
      <td>${first ? `<b>${esc(p.skill_id === "*" ? "Any skill" : p.skill_id)}</b><br><button type="button" data-forget-skill="${i}">${p.skill_id === "*" ? "Revoke all programs" : "Revoke all for this skill"}</button>` : ""}</td>
      <td>${esc(p.description)}</td>
      <td class="muted">${esc(new Date(p.created_at * 1_000).toLocaleString())}</td>
      <td>${state}</td>
      <td><button type="button" data-forget="${i}">Revoke</button></td></tr>`;
  };
  el("permissionsTable").innerHTML =
    '<table class="t"><tr><th>skill</th><th>always allowed to</th><th>since</th><th>state</th><th></th></tr>' +
    saved.map(row).join("") +
    "</table>";
}

/** @param {unknown} error */
function fail(error) {
  el("permissionsNote").textContent =
    error instanceof Error ? error.message : String(error);
}

async function load() {
  try {
    const data = /** @type {{ permissions: Array<Permission> }} */ (
      await getJson(BASE)
    );
    saved = data.permissions;
    el("permissionsNote").textContent = "";
    render();
  } catch (error) {
    saved = [];
    el("permissionsForgetAll").hidden = true;
    el("permissionsTable").innerHTML =
      '<div class="empty">Could not load the saved permissions.</div>';
    fail(error);
  }
}

/** @param {string} url */
async function forget(url) {
  try {
    await write("DELETE", url);
  } catch (error) {
    fail(error);
    return;
  }
  await load();
}

export function initPermissions() {
  const table = el("permissionsTable");
  delegate(table, "click", "[data-forget]", (button) => {
    const p = saved[Number(button.dataset.forget)];
    if (!p) return;
    const query = new URLSearchParams({ tool: p.tool_name, target: p.target });
    forget(`${BASE}/${path(p.skill_id)}?${query}`);
  });
  delegate(table, "click", "[data-forget-skill]", (button) => {
    const p = saved[Number(button.dataset.forgetSkill)];
    if (p && confirm(`Revoke everything ${p.skill_id} is always allowed?`))
      forget(`${BASE}/${path(p.skill_id)}`);
  });
  el("permissionsForgetAll").addEventListener("click", () => {
    if (confirm("Revoke every saved permission of every skill?")) forget(BASE);
  });
  on("tab", (/** @type {string} */ name) => {
    if (name === "skills") load();
  });
}
