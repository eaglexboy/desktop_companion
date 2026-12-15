// @ts-check
// First-run LLM setup (docs/ADR_WINDOWS_PORT.md section 2.10): point deskmate at a local
// server or a cloud provider, test that it actually answers, then save it. Deliberately
// separate from the Settings > LLM page (config.js), which can't touch api_key at all --
// brain/config_editor.py keeps every secret-named field out of its own generic editor on
// purpose. This page is the one guided path that may, via brain/llm_setup.py.
import { getJson, write } from "./api.js";
import { on } from "./bus.js";
import { el } from "./dom.js";
import { esc } from "./util.js";

const PROVIDERS = [
  { value: "anthropic", label: "Anthropic" },
  {
    value: "generic_openai",
    label: "OpenAI-compatible (OpenAI, OpenRouter, ...)",
  },
];

const SKELETON = `
  <p class="hint" data-r="status"></p>
  <div class="cfg-group">
    <h4>Mode</h4>
    <div class="cfg-fields">
      <label class="llms-mode"><input type="radio" name="llms-mode" value="local" data-r="modeLocal" checked> Local server</label>
      <label class="llms-mode"><input type="radio" name="llms-mode" value="cloud" data-r="modeCloud"> Cloud provider</label>
    </div>
  </div>
  <div class="cfg-group" data-r="localFields">
    <h4>Local server</h4>
    <div class="cfg-fields">
      <div class="cfg-field"><span class="name"><b>base_url</b></span>
        <input type="text" data-r="localBaseUrl" placeholder="http://127.0.0.1:11434/v1" autocomplete="off">
        <span class="hint">The local OpenAI-compatible server (vLLM, Ollama, llama.cpp...).</span></div>
      <div class="cfg-field"><span class="name"><b>model</b></span>
        <input type="text" data-r="localModel" placeholder="qwen2.5-14b-instruct" autocomplete="off">
        <span class="hint">The model name that server serves.</span></div>
      <div class="cfg-field"><span class="name"><b>api_key</b></span>
        <input type="password" data-r="localApiKey" placeholder="leave blank if the server needs none" autocomplete="off">
        <span class="hint">Optional -- most local servers need no key.</span></div>
    </div>
  </div>
  <div class="cfg-group" data-r="cloudFields" hidden>
    <h4>Cloud provider</h4>
    <div class="cfg-fields">
      <div class="cfg-field"><span class="name"><b>name</b></span>
        <input type="text" data-r="cloudName" placeholder="claude" autocomplete="off">
        <span class="hint">Used as [llm.cloud.&lt;name&gt;] in config.toml.</span></div>
      <div class="cfg-field"><span class="name"><b>provider_type</b></span>
        <select data-r="cloudProviderType">${PROVIDERS.map(
  (p) => `<option value="${esc(p.value)}">${esc(p.label)}</option>`,
).join("")}</select></div>
      <div class="cfg-field"><span class="name"><b>base_url</b></span>
        <input type="text" data-r="cloudBaseUrl" placeholder="https://api.anthropic.com" autocomplete="off"></div>
      <div class="cfg-field"><span class="name"><b>model</b></span>
        <input type="text" data-r="cloudModel" placeholder="claude-opus-4-5" autocomplete="off"></div>
      <div class="cfg-field"><span class="name"><b>api_key</b></span>
        <input type="password" data-r="cloudApiKey" placeholder="sk-..." autocomplete="off"></div>
    </div>
  </div>
  <div class="cfg-bar">
    <button type="button" data-r="test">Test connection</button>
    <span class="sp"></span>
    <button type="button" class="primary" data-r="save" disabled title="Test it first">Save</button>
  </div>
  <div class="reasoning-note" data-r="result" hidden><div data-r="resultText"></div></div>`;

/** @type {Record<string, HTMLElement>} */
let r = {};

