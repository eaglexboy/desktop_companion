// @ts-check
// Skills tab, "Import skills": give a git address, see what skills are in it and what each needs,
// choose, and install the chosen ones one after another. The clone, the checks and the install are the
// brain's importer (brain/skills/importer.py), through status_page/app.py /api/skill-import. Imported
// skills start disabled: enabling is a separate, confirmed step.
import { getJson, write } from "./api.js";
import { delegate, el } from "./dom.js";
import { renderMarkdown } from "./markdown.js";
import { esc } from "./util.js";

const BASE = "/api/skill-import";

/**
 * @typedef {{
 *   severity: string,
 *   name: string,
 *   where: string,
 *   matched: string,
 * }} Finding
 * @typedef {{
 *   id: string,
 *   name: string,
 *   description: string,
 *   category: string,
 *   license?: string,
 *   status: "ok" | "review" | "installed" | "needs_linux" | "refused",
 *   reason: string,
 *   has_scripts?: boolean,
 *   findings?: Array<Finding>,
 *   dangerous_tools?: Array<string>,
 *   tier?: string,
 *   warnings?: Array<string>,
 *   update?: UpdateFacts,
 * }} Candidate
 * @typedef {{
 *   installed_commit: string,
 *   installed_tier: string,
 *   changed: boolean,
 *   widened: Array<string>,
 *   keeps_scripts: boolean,
 *   files: {
 *     added: Array<string>,
 *     removed: Array<string>,
 *     changed: Array<string>,
 *   },
 * }} UpdateFacts
 * @typedef {{
 *   preview_id: string,
 *   origin: string,
 *   commit: string,
 *   source: string,
 *   skills: Array<Candidate>,
 *   kind?: string,
 * }} Preview
 * @typedef {{
 *   id: string,
 *   name: string,
 *   status: string,
 *   messages: Array<string>,
 *   tier?: string,
 *   disabled?: boolean,
 * }} Outcome
 */

/**
 * @typedef {{
 *   title: string,
 *   text: string,
 *   truncated: boolean,
 * }} Doc
 * @typedef {Candidate & {
 *   path: string,
 *   origin: string,
 *   commit: string,
 *   source: string,
 *   compatibility?: string,
 *   allowed_tools?: Array<string>,
 *   metadata?: Record<string, string>,
 *   files: Array<{
 *     path: string,
 *     size: number,
 *   }>,
 *   documents: Array<Doc>,
 *   needs?: Array<{
 *     name: string,
 *     secret: boolean,
 *     required: boolean,
 *     origin: string,
 *   }>,
 * }} Detail
 */

/** @type {Preview | null} */
let current = null;
let busy = false;

/** @param {string} text @param {boolean} [bad] */
function note(text, bad = false) {
  const p = el("importNote");
  p.textContent = text;
  p.classList.toggle("bad-text", bad);
}

/** @param {Candidate} c */
function options(c) {
  const bits = [];
  if (c.status === "refused" || c.status === "needs_linux")
    return `<span class="muted">${esc(c.reason)}</span>`;
  if (current?.kind === "update") {
    if (c.update?.keeps_scripts)
      bits.push(
        '<span class="muted">its scripts/ folder is updated too (it was installed)</span>',
      );
    if (c.status === "review")
      bits.push(
        `<label title="The scan found text that looks like an attempt to give the model instructions of its own."><input type="checkbox" data-opt="accept_findings" data-id="${esc(c.id)}"> I read the findings, update anyway <code>--accept-findings</code></label>`,
      );
    return bits.join("<br>") || '<span class="muted">none</span>';
  }
  if (c.has_scripts)
    bits.push(
      `<label title="Without this, the skill's scripts/ folder is left out and the instructions may refer to files that are not there."><input type="checkbox" data-opt="with_scripts" data-id="${esc(c.id)}"> include scripts <code>--with-scripts</code></label>`,
    );
  if (c.status === "review")
    bits.push(
      `<label title="The scan found text that looks like an attempt to give the model instructions of its own."><input type="checkbox" data-opt="accept_findings" data-id="${esc(c.id)}"> I read the findings, import anyway <code>--accept-findings</code></label>`,
    );
  if (c.status === "installed")
    bits.push(
      `<label><input type="checkbox" data-opt="force" data-id="${esc(c.id)}"> replace the installed one <code>--force</code></label>`,
    );
  return bits.join("<br>") || '<span class="muted">none</span>';
}

