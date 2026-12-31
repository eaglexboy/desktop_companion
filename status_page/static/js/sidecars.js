// @ts-check
// Resources page, "Sidecars": what [status.resources.sources.*] is configured, adding a new one
// (tested first) and removing one that is gone. Deliberately separate from the Settings > status
// page (config.js), which can only edit a source that already exists -- brain/config_editor.py's
// generic editor has no "new dict key" or "delete this key" operation by design. This is the one
// guided path that may add or remove a whole source, via status_page/resources_setup.py.
import { getJson, write } from "./api.js";
import { delegate, el } from "./dom.js";
import { on } from "./bus.js";
import { esc } from "./util.js";

const SKELETON = `
  <h3>Sidecars</h3>
  <p class="muted">Each machine the charts below cover runs a resources sidecar
    (<code>docs/SPEC_RESOURCE_SIDECAR.md</code>). Add one here once it is running; remove one
    whose machine is gone for good.</p>
  <div data-r="list"></div>
  <div class="cfg-fields">
    <div class="cfg-field"><span class="name"><b>name</b></span>
      <input type="text" data-r="name" placeholder="workstation" autocomplete="off">
      <span class="hint">Becomes the series prefix, "name/process". Letters, numbers, '_' and '-' only.</span></div>
    <div class="cfg-field"><span class="name"><b>url</b></span>
      <input type="text" data-r="url" placeholder="http://127.0.0.1:8781" autocomplete="off">
      <span class="hint">Where that machine's sidecar listens.</span></div>
    <div class="cfg-field"><span class="name"><b>token</b></span>
      <input type="password" data-r="token" placeholder="leave blank for a loopback sidecar with no clients" autocomplete="off">
      <span class="hint">This Admin app's own client token for that sidecar (resources_agent.py --new-token).</span></div>
  </div>
  <div class="cfg-bar">
    <button type="button" data-r="test">Test connection</button>
    <span class="sp"></span>
    <button type="button" class="primary" data-r="save" disabled title="Test it first">Add sidecar</button>
  </div>
  <div class="reasoning-note" data-r="result" hidden><div data-r="resultText"></div></div>`;

/** @type {Record<string, HTMLElement>} */
let r = {};

/** @param {string} text @param {boolean} [bad] */
function showResult(text, bad = false) {
  r.result.hidden = !text;
  r.resultText.textContent = text;
  r.result.classList.toggle("bad", bad);
}

/** @param {unknown} e */
const reason = (e) => (e instanceof Error ? e.message : String(e));

/**
 * @typedef {{
 *   path: Array<string>,
 *   fields: Array<{
 *     key: string,
 *     value: unknown,
 *   }>,
 * }} Group
 */

async function refreshList() {
  try {
    const d = /** @type {{ groups: Array<Group> }} */ (
      await getJson("/api/config/get")
    );
    const sources = d.groups
      .filter(
        (g) =>
          g.path.length === 4 &&
          g.path[0] === "status" &&
          g.path[1] === "resources" &&
          g.path[2] === "sources",
      )
      .map((g) => ({
        name: g.path[3],
        url: String(g.fields.find((f) => f.key === "url")?.value ?? ""),
      }));
    r.list.innerHTML = sources.length
      ? '<table class="t"><tr><th>name</th><th>url</th><th></th></tr>' +
        sources
          .map(
            (s) =>
              `<tr><td><b>${esc(s.name)}</b></td><td class="muted">${esc(s.url)}</td>` +
              `<td><button type="button" data-remove="${esc(s.name)}">Remove</button></td></tr>`,
          )
          .join("") +
        "</table>"
      : '<p class="muted">No sidecars configured yet.</p>';
  } catch (e) {
    r.list.innerHTML = `<p class="muted">Could not load what is configured (${esc(reason(e))}).</p>`;
  }
}

/** @returns {{ name: string, url: string, token: string }} */
function candidate() {
  return {
    name: /** @type {HTMLInputElement} */ (r.name).value.trim(),
    url: /** @type {HTMLInputElement} */ (r.url).value.trim(),
    token: /** @type {HTMLInputElement} */ (r.token).value,
  };
}

async function test() {
  const c = candidate();
  if (!c.url) {
    showResult("Fill in the url first.", true);
    return;
  }
  /** @type {HTMLButtonElement} */ (r.test).disabled = true;
  /** @type {HTMLButtonElement} */ (r.save).disabled = true;
  showResult("Testing…");
  try {
    const result =
      /** @type {{ ok: boolean, error?: string, rows?: number }} */ (
        await write("POST", "/api/resources-setup/test", {
          url: c.url,
          token: c.token,
        })
      );
    if (result.ok) {
      showResult(
        `It answered (${result.rows} row${result.rows === 1 ? "" : "s"}). You can add it now.`,
      );
      /** @type {HTMLButtonElement} */ (r.save).disabled = !c.name;
    } else {
      showResult(result.error || "It did not answer.", true);
    }
  } catch (e) {
    showResult(reason(e), true);
  } finally {
    /** @type {HTMLButtonElement} */ (r.test).disabled = false;
  }
}

async function save() {
  const c = candidate();
  if (!c.name) {
    showResult("Give it a name first.", true);
    return;
  }
  /** @type {HTMLButtonElement} */ (r.save).disabled = true;
  showResult("Adding…");
  try {
    const d = /** @type {{ hash: string }} */ (
      await getJson("/api/config/get")
    );
    await write("PUT", "/api/resources-setup/save", { ...c, hash: d.hash });
    showResult(
      "Added. Restart the Admin app (Settings page) for it to take effect.",
    );
    /** @type {HTMLInputElement} */ (r.name).value = "";
    /** @type {HTMLInputElement} */ (r.url).value = "";
    /** @type {HTMLInputElement} */ (r.token).value = "";
    await refreshList();
  } catch (e) {
    showResult(reason(e), true);
    /** @type {HTMLButtonElement} */ (r.save).disabled = false;
  }
}

/** @param {string} name */
async function remove(name) {
  if (
    !confirm(
      `Remove sidecar "${name}"? Its recorded history stays; only the config entry goes.`,
    )
  )
    return;
  try {
    const d = /** @type {{ hash: string }} */ (
      await getJson("/api/config/get")
    );
    await write(
      "DELETE",
      `/api/resources-setup/${encodeURIComponent(name)}?config_hash=${encodeURIComponent(d.hash)}`,
    );
    await refreshList();
  } catch (e) {
    showResult(reason(e), true);
  }
}

export function initSidecars() {
  const root = el("rsSidecars");
  root.innerHTML = SKELETON;
  r = {};
  for (const node of root.querySelectorAll("[data-r]"))
    if (node instanceof HTMLElement) r[node.dataset.r ?? ""] = node;
  for (const input of root.querySelectorAll("input"))
    input.addEventListener("input", () => {
      /** @type {HTMLButtonElement} */ (r.save).disabled = true;
      showResult("");
    });
  r.test.addEventListener("click", () => void test());
  r.save.addEventListener("click", () => void save());
  delegate(r.list, "click", "[data-remove]", (button) => {
    const name = button.dataset.remove;
    if (name) void remove(name);
  });
  on("tab", (/** @type {string} */ name) => {
    if (name === "resources") void refreshList();
  });
}