/** @returns {Record<string, string>} */
function candidate() {
  const local = /** @type {HTMLInputElement} */ (r.modeLocal).checked;
  if (local)
    return {
      mode: "local",
      base_url: /** @type {HTMLInputElement} */ (r.localBaseUrl).value.trim(),
      model: /** @type {HTMLInputElement} */ (r.localModel).value.trim(),
      api_key: /** @type {HTMLInputElement} */ (r.localApiKey).value,
    };
  return {
    mode: "cloud",
    name: /** @type {HTMLInputElement} */ (r.cloudName).value.trim(),
    provider_type: /** @type {HTMLSelectElement} */ (r.cloudProviderType)
      .value,
    base_url: /** @type {HTMLInputElement} */ (r.cloudBaseUrl).value.trim(),
    model: /** @type {HTMLInputElement} */ (r.cloudModel).value.trim(),
    api_key: /** @type {HTMLInputElement} */ (r.cloudApiKey).value,
  };
}

/** @param {string} text @param {boolean} [bad] */
function showResult(text, bad = false) {
  r.result.hidden = !text;
  r.resultText.textContent = text;
  r.result.classList.toggle("bad", bad);
}

/** @param {unknown} e */
const reason = (e) => (e instanceof Error ? e.message : String(e));

async function refreshStatus() {
  try {
    const s = /** @type {{ needs_setup: boolean }} */ (
      await getJson("/api/llm-setup/status")
    );
    r.status.textContent = s.needs_setup
      ? "No language model is set up yet -- the companion cannot reply until one is."
      : "A language model is already set up. Use this page to test it again, change it, or add a cloud provider.";
  } catch {
    r.status.textContent = "";
  }
}

function setMode() {
  const local = /** @type {HTMLInputElement} */ (r.modeLocal).checked;
  r.localFields.hidden = !local;
  r.cloudFields.hidden = local;
  /** @type {HTMLButtonElement} */ (r.save).disabled = true;
  showResult("");
}

async function test() {
  const c = candidate();
  if (!c.base_url || !c.model || (c.mode === "cloud" && !c.name)) {
    showResult("Fill in every field above first.", true);
    return;
  }
  /** @type {HTMLButtonElement} */ (r.test).disabled = true;
  /** @type {HTMLButtonElement} */ (r.save).disabled = true;
  showResult("Testing…");
  try {
    const result = /** @type {{ ok: boolean, error?: string }} */ (
      await write("POST", "/api/llm-setup/test", c)
    );
    if (result.ok) {
      showResult("It answered. You can save this now.");
      /** @type {HTMLButtonElement} */ (r.save).disabled = false;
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
  /** @type {HTMLButtonElement} */ (r.save).disabled = true;
  showResult("Saving…");
  try {
    const d = /** @type {{ hash: string }} */ (
      await getJson("/api/config/get")
    );
    await write("PUT", "/api/llm-setup/save", { ...c, hash: d.hash });
    showResult("Saved. Restart the brain (Settings page) for it to take effect.");
    await refreshStatus();
  } catch (e) {
    showResult(reason(e), true);
    /** @type {HTMLButtonElement} */ (r.save).disabled = false;
  }
}

export function initLlmSetup() {
  const root = el("tab-llm-setup");
  root.innerHTML = SKELETON;
  r = {};
  for (const node of root.querySelectorAll("[data-r]"))
    if (node instanceof HTMLElement) r[node.dataset.r ?? ""] = node;
  r.modeLocal.addEventListener("change", setMode);
  r.modeCloud.addEventListener("change", setMode);
  for (const input of root.querySelectorAll("input, select"))
    input.addEventListener("input", () => {
      /** @type {HTMLButtonElement} */ (r.save).disabled = true;
    });
  r.test.addEventListener("click", () => void test());
  r.save.addEventListener("click", () => void save());
  on("tab", (/** @type {string} */ name) => {
    if (name === "llm-setup") void refreshStatus();
  });
}