/** @param {Candidate} c */
function findings(c) {
  const lines = (c.findings ?? []).map(
    (f) =>
      `<span class="${f.severity === "high" ? "bad-text" : "muted"}">${esc(f.severity)}: ${esc(f.name)} in ${esc(f.where)}</span>`,
  );
  for (const w of c.warnings ?? [])
    lines.push(`<span class="muted">note: ${esc(w)}</span>`);
  if (c.update) {
    const f = c.update.files;
    lines.push(
      `<span class="muted">changed: ${f.changed.length} file(s), ${f.added.length} added, ${f.removed.length} removed</span>`,
    );
    for (const w of c.update.widened)
      lines.push(`<span class="bad-text">${esc(w)}</span>`);
  }
  if (c.dangerous_tools?.length)
    lines.push(
      `<span class="muted">asks for: ${esc(c.dangerous_tools.join(", "))}</span>`,
    );
  return (
    (c.tier ? `<b>${esc(c.tier)}</b><br>` : "") +
    (lines.join("<br>") || '<span class="muted">nothing found</span>')
  );
}

/** @param {Candidate} c */
function row(c) {
  const can = c.status !== "refused" && c.status !== "needs_linux";
  const state =
    c.status === "installed" && current?.kind !== "update"
      ? ' <span class="muted">(installed)</span>'
      : c.status === "review"
        ? ' <span class="bad-text">(needs review)</span>'
        : c.status === "needs_linux"
          ? ' <span class="bad-text">(needs Linux)</span>'
          : "";
  return `<tr data-row="${esc(c.id)}">
    <td><input type="checkbox" data-pick="${esc(c.id)}" ${can ? "" : "disabled"} aria-label="import ${esc(c.name)}"></td>
    <td><a href="#" data-detail="${esc(c.id)}" title="Show everything about this skill, including its README"><b>${esc(c.name)}</b></a>${state}<br><span class="muted">${esc(c.category || "")}${c.license ? ` · ${esc(c.license)}` : ""}</span></td>
    <td>${esc(c.description)}</td>
    <td>${findings(c)}</td>
    <td>${options(c)}</td>
    <td data-result="${esc(c.id)}" class="muted"></td></tr>`;
}

function render() {
  const box = el("importList");
  if (!current) {
    box.innerHTML = "";
    return;
  }
  const ok = current.skills.filter((s) => s.status === "ok").length;
  const updating = current.kind === "update";
  const from = updating
    ? "Updates"
    : current.source === "clawhub"
      ? "ClawHub"
      : `${esc(current.origin)} at <code>${esc(current.commit.slice(0, 10))}</code>`;
  box.innerHTML = `<p class="muted">${from}:
      ${current.skills.length} skills, ${ok} ready to ${updating ? "update" : "import"}. ${
        updating
          ? "Each replaces the installed copy, keeps whether it is enabled and pinned, and is switched off if it now asks for more than before."
          : `They will be installed under <code>${esc(current.source)}/</code>.`
      }</p>
    <div class="row-actions">
      <button type="button" data-all>Select all that are ready</button>
      <button type="button" data-none>Select none</button>
      <button type="button" id="importGo" data-go>${updating ? "Update" : "Import"} selected</button>
      <button type="button" data-cancel-import>Close this list</button>
    </div>
    <table class="t"><tr><th></th><th>skill</th><th>what it does</th><th>checked for</th><th>${updating ? "to update it" : "to import it"}</th><th></th></tr>${current.skills.map(row).join("")}</table>`;
  count();
}

/** @returns {Array<string>} the ids ticked */
function picked() {
  return [...el("importList").querySelectorAll("[data-pick]:checked")].map(
    (b) => b.getAttribute("data-pick") ?? "",
  );
}

