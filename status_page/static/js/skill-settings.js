// @ts-check
// Settings of one installed skill: the values it reads from its environment (an API key, the address of
// your own server). The skill's own files and declarations say what it looks for; you give the values. They
// are stored by the brain in a private file, never in config.toml, are passed only to that skill's commands,
// and a secret is never shown again once saved.
import { getJson, write } from "./api.js";
import { delegate, el } from "./dom.js";
import { esc } from "./util.js";

const BASE = "/api/skill-settings";

/**
 * @typedef {{
 *   name: string,
 *   secret: boolean,
 *   required: boolean,
 *   origin: string,
 *   set: boolean,
 *   value: string,
 * }} Row
 */

/** @type {string} */
let skill = "";

/** @param {string} text @param {boolean} [bad] */
function note(text, bad = false) {
  const p = el("skillSettingsNote");
  p.textContent = text;
  p.classList.toggle("bad-text", bad);
}

/** @param {Row} r */
function rowHtml(r) {
  const id = esc(r.name);
  const badges = [
    r.secret ? '<span class="chip">secret</span>' : "",
    r.required ? '<span class="chip">required</span>' : "",
    `<span class="muted">${esc(r.origin)}</span>`,
  ].join(" ");
  const state = r.set
    ? r.secret
      ? '<b>set</b> <span class="muted">(hidden)</span>'
      : "<b>set</b>"
    : r.required
      ? '<span class="bad-text">not set</span>'
      : '<span class="muted">not set</span>';
  return `<tr>
    <td><code>${id}</code><br>${badges}</td>
    <td>${state}</td>
    <td><input data-value="${id}" ${r.secret ? 'type="password" autocomplete="new-password"' : 'type="text"'} size="36" maxlength="4096"
      value="${r.secret ? "" : esc(r.value)}" placeholder="${r.set && r.secret ? "type a new value to replace it" : "value"}" aria-label="value for ${id}"></td>
    <td class="row-actions"><button type="button" data-save="${id}">Save</button>
      <button type="button" data-clear="${id}" ${r.set ? "" : "disabled"}>Clear</button></td></tr>`;
}

/** @param {{ needs: Array<Row> }} data */
function render(data) {
  el("skillSettingsBody").innerHTML = data.needs.length
    ? `<table class="t"><tr><th>variable</th><th>state</th><th>value</th><th></th></tr>${data.needs.map(rowHtml).join("")}</table>`
    : '<p class="muted">Nothing in this skill looks like a setting. If its instructions ask you to set a variable, add it below.</p>';
}

/** @param {string} id */
export async function openSkillSettings(id) {
  skill = id;
  const dialog = /** @type {HTMLDialogElement} */ (el("skillSettings"));
  el("skillSettingsTitle").textContent = id;
  el("skillSettingsBody").innerHTML = '<p class="muted">Loading…</p>';
  note("");
  if (!dialog.open) dialog.showModal();
  try {
    render(await getJson(`${BASE}?skill=${encodeURIComponent(id)}`));
  } catch (error) {
    el("skillSettingsBody").innerHTML =
      `<p class="bad-text">Could not load it${error instanceof Error ? ` (${esc(error.message)})` : ""}.</p>`;
  }
}

/** @param {string} name @param {string | null} value */
async function change(name, value) {
  try {
    render(await write("POST", BASE, { skill, name, value }));
    note(value === null ? `${name} cleared.` : `${name} saved.`);
  } catch (error) {
    note(error instanceof Error ? error.message : String(error), true);
  }
}

export function initSkillSettings() {
  const dialog = /** @type {HTMLDialogElement} */ (el("skillSettings"));
  el("skillSettingsClose").addEventListener("click", () => dialog.close());
  dialog.addEventListener("click", (event) => {
    if (event.target === dialog) dialog.close();
  });
  const body = el("skillSettingsBody");
  /** @param {string} name */
  const typed = (name) =>
    /** @type {HTMLInputElement | null} */ (
      body.querySelector(`[data-value="${CSS.escape(name)}"]`)
    )?.value ?? "";
  delegate(body, "click", "[data-save]", (b) => {
    const name = b.getAttribute("data-save") ?? "";
    const value = typed(name);
    if (!value) return note("Type a value first.", true);
    change(name, value);
  });
  delegate(body, "click", "[data-clear]", (b) =>
    change(b.getAttribute("data-clear") ?? "", null),
  );
  el("skillSettingsAdd").addEventListener("submit", (event) => {
    event.preventDefault();
    const name = /** @type {HTMLInputElement} */ (el("skillSettingsName"));
    const value = /** @type {HTMLInputElement} */ (el("skillSettingsNew"));
    if (!name.value || !value.value)
      return note("Give a name and a value.", true);
    change(name.value.trim().toUpperCase(), value.value).then(() => {
      name.value = "";
      value.value = "";
    });
  });
  // the Installed Agent Skills table is drawn again on every refresh: one listener on its container
  delegate(el("installedTable"), "click", "[data-skill-settings]", (b) =>
    openSkillSettings(b.getAttribute("data-skill-settings") ?? ""),
  );
}