/** @param {string} id @param {string} opt */
function option(id, opt) {
  return !!el("importList").querySelector(
    `[data-opt="${opt}"][data-id="${CSS.escape(id)}"]:checked`,
  );
}

function count() {
  const n = picked().length;
  const go = /** @type {HTMLButtonElement | null} */ (
    document.getElementById("importGo")
  );
  if (go) {
    const verb = current?.kind === "update" ? "Update" : "Import";
    go.textContent = n ? `${verb} ${n} selected` : `${verb} selected`;
    go.disabled = busy || n === 0;
  }
}

async function look() {
  const url = /** @type {HTMLInputElement} */ (el("importUrl")).value.trim();
  if (!url) return note("Paste a git address first.", true);
  await preview(
    { url },
    "Fetching the repository and checking each skill (this can take a minute)…",
  );
}

/**
 * Fetches what the body names (a repository, or skills chosen from a hub), checks every skill and
 * shows the table to choose from.
 * @param {Record<string, unknown>} body @param {string} message @param {string} [path]
 */
async function preview(body, message, path = `${BASE}/preview`) {
  if (busy) return;
  busy = true;
  await discard();
  el("importLook").setAttribute("disabled", "");
  el("hubSearch").setAttribute("disabled", "");
  note(message);
  try {
    current = /** @type {Preview} */ (await write("POST", path, body));
    const missed = /** @type {Array<{ ref: string, reason: string }>} */ (
      /** @type {any} */ (current).not_fetched ?? []
    );
    note(
      missed.length
        ? `Not fetched: ${missed.map((m) => `${m.ref} (${m.reason})`).join("; ")}`
        : "",
      missed.length > 0,
    );
    render();
    if (current.kind === "update") readyToUpdate();
  } catch (error) {
    note(error instanceof Error ? error.message : String(error), true);
  } finally {
    busy = false;
    el("importLook").removeAttribute("disabled");
    el("hubSearch").removeAttribute("disabled");
    count();
  }
}

/**
 * After the newer versions were fetched and checked: tick the ones that are ready, so that one click on
 * "Update" does it, and show the list. What changed is listed beside each, and one that needs review
 * stays unticked until the user has read it.
 */
function readyToUpdate() {
  const list = el("importList");
  for (const b of list.querySelectorAll("[data-pick]")) {
    const box = /** @type {HTMLInputElement} */ (b);
    const c = current?.skills.find((s) => s.id === box.dataset.pick);
    box.checked = c?.status === "ok";
  }
  count();
  note(
    "Look at what changed, then press the Update button to install the newer versions.",
  );
  list.scrollIntoView({ behavior: "smooth", block: "nearest" });
}

/**
 * @typedef {{
 *   ref: string,
 *   name: string,
 *   owner: string,
 *   summary: string,
 *   downloads: number,
 *   stars: number,
 *   categories: Array<string>,
 *   suspicious: boolean,
 *   importable: boolean,
 *   why_not: string,
 *   url: string,
 * }} Hit
 */
/** @type {Array<Hit>} */
let hits = [];
let hubCursor = "";

/** @param {boolean} more */
async function searchHub(more) {
  const q = /** @type {HTMLInputElement} */ (el("hubQuery")).value.trim();
  const safe = /** @type {HTMLInputElement} */ (el("hubSafe")).checked;
  el("hubSearch").setAttribute("disabled", "");
  note("Asking ClawHub…");
  try {
    const found =
      /** @type {{ hits: Array<Hit>, next_cursor: string | null }} */ (
        await getJson(
          `/api/skill-hub/search?q=${encodeURIComponent(q)}&safe=${safe}&cursor=${encodeURIComponent(more ? hubCursor : "")}`,
        )
      );
    hits = more ? [...hits, ...found.hits] : found.hits;
    hubCursor = found.next_cursor ?? "";
    note(hits.length ? "" : "ClawHub lists nothing for that.");
    renderHits();
  } catch (error) {
    note(error instanceof Error ? error.message : String(error), true);
  } finally {
    el("hubSearch").removeAttribute("disabled");
  }
}

function renderHits() {
  const box = el("hubList");
  if (!hits.length) {
    box.innerHTML = "";
    return;
  }
  const rows = hits.map(
    (h) => `<tr>
      <td><input type="checkbox" data-hub-pick="${esc(h.ref)}" ${h.importable ? "" : "disabled"} aria-label="choose ${esc(h.name)}"></td>
      <td><b>${esc(h.name)}</b>${h.suspicious ? ' <span class="bad-text">(ClawHub marks it suspicious)</span>' : ""}<br>
        <span class="muted">by ${esc(h.owner || "?")}${h.categories.length ? ` · ${esc(h.categories.join(", "))}` : ""}</span></td>
      <td>${esc(h.summary)}${h.importable ? "" : `<br><span class="muted">${esc(h.why_not)}</span>`}</td>
      <td class="muted">${h.downloads.toLocaleString()} downloads<br>${h.stars.toLocaleString()} stars</td>
      <td>${h.url ? `<a href="${esc(h.url)}" target="_blank" rel="noopener noreferrer">on ClawHub</a>` : ""}</td></tr>`,
  );
  box.innerHTML = `<div class="row-actions">
      <button type="button" data-hub-look>Look at the chosen skills</button>
      ${hubCursor ? '<button type="button" data-hub-more>Show more</button>' : ""}
      <button type="button" data-hub-clear>Clear this list</button>
      <span class="muted">Choosing downloads them for checking only; nothing is installed until you import.</span>
    </div>
    <table class="t"><tr><th></th><th>skill</th><th>what it does</th><th>popularity</th><th></th></tr>${rows.join("")}</table>`;
}

async function discard() {
  const old = current;
  current = null;
  render();
  if (old)
    await write(
      "DELETE",
      `${BASE}/${encodeURIComponent(old.preview_id)}`,
    ).catch(() => {});
}

async function install() {
  if (!current || busy) return;
  const ids = picked();
  const blocked = ids.filter((id) => {
    const c = current?.skills.find((s) => s.id === id);
    return c?.status === "review" && !option(id, "accept_findings");
  });
  if (blocked.length)
    return note(
      "A skill that needs review can only be imported after you tick “I read the findings”.",
      true,
    );
  busy = true;
  count();
  let installed = 0;
  let failed = 0;
  for (const [i, id] of ids.entries()) {
    const cell = el("importList").querySelector(
      `[data-result="${CSS.escape(id)}"]`,
    );
    if (cell) cell.textContent = "importing…";
    note(`Importing ${i + 1} of ${ids.length}…`);
    try {
      const answer = /** @type {{ results: Array<Outcome> }} */ (
        await write("POST", `${BASE}/install`, {
          preview_id: current.preview_id,
          skills: [
            {
              id,
              with_scripts: option(id, "with_scripts"),
              accept_findings: option(id, "accept_findings"),
              force: option(id, "force"),
            },
          ],
        })
      );
      const r = answer.results[0];
      if (cell && r) {
        cell.innerHTML = `<b>${esc(r.status)}</b>${r.messages.map((m) => `<br>${esc(m)}`).join("")}`;
        cell.classList.toggle("bad-text", r.status === "refused");
      }
      if (r?.status === "installed") installed++;
      else failed++;
    } catch (error) {
      failed++;
      if (cell) {
        cell.textContent =
          error instanceof Error ? error.message : String(error);
        cell.classList.add("bad-text");
      }
      if (error instanceof Error && /expired/.test(error.message)) break;
    }
  }
  busy = false;
  count();
  note(
    current?.kind === "update"
      ? `${installed} updated${failed ? `, ${failed} not` : ""}. Skills that were switched on stay on, unless the new version asks for more: those are switched off, and enabling them again is the usual confirmed step.`
      : `${installed} installed${failed ? `, ${failed} not` : ""}. Installed skills start disabled: enable one with ` +
          "python -m brain.skills.manage enable <skill> (you are asked to confirm). The companion sees new skills at once.",
    failed > 0 && installed === 0,
  );
}

/** @param {number} n */
const bytes = (n) =>
  n < 1024
    ? `${n} B`
    : n < 1048576
      ? `${(n / 1024).toFixed(1)} KB`
      : `${(n / 1048576).toFixed(1)} MB`;

/** @param {string} label @param {string} html */
const fact = (label, html) =>
  html ? `<tr><th scope="row">${esc(label)}</th><td>${html}</td></tr>` : "";

/** @param {Doc} doc */
const isMarkdown = (doc) => /^Instructions|\.(md|markdown)$/i.test(doc.title);

/** @param {Detail} d */
function needsHtml(d) {
  return (d.needs ?? [])
    .map(
      (n) =>
        `<code>${esc(n.name)}</code> <span class="muted">${n.required ? "required, " : ""}${n.secret ? "secret, " : ""}${esc(n.origin)}</span>`,
    )
    .join("<br>");
}

/** @param {Detail} d */
function updateHtml(d) {
  const u = d.update;
  if (!u) return "";
  const list = (
    /** @type {Array<string>} */ names,
    /** @type {string} */ what,
  ) =>
    names.length
      ? `<p><b>${what} (${names.length})</b><br>${names.map((n) => `<code>${esc(n)}</code>`).join("<br>")}</p>`
      : "";
  return `<h3>What the update changes</h3>
    <p class="muted">Installed: <code>${esc(u.installed_commit.slice(0, 12))}</code> (${esc(u.installed_tier || "no tier")}); now: ${esc(d.tier ?? "")}.${u.keeps_scripts ? " Its scripts/ folder was installed and is updated too." : ""}</p>
    ${u.widened.map((w) => `<p class="bad-text">${esc(w)}</p>`).join("")}
    ${list(u.files.changed, "Changed files")}${list(u.files.added, "New files")}${list(u.files.removed, "Removed files")}`;
}

/** @param {Detail} d @param {Candidate} c */
function detailHtml(d, c) {
  const meta = Object.entries(d.metadata ?? {})
    .map(([k, v]) => `<code>${esc(k)}</code>: ${esc(v)}`)
    .join("<br>");
  const files = d.files
    .map(
      (f) =>
        `<code>${esc(f.path)}</code> <span class="muted">${f.size ? bytes(f.size) : ""}</span>`,
    )
    .join("<br>");
  const docs = d.documents
    .map(
      (
        doc,
        i,
      ) => `<details${i === 0 || /readme|install|setup/i.test(doc.title) ? " open" : ""}>
        <summary>${esc(doc.title)}${doc.truncated ? ' <span class="muted">(shortened)</span>' : ""}</summary>
        ${isMarkdown(doc) ? `<div class="skill-doc markdown">${renderMarkdown(doc.text)}</div>` : `<pre class="skill-doc">${esc(doc.text)}</pre>`}</details>`,
    )
    .join("");
  return `<table class="facts">
      ${fact("What it does", esc(d.description))}
      ${fact("Status", `<b>${esc(d.status)}</b>${d.reason ? ` · ${esc(d.reason)}` : ""}`)}
      ${fact("Where", `<code>${esc(d.path)}</code> in ${esc(d.origin)} at <code>${esc(d.commit.slice(0, 10))}</code>; installs as <code>${esc(d.source)}/${esc(d.name)}</code>`)}
      ${fact("Category / licence", `${esc(d.category || "none")} · ${esc(d.license || "no licence stated")}`)}
      ${fact("It says it needs", esc(d.compatibility ?? ""))}
      ${fact("Tools it asks for", esc((d.allowed_tools ?? []).join(", ")))}
      ${fact("Checked for", findings(d))}
      ${fact("To import it", options(c))}
      ${fact("Variables it reads", needsHtml(d))}
      ${fact("Other frontmatter", meta)}
    </table>
    ${updateHtml(d)}
    <h3>Read before importing</h3>
    <p class="muted">What the skill needs beyond variables (programs to install, a login, a service) is usually in these texts. Nothing is run; this is only shown.</p>
    ${docs || '<p class="muted">The skill has no README or instructions text to show.</p>'}
    <details><summary>Files (${d.files.length})</summary><p>${files}</p></details>`;
}

/** @param {string} id */
async function showDetail(id) {
  const c = current?.skills.find((s) => s.id === id);
  if (!current || !c) return;
  const dialog = /** @type {HTMLDialogElement} */ (el("skillDetail"));
  const body = el("skillDetailBody");
  el("skillDetailTitle").textContent = c.name;
  body.innerHTML = '<p class="muted">Loading…</p>';
  const tick = /** @type {HTMLButtonElement} */ (el("skillDetailPick"));
  tick.hidden = c.status === "refused" || c.status === "needs_linux";
  tick.dataset.id = id;
  const box = el("importList").querySelector(`[data-pick="${CSS.escape(id)}"]`);
  tick.textContent =
    box instanceof HTMLInputElement && box.checked
      ? "Unselect for import"
      : "Select for import";
  if (!dialog.open) dialog.showModal();
  try {
    const d = /** @type {Detail} */ (
      await getJson(
        `${BASE}/${encodeURIComponent(current.preview_id)}/detail?skill=${encodeURIComponent(id)}`,
      )
    );
    body.innerHTML = detailHtml(d, c);
  } catch (error) {
    body.innerHTML = `<p class="bad-text">Could not load it${error instanceof Error ? ` (${esc(error.message)})` : ""}. The list may have expired: look at the repository again.</p>`;
  }
}

/**
 * @typedef {{
 *   id: string,
 *   name: string,
 *   source: string,
 *   installed: string,
 *   latest: string,
 *   status: string,
 *   reason: string,
 * }} UpdateRow
 */
/** @type {Array<UpdateRow>} */
let updateRows = [];

const STATUS_TEXT = {
  update: "update available",
  current: "up to date",
  gone: "no longer at its source",
  unchecked: "cannot be checked",
  error: "could not be checked",
};

async function checkUpdates() {
  if (busy) return;
  el("updatesCheck").setAttribute("disabled", "");
  note(
    "Asking each skill's source… (a repository that changed is fetched once to compare)",
  );
  try {
    const answer = /** @type {{ skills: Array<UpdateRow> }} */ (
      await write("POST", "/api/skill-updates/check", {})
    );
    updateRows = answer.skills;
    const n = updateRows.filter((r) => r.status === "update").length;
    note(
      updateRows.length
        ? `${n} of ${updateRows.length} installed skills have an update.`
        : "No skills installed by the importer.",
    );
    renderUpdates();
  } catch (error) {
    note(error instanceof Error ? error.message : String(error), true);
  } finally {
    el("updatesCheck").removeAttribute("disabled");
  }
}

function renderUpdates() {
  const box = el("updatesList");
  if (!updateRows.length) {
    box.innerHTML = "";
    return;
  }
  const rows = updateRows.map(
    (r) => `<tr>
      <td><input type="checkbox" data-update-pick="${esc(r.id)}" ${r.status === "update" ? "" : "disabled"} aria-label="update ${esc(r.name)}"></td>
      <td><b>${esc(r.name)}</b><br><span class="muted">${esc(r.source)}</span></td>
      <td><code>${esc(r.installed)}</code>${r.latest && r.status === "update" ? ` → <code>${esc(r.latest)}</code>` : ""}</td>
      <td class="${r.status === "update" ? "" : r.status === "error" ? "bad-text" : "muted"}">${esc(STATUS_TEXT[/** @type {keyof typeof STATUS_TEXT} */ (r.status)] ?? r.status)}${r.reason ? `<br>${esc(r.reason)}` : ""}</td>
      <td>${r.status === "update" ? `<button type="button" data-update-one="${esc(r.id)}">Update…</button>` : ""}</td></tr>`,
  );
  box.innerHTML = `<div class="row-actions">
      <button type="button" data-update-all>Select all with an update</button>
      <button type="button" data-update-look>Update the chosen skills…</button>
      <button type="button" data-update-clear>Clear this list</button>
    </div>
    <table class="t"><tr><th></th><th>skill</th><th>installed → newest</th><th>state</th><th></th></tr>${rows.join("")}</table>
    <p class="muted">An update is fetched and checked first, and you see what changed before anything is replaced.</p>`;
}

export function initSkillImport() {
  el("updatesCheck").addEventListener("click", checkUpdates);
  const upd = el("updatesList");
  delegate(upd, "click", "[data-update-all]", () => {
    for (const b of upd.querySelectorAll("[data-update-pick]")) {
      const box = /** @type {HTMLInputElement} */ (b);
      box.checked = !box.disabled;
    }
  });
  delegate(upd, "click", "[data-update-clear]", () => {
    updateRows = [];
    renderUpdates();
  });
  delegate(upd, "click", "[data-update-one]", (button) => {
    const id = button.getAttribute("data-update-one") ?? "";
    preview(
      { skills: [id] },
      "Fetching the newer version and checking it…",
      "/api/skill-updates/preview",
    );
  });
  delegate(upd, "click", "[data-update-look]", () => {
    const skills = [...upd.querySelectorAll("[data-update-pick]:checked")].map(
      (b) => b.getAttribute("data-update-pick") ?? "",
    );
    if (!skills.length) return note("Choose at least one skill first.", true);
    preview(
      { skills },
      "Fetching the newer versions and checking them…",
      "/api/skill-updates/preview",
    );
  });
  el("hubForm").addEventListener("submit", (event) => {
    event.preventDefault();
    hubCursor = "";
    searchHub(false);
  });
  const hubList = el("hubList");
  delegate(hubList, "click", "[data-hub-more]", () => searchHub(true));
  delegate(hubList, "click", "[data-hub-clear]", () => {
    hits = [];
    renderHits();
  });
  delegate(hubList, "click", "[data-hub-look]", () => {
    const refs = [...hubList.querySelectorAll("[data-hub-pick]:checked")].map(
      (b) => b.getAttribute("data-hub-pick") ?? "",
    );
    if (!refs.length) return note("Choose at least one skill first.", true);
    if (refs.length > 20)
      return note("Choose at most 20 skills at a time.", true);
    preview(
      { hub: "clawhub", refs },
      `Downloading ${refs.length} skill${refs.length > 1 ? "s" : ""} from ClawHub and checking ${refs.length > 1 ? "them" : "it"}…`,
    );
  });
  const dialog = /** @type {HTMLDialogElement} */ (el("skillDetail"));
  el("skillDetailClose").addEventListener("click", () => dialog.close());
  // A click on the backdrop (the dialog element itself, outside its content) closes it.
  dialog.addEventListener("click", (event) => {
    if (event.target === dialog) dialog.close();
  });
  el("skillDetailPick").addEventListener("click", (event) => {
    const id =
      /** @type {HTMLElement} */ (event.currentTarget).dataset.id ?? "";
    const box = el("importList").querySelector(
      `[data-pick="${CSS.escape(id)}"]`,
    );
    if (box instanceof HTMLInputElement) {
      box.checked = !box.checked;
      count();
    }
    dialog.close();
  });
  delegate(el("importList"), "click", "[data-detail]", (a, event) => {
    event.preventDefault();
    showDetail(a.getAttribute("data-detail") ?? "");
  });
  el("importForm").addEventListener("submit", (event) => {
    event.preventDefault();
    look();
  });
  const list = el("importList");
  delegate(list, "click", "[data-all]", () => {
    for (const b of list.querySelectorAll("[data-pick]")) {
      const box = /** @type {HTMLInputElement} */ (b);
      const c = current?.skills.find((s) => s.id === box.dataset.pick);
      box.checked = c?.status === "ok";
    }
    count();
  });
  delegate(list, "click", "[data-none]", () => {
    for (const b of list.querySelectorAll("[data-pick]")) {
      const box = /** @type {HTMLInputElement} */ (b);
      box.checked = false;
    }
    count();
  });
  delegate(list, "change", "[data-pick]", count);
  delegate(list, "click", "[data-go]", install);
  delegate(list, "click", "[data-cancel-import]", async () => {
    await discard();
    note("");
  });
}
