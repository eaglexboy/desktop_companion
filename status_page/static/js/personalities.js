// @ts-check
// The Personalities page: view, add, edit, load and delete saved characters
// (docs/ADR_PERSONALITY_PROFILES.md). The brain owns the profiles; this page edits one at a time and
// saves it whole. Same shape as the Language page: edit, see "unsaved changes", Save or Discard.
import { ApiError, getJson, write, writeForBlob } from "./api.js";
import { on } from "./bus.js";
import { el } from "./dom.js";
import { KILOBYTE, MEGABYTE } from "./units.js";
import { esc } from "./util.js";

/**
 * @typedef {object} VoiceSummary
 * @property {boolean} sample
 * @property {Record<string, unknown>} params
 * @property {Array<string>} engines
 * @property {Record<string, Record<string, unknown>>} engine_params
 */

/**
 * @typedef {object} Summary
 * @property {string} id
 * @property {string} display_name
 * @property {string} identity_name
 * @property {boolean} has_persona
 * @property {boolean} active
 * @property {Record<string, number>} traits
 * @property {"separate" | "shared"} memory_mode
 * @property {number} notes
 * @property {VoiceSummary | null} voice
 * @property {string | null} body
 * @property {string | null} imported_template
 * @property {string | null} model
 * @property {boolean} has_picture
 * @property {number} saved_at
 */

/**
 * @typedef {object} ModelChoice
 * @property {string} id
 * @property {string} title
 * @property {boolean} installed
 */

/**
 * @typedef {object} Listing
 * @property {string | null} active
 * @property {boolean} busy
 * @property {Array<string>} trait_names
 * @property {string} default_persona
 * @property {Array<ModelChoice>} models
 * @property {Array<Summary>} personalities
 */

/**
 * @typedef {object} Note
 * @property {number} ts
 * @property {string} note
 */

/**
 * @typedef {object} Language
 * @property {string} home
 * @property {string} [gender]
 * @property {number | null} fluency
 * @property {Record<string, number>} fluency_by_language
 * @property {number | null} code_switching
 */

/**
 * @typedef {object} Memory
 * @property {"separate" | "shared"} mode
 * @property {Array<Note>} notes
 */

/**
 * @typedef {object} Voice
 * @property {string | null} sample
 * @property {string} sample_name
 * @property {string} sample_text
 * @property {Record<string, unknown>} params
 * @property {Array<string>} engines
 * @property {Record<string, Record<string, unknown>>} engine_params
 */

/**
 * @typedef {object} Document
 * @property {string} display_name
 * @property {string} identity_name
 * @property {string} persona
 * @property {"auto" | "locked" | "accessories" | "unlocked"} look_lock
 * @property {string} model
 * @property {Language} language
 * @property {Record<string, number>} traits
 * @property {Memory} memory
 * @property {Voice | null} voice
 */

/**
 * @typedef {object} SampleInfo
 * @property {number} bytes
 * @property {number} seconds
 * @property {number} rate
 * @property {number} channels
 */

/**
 * @typedef {object} Animations
 * @property {Array<string>} ready
 * @property {Array<string>} missing
 * @property {boolean} blender
 * @property {boolean} working
 * @property {string} error
 */

/**
 * What one personality's own answer adds to its summary.
 * @typedef {object} DetailFields
 * @property {Document} document
 * @property {SampleInfo | null} sample_info
 * @property {Array<string>} export_notes
 * @property {Animations | null} animations
 * @property {Array<string>} [import_notes]
 * @property {Array<string>} [model_notes] what a change of model took off the look
 * @property {string} [message]
 */

/** @typedef {Summary & DetailFields} Detail */

/**
 * What an import would do about the body.
 * @typedef {object} ImportModel
 * @property {string} title
 * @property {"installed" | "included" | "missing"} status
 * @property {number} files
 * @property {number} bytes
 * @property {Array<string>} notes
 */

/**
 * What reading a personality file says it would make.
 * @typedef {object} ImportInfo
 * @property {string} display_name
 * @property {string} identity_name
 * @property {number} persona_chars
 * @property {boolean} has_voice
 * @property {boolean} name_taken
 * @property {string} suggested_name
 * @property {ImportModel | null} model
 */

/**
 * @typedef {object} Engine
 * @property {string} name
 * @property {"remote" | "local"} kind
 * @property {boolean} cloning
 * @property {Array<string>} languages
 * @property {boolean} cooling_down
 * @property {boolean} settings
 */

/**
 * @typedef {object} EngineList
 * @property {Array<Engine>} engines
 */

/**
 * What asking to load a personality answers.
 * @typedef {object} LoadAnswer
 * @property {string} message
 */

/**
 * One setting an engine says it accepts.
 * @typedef {object} Param
 * @property {string} name
 * @property {string} type
 * @property {string | null} description
 * @property {unknown} default
 * @property {Array<string> | null} enum
 * @property {number | null} min
 * @property {number | null} max
 * @property {number | null} step
 * @property {boolean | null} advanced
 */

/**
 * @typedef {object} Caps
 * @property {string | null} engine
 * @property {string | null} model
 * @property {boolean} clones
 * @property {string | null} reference_note
 * @property {Array<Param>} parameters
 */

const ui = {
  summary: el("psSummary"),
  notice: el("psNotice"),
  newName: el("psNewName", HTMLInputElement),
  saveCurrent: el("psSaveCurrent", HTMLButtonElement),
  createEmpty: el("psCreateEmpty", HTMLButtonElement),
  cards: el("psCards"),
  editor: el("psEditor"),
  title: el("psEditTitle"),
  activeChip: el("psActiveChip"),
  activeNote: el("psActiveNote"),
  dirty: el("psDirty"),
  problems: el("psProblems"),
  display: el("psDisplay", HTMLInputElement),
  identity: el("psIdentity", HTMLInputElement),
  persona: el("psPersona", HTMLTextAreaElement),
  lookLock: el("psLookLock", HTMLSelectElement),
  model: el("psModel", HTMLSelectElement),
  langHome: el("psLangHome", HTMLInputElement),
  gender: el("psGender", HTMLSelectElement),
  fluencyOwn: el("psFluencyOwn", HTMLInputElement),
  fluency: el("psFluency", HTMLInputElement),
  fluencyOut: el("psFluencyOut"),
  byLanguage: el("psByLanguage"),
  addLanguage: el("psAddLanguage", HTMLButtonElement),
  csOwn: el("psCsOwn", HTMLInputElement),
  cs: el("psCs", HTMLInputElement),
  csOut: el("psCsOut"),
  personaCount: el("psPersonaCount"),
  picture: el("psPicture", HTMLImageElement),
  body: el("psBody"),
  traits: el("psTraits"),
  voiceState: el("psVoiceState"),
  voiceAudio: el("psVoiceAudio", HTMLAudioElement),
  voiceFile: el("psVoiceFile", HTMLInputElement),
  voiceUpload: el("psVoiceUpload", HTMLButtonElement),
  voiceRemove: el("psVoiceRemove", HTMLButtonElement),
  voiceText: el("psVoiceText", HTMLTextAreaElement),
  voiceTextCount: el("psVoiceTextCount"),
  voiceParams: el("psVoiceParams", HTMLInputElement),
  engineList: el("psEngineList"),
  engineReset: el("psEngineReset", HTMLButtonElement),
  previewEngine: el("psVoicePreviewEngine", HTMLSelectElement),
  previewText: el("psVoicePreviewText", HTMLInputElement),
  play: el("psVoicePlay", HTMLButtonElement),
  noSample: el("psVoiceNoSample", HTMLInputElement),
  previewState: el("psVoicePreviewState"),
  mode: el("psMemoryMode", HTMLSelectElement),
  notes: el("psNotes"),
  addNote: el("psAddNote", HTMLButtonElement),
  del: el("psDelete", HTMLButtonElement),
  load: el("psLoad", HTMLButtonElement),
  exportBtn: el("psExport", HTMLButtonElement),
  exportNotes: el("psExportNotes"),
  animations: el("psAnimations"),
  animationsState: el("psAnimationsState"),
  animationsMake: el("psAnimationsMake", HTMLButtonElement),
  importFile: el("psImportFile", HTMLInputElement),
  importPick: el("psImportPick", HTMLButtonElement),
  importPanel: el("psImport"),
  importSummary: el("psImportSummary"),
  importName: el("psImportName", HTMLInputElement),
  importEngines: el("psImportEngines"),
  importDo: el("psImportDo", HTMLButtonElement),
  importCancel: el("psImportCancel", HTMLButtonElement),
  revert: el("psRevert", HTMLButtonElement),
  save: el("psSave", HTMLButtonElement),
};

/** @type {Listing | null} */
let listing = null;
/** @type {Detail | null} */
let detail = null;
/** @type {Array<Note>} */
let notes = [];
/** @type {Record<string, number>} */
let traits = {};
let loaded = false;
const VOICE_LIMIT_BYTES = 8 * MEGABYTE;
const IMPORT_LIMIT_BYTES = 108 * MEGABYTE; // up to 96 MB of model, a voice sample, a picture and text

/** @param {string} text @param {boolean} [bad] */
function say(text, bad = false) {
  ui.notice.textContent = text;
  ui.notice.style.color = bad ? "var(--bad)" : "";
}

/** @param {unknown} e */
function reason(e) {
  return e instanceof ApiError || e instanceof Error ? e.message : String(e);
}

/** @param {unknown} e */
function problem(e) {
  ui.problems.hidden = false;
  ui.problems.textContent = reason(e);
  say("Not saved.", true);
}

/** The engine settings box as an object; null when it is not a JSON object. @returns {Record<string, unknown> | null} */
function readParams() {
  const text = ui.voiceParams.value.trim();
  if (!text) return {};
  try {
    const value = JSON.parse(text);
    return value && typeof value === "object" && !Array.isArray(value)
      ? value
      : null;
  } catch {
    return null;
  }
}

/** @param {string} v @returns {"auto" | "locked" | "accessories" | "unlocked"} */
function lookLockValue(v) {
  return v === "locked" || v === "accessories" || v === "unlocked" ? v : "auto";
}

/** Fill the Model choice: nothing chosen yet, the built-in bodies, then the installed models. @param {string | null} current */
function fillModels(current) {
  const models = listing?.models ?? [];
  const known = new Set(models.map((m) => m.id));
  ui.model.replaceChildren();
  const none = document.createElement("option");
  none.value = "";
  none.textContent = current
    ? "(not listed here)"
    : "No model chosen: keeps the current look until it is loaded";
  if (!current || !known.has(current)) ui.model.append(none);
  for (const [label, installed] of [
    ["Built-in", false],
    ["Installed", true],
  ]) {
    const group = document.createElement("optgroup");
    group.label = String(label);
    for (const m of models.filter((x) => x.installed === installed)) {
      const option = document.createElement("option");
      option.value = m.id;
      option.textContent = m.title;
      group.append(option);
    }
    if (group.children.length) ui.model.append(group);
  }
  ui.model.value = current && known.has(current) ? current : "";
}

/** The default character text with this personality's own name filled in (the template is the brain's). */
function defaultPersona() {
  const name = ui.identity.value.trim() || ui.display.value.trim();
  return (listing?.default_persona ?? "").replaceAll("{name}", name);
}

/** What to save for the box's text: nothing while it is the unchanged default. @param {string} text */
function personaToStore(text) {
  const t = text.trim();
  return t === defaultPersona().trim() ? "" : t;
}

/** The default text as it was just before the name last changed. */
let defaultBefore = "";

/** The pending look at how the animations are coming along. @type {ReturnType<typeof setTimeout> | undefined} */
let animationTimer;

/** For a converted model: its animations, and the button that makes the missing ones. @param {Detail} d */
function showAnimations(d) {
  clearTimeout(animationTimer);
  const a = d.animations;
  ui.animations.hidden = !a;
  if (!a) return;
  const parts = [];
  if (a.working)
    parts.push(`Making animations: ${a.missing.length} pack(s) to go…`);
  else {
    parts.push(
      a.ready.length
        ? `Animations for this model: ${a.ready.join(", ")}.`
        : "This model has no animations yet.",
    );
    if (a.missing.length) parts.push(`Not made yet: ${a.missing.join(", ")}.`);
    else if (!a.ready.length)
      parts.push("No animation pack that fits it is installed.");
    if (a.missing.length && !a.blender)
      parts.push("Blender is needed to make them.");
    if (a.error) parts.push(`Last attempt failed: ${a.error}`);
  }
  ui.animationsState.textContent = parts.join(" ");
  ui.animationsMake.hidden = !a.missing.length;
  ui.animationsMake.disabled = a.working || !a.blender;
  if (a.working) animationTimer = setTimeout(() => void pollAnimations(), 5000);
}

/** Ask again, touching only the animation line so that unsaved edits stay. */
async function pollAnimations() {
  const id = detail?.id;
  if (!id) return;
  try {
    const next = /** @type {Detail} */ (
      await getJson(`/api/personalities/${encodeURIComponent(id)}`)
    );
    if (detail?.id !== id) return;
    detail.animations = next.animations;
  } catch {
    // not reachable for a moment: try again
  }
  if (detail?.id === id) showAnimations(detail);
}

async function makeAnimations() {
  if (!detail) return;
  const id = detail.id;
  ui.animationsMake.disabled = true;
  try {
    const next = /** @type {Detail} */ (
      await write(
        "POST",
        `/api/personalities/${encodeURIComponent(id)}/animations`,
      )
    );
    say(next.message ?? "Making the animations.");
    if (detail?.id !== id) return;
    detail.animations = next.animations;
    showAnimations(detail);
  } catch (e) {
    say(reason(e), true);
    void pollAnimations();
  }
}

/** Which file the character's voice comes from, and a player for it. @param {Detail} d */
function showSample(d) {
  const voice = d.document.voice;
  const info = d.sample_info;
  ui.voiceAudio.hidden = !info;
  if (!voice?.sample || !info) {
    ui.voiceState.textContent = voice?.sample
      ? "A voice sample is set, but its file cannot be read. Upload it again."
      : "No voice sample: it speaks with the engine’s own voice, without cloning.";
    ui.voiceAudio.removeAttribute("src");
    return;
  }
  const size =
    info.bytes >= MEGABYTE
      ? `${(info.bytes / MEGABYTE).toFixed(1)} MB`
      : `${Math.ceil(info.bytes / KILOBYTE)} KB`;
  ui.voiceState.textContent =
    `${voice.sample_name || "File name not recorded (upload it again to keep the name)"} · ` +
    `${info.seconds.toFixed(1)} s · ${info.rate / 1000} kHz ` +
    `${info.channels === 1 ? "mono" : info.channels === 2 ? "stereo" : `${info.channels} channels`} · ` +
    `${size} · saved as personalities/${d.id}/${voice.sample}`;
  ui.voiceAudio.src = `/api/personalities/${encodeURIComponent(d.id)}/voice.wav?t=${Math.floor(d.saved_at)}`;
}

/** How much of the transcript's room is used. */
function showTranscriptCount() {
  ui.voiceTextCount.textContent = `${ui.voiceText.value.length} / ${ui.voiceText.maxLength}.`;
}

/** How much of the description's room is used. */
function showPersonaCount() {
  ui.personaCount.textContent = `${ui.persona.value.length} / ${ui.persona.maxLength}`;
}

/**
 * @typedef {object} LangRow
 * @property {string} language
 * @property {number} level
 */

/** The per-language fluency rows being edited. @type {Array<LangRow>} */
let langRows = [];

/** @param {string} v */
const langTag = (v) => v.trim().toLowerCase().replaceAll("_", "-");

/** @param {string} value @param {number} fallback */
const levelOf = (value, fallback) => {
  const n = Number(value);
  return Number.isFinite(n) ? n : fallback;
};

/** The language levels the form describes: only what this character sets itself. @returns {Language} */
function readLanguage() {
  /** @type {Record<string, number>} */
  const byLanguage = {};
  for (const r of langRows)
    if (langTag(r.language)) byLanguage[langTag(r.language)] = r.level;
  return {
    home: langTag(ui.langHome.value),
    gender: ui.gender.value,
    fluency: ui.fluencyOwn.checked ? levelOf(ui.fluency.value, 100) : null,
    fluency_by_language: byLanguage,
    code_switching: ui.csOwn.checked ? levelOf(ui.cs.value, 0) : null,
  };
}

/** @param {Language | undefined} lang */
function writeLanguage(lang) {
  const l = lang ?? {
    home: "",
    fluency: null,
    fluency_by_language: {},
    code_switching: null,
  };
  ui.langHome.value = l.home;
  ui.gender.value = l.gender ?? "";
  ui.fluencyOwn.checked = l.fluency !== null;
  ui.fluency.value = String(l.fluency ?? 100);
  langRows = Object.entries(l.fluency_by_language).map(([language, level]) => ({
    language,
    level,
  }));
  ui.csOwn.checked = l.code_switching !== null;
  ui.cs.value = String(l.code_switching ?? 0);
  renderLangRows();
  showLanguageState();
}

/** Show the sliders' numbers while they are the character's own (unticked: the Language page's). */
function showLanguageState() {
  ui.fluencyOut.textContent = ui.fluencyOwn.checked ? ui.fluency.value : "";
  ui.csOut.textContent = ui.csOwn.checked ? ui.cs.value : "";
}

function renderLangRows() {
  ui.byLanguage.innerHTML = langRows.length
    ? langRows
        .map(
          (r, i) => `<div class="ps-bylang" data-i="${i}">
      <input type="text" value="${esc(r.language)}" aria-label="language" data-f="language" placeholder="es-mx">
      <input type="range" min="0" max="100" step="1" value="${r.level}" aria-label="fluency" data-f="level">
      <span class="out">${r.level}</span>
      <button type="button" data-remove="${i}" aria-label="Remove">Remove</button></div>`,
        )
        .join("")
    : '<div class="muted">No language of its own: every other one uses the general level.</div>';
}

/** The document the form describes. @returns {Document} */
function readForm() {
  const sample = detail?.document.voice?.sample ?? null;
  const text = ui.voiceText.value;
  const params = readParams() ?? {};
  return {
    display_name: ui.display.value.trim(),
    identity_name: ui.identity.value.trim(),
    persona: personaToStore(ui.persona.value),
    look_lock: lookLockValue(ui.lookLock.value),
    model: ui.model.value,
    language: readLanguage(),
    traits: { ...traits },
    memory: {
      mode: ui.mode.value === "shared" ? "shared" : "separate",
      notes: notes
        .filter((n) => n.note.trim())
        .map((n) => ({ ts: n.ts, note: n.note.trim() })),
    },
    voice:
      sample ||
      text ||
      Object.keys(params).length ||
      draft.order.length ||
      Object.keys(draft.settings).length
        ? {
            sample,
            sample_name: detail?.document.voice?.sample_name ?? "",
            sample_text: text,
            params,
            engines: [...draft.order],
            engine_params: structuredClone(draft.settings),
          }
        : null,
  };
}

/** Key order does not matter. @param {unknown} value @returns {string} */
const canon = (value) =>
  JSON.stringify(value, (_key, v) =>
    v && typeof v === "object" && !Array.isArray(v)
      ? Object.fromEntries(
          Object.entries(v).sort(([a], [b]) => a.localeCompare(b)),
        )
      : v,
  );

/** What the saved document looks like through the form (the same fields). @param {Document} doc @returns {Document} */
function formView(doc) {
  const voice = doc.voice;
  return {
    display_name: doc.display_name,
    identity_name: doc.identity_name,
    persona: doc.persona ?? "",
    look_lock: doc.look_lock ?? "auto",
    model: doc.model ?? "",
    language: {
      home: doc.language?.home ?? "",
      gender: doc.language?.gender ?? "",
      fluency: doc.language?.fluency ?? null,
      fluency_by_language: doc.language?.fluency_by_language ?? {},
      code_switching: doc.language?.code_switching ?? null,
    },
    traits: doc.traits,
    memory: {
      mode: doc.memory.mode,
      notes: doc.memory.notes.map((n) => ({ ts: n.ts, note: n.note })),
    },
    voice:
      voice &&
      (voice.sample ||
        voice.sample_text ||
        Object.keys(voice.params).length ||
        voice.engines.length ||
        Object.keys(voice.engine_params).length)
        ? voice
        : null,
  };
}

function isDirty() {
  return !!detail && canon(readForm()) !== canon(formView(detail.document));
}

function refresh() {
  const dirty = isDirty();
  const badParams = readParams() === null;
  // A language row with no language would be dropped on save: say so instead.
  let blankRow = false;
  ui.byLanguage.querySelectorAll(".ps-bylang").forEach((row) => {
    const input = row.querySelector('input[type="text"]');
    const blank = !(input instanceof HTMLInputElement) || !langTag(input.value);
    if (input) input.classList.toggle("bad", blank);
    blankRow ||= blank;
  });
  ui.dirty.hidden = !dirty && !blankRow;
  ui.save.disabled = !dirty || badParams || blankRow;
  ui.save.title = blankRow ? "Name the language in each row first" : "";
  ui.revert.disabled = !dirty;
  ui.voiceParams.classList.toggle("bad", badParams);
  ui.voiceParams.title = badParams ? "Not a JSON object" : "";
  ui.play.disabled = badParams || previewing;
  ui.load.disabled = !detail || detail.active || !!listing?.busy;
}

function renderCards() {
  if (!listing) return;
  const items = listing.personalities;
  ui.summary.textContent = items.length
    ? `${items.length} saved${listing.active ? "" : ", none active"}`
    : "none saved yet";
  ui.cards.innerHTML = items.length
    ? items
        .map((p) => {
          const facts = [
            p.voice
              ? p.voice.sample
                ? "own voice"
                : "voice settings"
              : "default voice",
            `${p.notes} private note${p.notes === 1 ? "" : "s"}`,
            p.memory_mode === "shared" ? "shared memory" : "",
          ]
            .filter(Boolean)
            .join(" · ");
          const picture = p.has_picture
            ? `<img src="/api/personalities/${encodeURIComponent(p.id)}/picture.png?t=${Math.floor(p.saved_at)}" alt="">`
            : '<div class="ps-nopic"></div>';
          const busy = Boolean(listing?.busy) || switching;
          const swap = p.active
            ? ""
            : `<button type="button" class="ps-switch" data-switch="${esc(p.id)}"${busy ? " disabled" : ""}
                title="Save the active one, then become ${esc(p.display_name)}">Switch to ${esc(p.display_name)}</button>`;
          return `<div class="ps-slot"><button type="button" class="ps-tile" data-id="${esc(p.id)}" aria-pressed="${detail?.id === p.id}">
            ${picture}<span class="ps-meta"><span class="ps-name">${esc(p.display_name)}${p.active ? ' <span class="chip">active</span>' : ""}</span>
            <span class="ps-facts">${esc(facts)}</span></span></button>${swap}</div>`;
        })
        .join("")
    : '<div class="muted">No personality yet. Name the companion as it is now above and save it, to keep its look, character and voice.</div>';
}

function renderTraits() {
  const names = listing?.trait_names ?? Object.keys(traits);
  ui.traits.innerHTML = names
    .map((n) => {
      const v = Math.round(traits[n] ?? 50);
      return `<div class="ps-trait"><span>${esc(n)}</span>
        <input type="range" min="0" max="100" step="1" value="${v}" data-trait="${esc(n)}" aria-label="${esc(n)}">
        <input type="number" min="0" max="100" step="1" inputmode="numeric" value="${v}" data-trait="${esc(n)}" aria-label="${esc(n)} value"></div>`;
    })
    .join("");
}

function renderNotes() {
  ui.notes.innerHTML = notes.length
    ? notes
        .map(
          (n, i) => `<div class="ps-note" data-i="${i}">
          <input type="text" maxlength="500" value="${esc(n.note)}" aria-label="note ${i + 1}">
          <button type="button" data-remove="${i}" aria-label="Remove note ${i + 1}">Remove</button></div>`,
        )
        .join("")
    : '<div class="muted">no private notes yet</div>';
  ui.addNote.disabled = notes.length >= 200;
}

/** @param {Detail} d */
function writeForm(d) {
  const doc = d.document;
  ui.title.textContent = doc.display_name;
  ui.activeChip.hidden = !d.active;
  ui.activeNote.hidden = !d.active;
  ui.display.value = doc.display_name;
  ui.identity.value = doc.identity_name;
  ui.persona.value = doc.persona || defaultPersona();
  ui.lookLock.value = doc.look_lock ?? "auto";
  fillModels(doc.model ?? null);
  writeLanguage(doc.language);
  showPersonaCount();
  traits = { ...doc.traits };
  notes = doc.memory.notes.map((n) => ({ ...n }));
  ui.mode.value = doc.memory.mode;
  ui.voiceText.value = doc.voice?.sample_text ?? "";
  showTranscriptCount();
  const params = doc.voice?.params ?? {};
  ui.voiceParams.value = Object.keys(params).length
    ? JSON.stringify(params)
    : "";
  showSample(d);
  showAnimations(d);
  ui.exportNotes.hidden = !d.export_notes.length;
  ui.exportNotes.textContent = d.export_notes.length
    ? `About exporting: ${d.export_notes.join("; ")}.`
    : "";
  ui.voiceRemove.disabled = !doc.voice?.sample;
  draft = {
    order: [...(doc.voice?.engines ?? [])],
    settings: structuredClone(doc.voice?.engine_params ?? {}),
  };
  renderEngineList();
  ui.noSample.disabled = !doc.voice?.sample;
  ui.noSample.checked = false;
  ui.noSample.title = doc.voice?.sample
    ? ""
    : "No sample is saved, so there is nothing to leave out: it already speaks without one";
  ui.voiceFile.value = "";
  ui.voiceUpload.disabled = true;
  ui.body.textContent =
    d.body ?? "Keeps the current look until it is loaded and changes it.";
  if (d.has_picture) {
    ui.picture.src = `/api/personalities/${encodeURIComponent(d.id)}/picture.png?t=${Math.floor(d.saved_at)}`;
    ui.picture.hidden = false;
  } else ui.picture.hidden = true;
  renderTraits();
  renderNotes();
  ui.problems.hidden = true;
  ui.editor.hidden = false;
  refresh();
}

/** @type {Array<Engine>} */
let engines = [];
let previewing = false;

/**
 * @typedef {object} EngineDraft
 * @property {Array<string>} order
 * @property {Record<string, Record<string, unknown>>} settings
 */

/** The voice's engine order and each engine's own settings, as being edited. @type {EngineDraft} */
let draft = { order: [], settings: {} };
/** Engines whose settings panel is open. @type {Set<string>} */
const openPanels = new Set();
/**
 * An engine that could not be asked.
 * @typedef {object} CapsError
 * @property {string} error
 */

/**
 * An engine that has nothing to say about itself.
 * @typedef {object} NoCaps
 * @property {true} none
 */

/** What each engine said about itself. @type {Map<string, Caps | CapsError | NoCaps>} */
const capsCache = new Map();

const remoteEngines = () => engines.filter((e) => e.kind === "remote");

/** The order shown: the saved one, then the engines it does not list in their configured order. @returns {Array<string>} */
function effectiveOrder() {
  const known = remoteEngines().map((e) => e.name);
  const listed = draft.order.filter((n) => known.includes(n));
  return [...listed, ...known.filter((n) => !listed.includes(n))];
}

/** @param {string} name */
const settingCount = (name) => Object.keys(draft.settings[name] ?? {}).length;

/** @param {string} name */
function settingsLabel(name) {
  const open = openPanels.has(name);
  const n = settingCount(name);
  return `${open ? "Hide settings" : "Settings"}${n ? ` (${n})` : ""}`;
}

/** Record one setting of one engine; an empty value removes it. @param {string} name @param {string} key @param {unknown} value */
function setSetting(name, key, value) {
  const current = { ...(draft.settings[name] ?? {}) };
  if (value === "" || value === null || value === undefined)
    delete current[key];
  else current[key] = value;
  if (Object.keys(current).length) draft.settings[name] = current;
  else delete draft.settings[name];
  const button = ui.engineList.querySelector(
    `.ps-engine[data-name="${CSS.escape(name)}"] [data-act="settings"]`,
  );
  if (button) button.textContent = settingsLabel(name);
  refresh();
}

/** A control for one advertised setting. @param {string} name @param {Param} p @returns {HTMLElement} */
function settingControl(name, p) {
  const label = document.createElement("label");
  const title = document.createElement("span");
  title.textContent = p.name;
  label.append(title);
  const current = draft.settings[name]?.[p.name];
  /** @type {HTMLInputElement | HTMLSelectElement} */
  let input;
  if (p.enum?.length) {
    input = document.createElement("select");
    input.append(new Option("(the engine’s default)", ""));
    for (const v of p.enum) input.append(new Option(v, v));
    input.value = current === undefined ? "" : String(current);
    input.onchange = () => setSetting(name, p.name, input.value);
  } else if (p.type === "boolean") {
    input = document.createElement("select");
    input.append(
      new Option("(the engine’s default)", ""),
      new Option("on", "true"),
      new Option("off", "false"),
    );
    input.value = current === undefined ? "" : String(current);
    input.onchange = () =>
      setSetting(
        name,
        p.name,
        input.value === "" ? "" : input.value === "true",
      );
  } else if (p.type === "integer" || p.type === "number") {
    input = document.createElement("input");
    input.type = "number";
    if (p.min !== null) input.min = String(p.min);
    if (p.max !== null) input.max = String(p.max);
    input.step = String(p.step ?? (p.type === "integer" ? 1 : "any"));
    input.placeholder =
      p.default === null || p.default === undefined ? "" : String(p.default);
    input.value = current === undefined ? "" : String(current);
    input.oninput = () =>
      setSetting(name, p.name, input.value === "" ? "" : Number(input.value));
  } else {
    input = document.createElement("input");
    input.type = "text";
    input.autocomplete = "off";
    input.value = current === undefined ? "" : String(current);
    input.oninput = () => setSetting(name, p.name, input.value);
  }
  label.append(input);
  if (p.description) {
    const hint = document.createElement("span");
    hint.className = "hint";
    hint.textContent = p.description;
    label.append(hint);
  }
  return label;
}

/** The settings of an engine that cannot describe them: a JSON box. @param {string} name @returns {HTMLElement} */
function jsonSettings(name) {
  const label = document.createElement("label");
  label.className = "ps-wide";
  label.append("Settings as JSON (this engine does not list them)");
  const input = document.createElement("input");
  input.type = "text";
  input.autocomplete = "off";
  input.spellcheck = false;
  input.value = settingCount(name) ? JSON.stringify(draft.settings[name]) : "";
  input.oninput = () => {
    let value = null;
    try {
      value = input.value.trim() ? JSON.parse(input.value) : {};
    } catch {
      /* flagged below */
    }
    const ok =
      value !== null &&
      typeof value === "object" &&
      !Array.isArray(value) &&
      Object.values(value).every((v) => typeof v !== "object" || v === null);
    input.classList.toggle("bad", !ok);
    if (!ok) return;
    if (Object.keys(value).length) draft.settings[name] = value;
    else delete draft.settings[name];
    refresh();
  };
  label.append(input);
  return label;
}

/** @param {string} name @returns {HTMLElement} */
function settingsPanel(name) {
  const box = document.createElement("div");
  box.className = "ps-engine-settings";
  const caps = capsCache.get(name);
  if (!caps) {
    box.textContent = "Loading what this engine accepts…";
    void loadCaps(name);
    return box;
  }
  if ("error" in caps) {
    const note = document.createElement("div");
    note.className = "ps-wide muted";
    note.textContent = `Could not ask the engine (${caps.error}).`;
    box.append(note, jsonSettings(name));
    return box;
  }
  if ("none" in caps) {
    box.append(jsonSettings(name));
    return box;
  }
  const head = document.createElement("div");
  head.className = "ps-wide muted";
  head.textContent = [
    caps.engine,
    caps.model,
    caps.clones ? "can clone a voice from a sample" : "uses its own voices",
  ]
    .filter(Boolean)
    .join(" · ");
  box.append(head);
  const basic = caps.parameters.filter((p) => !p.advanced);
  const advanced = caps.parameters.filter((p) => p.advanced);
  for (const p of basic) box.append(settingControl(name, p));
  if (advanced.length) {
    const more = document.createElement("details");
    more.className = "ps-wide";
    const summary = document.createElement("summary");
    summary.textContent = `Advanced (${advanced.length})`;
    const inner = document.createElement("div");
    inner.className = "ps-engine-settings";
    for (const p of advanced) inner.append(settingControl(name, p));
    more.append(summary, inner);
    box.append(more);
  }
  if (!caps.parameters.length) box.append("This engine lists no settings.");
  return box;
}

/** @param {string} name */
async function loadCaps(name) {
  try {
    capsCache.set(
      name,
      /** @type {Caps} */ (
        await getJson(
          `/api/personalities/engines/${encodeURIComponent(name)}/settings`,
        )
      ),
    );
  } catch (e) {
    capsCache.set(
      name,
      e instanceof ApiError && e.status === 404
        ? { none: true }
        : { error: reason(e) },
    );
  }
  renderEngineList();
}

function renderEngineList() {
  const byName = new Map(remoteEngines().map((e) => [e.name, e]));
  const order = effectiveOrder();
  ui.engineList.replaceChildren();
  order.forEach((name, i) => {
    const e = byName.get(name);
    if (!e) return;
    const row = document.createElement("div");
    row.className = "ps-engine";
    row.dataset.name = name;
    const facts = [
      e.languages.join(", "),
      e.cloning ? "clones a voice" : "fixed voice",
      e.cooling_down ? "failed recently" : "",
    ]
      .filter(Boolean)
      .join(" · ");
    row.innerHTML =
      `<div class="ps-engine-head">` +
      `<button type="button" data-act="up" aria-label="Move ${esc(name)} earlier"${i === 0 ? " disabled" : ""}>↑</button>` +
      `<button type="button" data-act="down" aria-label="Move ${esc(name)} later"${i === order.length - 1 ? " disabled" : ""}>↓</button>` +
      `<span class="ps-engine-name">${i + 1}. ${esc(name)}</span>` +
      `<span class="muted">${esc(facts)}</span><span class="sp"></span>` +
      `<button type="button" data-act="settings"${e.settings ? "" : ' title="This engine does not list its settings; you can still type them as JSON"'}>${esc(settingsLabel(name))}</button>` +
      `</div>`;
    if (openPanels.has(name))
      row.append(e.settings ? settingsPanel(name) : jsonOnly(name));
    ui.engineList.append(row);
  });
  if (!order.length)
    ui.engineList.textContent = "No speech engine is configured: Piper speaks.";
  const piper = engines.some((e) => e.kind === "local");
  if (piper && order.length) {
    const last = document.createElement("div");
    last.className = "muted";
    last.textContent = "Then Piper (local), always last.";
    ui.engineList.append(last);
  }
  renderPreviewTargets();
}

/** An engine with no discovery goes straight to the JSON box. @param {string} name */
function jsonOnly(name) {
  const box = document.createElement("div");
  box.className = "ps-engine-settings";
  box.append(jsonSettings(name));
  return box;
}

function renderPreviewTargets() {
  const keep = ui.previewEngine.value;
  ui.previewEngine.replaceChildren(
    new Option("Follow the order above", ""),
    ...engines.map(
      (e) => new Option(e.kind === "local" ? "Piper (local)" : e.name, e.name),
    ),
  );
  ui.previewEngine.value = keep;
}

function renderEngines() {
  renderEngineList();
}

async function loadEngines() {
  try {
    const data = /** @type {EngineList} */ (
      await getJson("/api/personalities/engines")
    );
    engines = data.engines;
    renderEngines();
  } catch {
    /* the list stays empty */
  }
}

/** Speak a line with the draft voice. It is played here and nothing is saved. */
async function playPreview() {
  if (!detail || previewing) return;
  const params = readParams();
  if (params === null) return;
  previewing = true;
  refresh();
  ui.previewState.textContent = "Speaking… (a CPU engine can take a while)";
  ui.previewState.style.color = "";
  try {
    const { blob, engine } = await writeForBlob(
      "/api/personalities/voice/preview",
      {
        id: detail.id,
        text: ui.previewText.value,
        engine: ui.previewEngine.value || null,
        sample_text: ui.voiceText.value,
        params,
        use_sample: !ui.noSample.checked,
        engines: draft.order,
        engine_params: draft.settings,
      },
    );
    const url = URL.createObjectURL(blob);
    const audio = new Audio(url);
    audio.onended = () => URL.revokeObjectURL(url);
    await audio.play();
    ui.previewState.textContent = `Played with ${engine === "local" ? "Piper" : engine}.`;
  } catch (e) {
    ui.previewState.textContent = `Could not play it: ${reason(e)}`;
    ui.previewState.style.color = "var(--bad)";
  } finally {
    previewing = false;
    refresh();
  }
}

async function loadList() {
  try {
    listing = await getJson("/api/personalities");
    loaded = true;
    if (detail && !listing?.personalities.some((p) => p.id === detail?.id)) {
      detail = null;
      ui.editor.hidden = true;
    }
    renderCards();
    refresh();
    watchBusy();
  } catch (e) {
    say(`Could not load the personalities (${reason(e)}).`, true);
  }
}

/** @param {string} id */
async function open(id) {
  if (isDirty() && !confirm("Discard your unsaved changes?")) return;
  try {
    detail = await getJson(`/api/personalities/${encodeURIComponent(id)}`);
    if (detail) writeForm(detail);
    renderCards();
  } catch (e) {
    say(`Could not open it (${reason(e)}).`, true);
  }
}

async function save() {
  if (!detail) return;
  ui.problems.hidden = true;
  ui.save.disabled = true;
  say("Saving…");
  try {
    const form = readForm();
    const was = detail.document;
    const next = /** @type {Detail} */ (
      await write(
        "PUT",
        `/api/personalities/${encodeURIComponent(detail.id)}`,
        {
          display_name: form.display_name,
          identity_name: form.identity_name,
          persona: form.persona,
          look_lock: form.look_lock,
          model: form.model,
          language: form.language,
          traits: form.traits,
          memory: form.memory,
          // Only the editable parts; the sample has its own call. Null clears the settings.
          voice: form.voice
            ? {
                sample_text: form.voice.sample_text,
                params: form.voice.params,
                engines: form.voice.engines,
                engine_params: form.voice.engine_params,
              }
            : {
                sample_text: "",
                params: {},
                engines: [],
                engine_params: {},
              },
        },
      )
    );
    const newModel = Boolean(form.model) && form.model !== was?.model;
    detail = next;
    writeForm(next);
    const removed = next.model_notes?.length
      ? ` ${next.model_notes.join("; ")}.`
      : "";
    say(
      next.active
        ? `Saved, and applied to the companion.${newModel ? " The new model takes about half a minute to build." : ""}${removed}`
        : `Saved.${removed}`,
    );
    await loadList();
  } catch (e) {
    problem(e);
    refresh();
  }
}

/** @param {boolean} fromCurrent */
async function create(fromCurrent) {
  const name = ui.newName.value.trim();
  if (!name) {
    say("Give it a name first.", true);
    ui.newName.focus();
    return;
  }
  say(fromCurrent ? "Saving the companion…" : "Adding…");
  try {
    const made = /** @type {Detail} */ (
      await write("POST", "/api/personalities", {
        from_current: fromCurrent,
        display_name: name,
      })
    );
    ui.newName.value = "";
    detail = made;
    writeForm(made);
    await loadList();
    say(fromCurrent ? "Saved the companion as a personality." : "Added.");
  } catch (e) {
    say(reason(e), true);
  }
}

async function remove() {
  if (!detail) return;
  const active = detail.active;
  if (
    !confirm(
      `Delete ${detail.display_name}? Its folder (look, voice sample and private notes) is removed.` +
        (active
          ? " It is the active one: the companion carries on as it is, with its private notes cleared."
          : ""),
    )
  )
    return;
  try {
    await write(
      "DELETE",
      `/api/personalities/${encodeURIComponent(detail.id)}`,
    );
    detail = null;
    ui.editor.hidden = true;
    say("Deleted.");
    await loadList();
  } catch (e) {
    say(reason(e), true);
  }
}

/** True from the moment a swap is asked for until it is active (or has failed): no second one meanwhile. */
let switching = false;

/** @type {ReturnType<typeof setTimeout> | undefined} */
let busyTimer;

/** A switch this page isn't following (asked for elsewhere, or the page was reloaded): look again until it ends. */
function watchBusy() {
  clearTimeout(busyTimer);
  if (listing?.busy && !switching)
    busyTimer = setTimeout(() => void loadList(), 3000);
}

/** The editor's Load button: become the personality that is open. */
async function loadIt() {
  if (detail) await switchTo(detail.id);
}

/** Become this personality: the active one is saved first, then everything is swapped. @param {string} id */
async function switchTo(id) {
  if (switching) return;
  if (isDirty() && !confirm("Switch without saving your changes?")) return;
  switching = true;
  ui.load.disabled = true;
  renderCards();
  try {
    const answer = /** @type {LoadAnswer} */ (
      await write("POST", `/api/personalities/${encodeURIComponent(id)}/load`)
    );
    say(answer.message);
    // The look can take half a minute, and the voice warms up and greets after it is already
    // the active one: look again until the brain is done, so the buttons come back.
    for (let i = 0; i < 40; i++) {
      await new Promise((r) => setTimeout(r, 3000));
      await loadList();
      if (listing?.busy) continue;
      if (listing?.active === id) {
        detail = /** @type {Detail} */ (
          await getJson(`/api/personalities/${encodeURIComponent(id)}`)
        );
        writeForm(detail);
        say(`Now ${detail.display_name}.`);
        return;
      }
      say(
        "It did not load. The events on the Overview and Logs pages say why.",
        true,
      );
      return;
    }
  } catch (e) {
    say(reason(e), true);
  } finally {
    switching = false;
    renderCards();
    refresh();
    watchBusy();
  }
}

/** @param {File} file @returns {Promise<string>} */
async function toBase64(file) {
  const bytes = new Uint8Array(await file.arrayBuffer());
  let binary = "";
  for (let i = 0; i < bytes.length; i += 0x8000)
    binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(binary);
}

async function uploadVoice() {
  const file = ui.voiceFile.files?.[0];
  if (!detail || !file) return;
  if (file.size > VOICE_LIMIT_BYTES) {
    say("That file is over 8 MB.", true);
    return;
  }
  await sendVoice(await toBase64(file), file.name);
}

/** The file being imported, as the brain wants it, once it has been read. @type {string | null} */
let importing = null;

function closeImport() {
  importing = null;
  ui.importPanel.hidden = true;
}

/** Read the chosen file and show what importing it would make; nothing is created yet. */
async function readImport() {
  const file = ui.importFile.files?.[0];
  if (!file) return;
  ui.importFile.value = ""; // so that choosing the same file again reads it again
  if (file.size > IMPORT_LIMIT_BYTES) {
    say("That file is too large to be a personality.", true);
    return;
  }
  ui.importPick.disabled = true;
  say(`Reading ${file.name}…`);
  try {
    const data = await toBase64(file);
    const info = /** @type {ImportInfo} */ (
      await write("POST", "/api/personalities/import/inspect", {
        package_base64: data,
      })
    );
    importing = data;
    ui.importSummary.textContent =
      `“${info.display_name}”, which calls itself ${info.identity_name}; ` +
      `a character text of ${info.persona_chars} characters; ` +
      (info.has_voice ? "with a reference voice. " : "no reference voice. ") +
      describeModel(info.model) +
      (info.name_taken
        ? "A personality with that name exists, so it is added under a new one."
        : "");
    ui.importName.value = info.suggested_name;
    renderImportEngines();
    ui.importPanel.hidden = false;
    say("");
  } catch (e) {
    importing = null;
    ui.importPanel.hidden = true;
    say(reason(e), true);
  } finally {
    ui.importPick.disabled = false;
  }
}

/** @param {ImportModel | null} model */
function describeModel(model) {
  if (!model) return "No look: it keeps the current one. ";
  const how = {
    installed: "already installed here",
    included: `comes with the file and will be installed (${(model.bytes / MEGABYTE).toFixed(1)} MB)`,
    missing:
      "not installed here and not in the file: it keeps the current look until you choose a model",
  }[model.status];
  const notes = model.notes.length ? ` Note: ${model.notes.join("; ")}.` : "";
  return `Model “${model.title}”: ${how}.${notes} `;
}

/** One choice per engine (up to four), first choice first. */
function renderImportEngines() {
  const count = Math.min(engines.length, 4);
  ui.importEngines.replaceChildren();
  if (!count) {
    ui.importEngines.textContent = "No speech engine is set up.";
    return;
  }
  for (let i = 0; i < count; i++) {
    const row = document.createElement("label");
    row.append(`${i === 0 ? "First choice" : "Then"} `);
    const select = document.createElement("select");
    select.dataset.pick = String(i);
    const none = document.createElement("option");
    none.value = "";
    none.textContent = i === 0 ? "(the configured order)" : "(none)";
    select.append(none);
    for (const e of engines) {
      const option = document.createElement("option");
      option.value = e.name;
      option.textContent = e.cloning ? `${e.name} (can clone)` : e.name;
      select.append(option);
    }
    row.append(select);
    ui.importEngines.append(row);
  }
}

/** Make the personality from the file with the engines picked. */
async function doImport() {
  if (importing === null) return;
  const picked = [...ui.importEngines.querySelectorAll("select[data-pick]")]
    .map((s) => (s instanceof HTMLSelectElement ? s.value : ""))
    .filter(Boolean);
  if (new Set(picked).size !== picked.length) {
    say("Each engine can be chosen once.", true);
    return;
  }
  ui.importDo.disabled = true;
  try {
    const made = /** @type {Detail} */ (
      await write("POST", "/api/personalities/import", {
        package_base64: importing,
        display_name: ui.importName.value.trim(),
        engines: picked,
      })
    );
    closeImport();
    await loadList();
    detail = made;
    writeForm(made);
    renderCards();
    const notes = made.import_notes?.length
      ? ` ${made.import_notes.join("; ")}.`
      : "";
    say(`Imported as ${made.display_name}. Load it to become it.${notes}`);
  } catch (e) {
    say(reason(e), true);
  } finally {
    ui.importDo.disabled = false;
  }
}

/** Download the personality that is open, as saved (what is typed and not saved is not in it). */
function exportIt() {
  if (!detail) return;
  if (
    isDirty() &&
    !confirm("Export what is saved, without your unsaved changes?")
  )
    return;
  const link = document.createElement("a");
  link.href = `/api/personalities/${encodeURIComponent(detail.id)}/export`;
  link.download = "";
  document.body.append(link);
  link.click();
  link.remove();
}

/** @param {string | null} audio @param {string} [filename] */
async function sendVoice(audio, filename = "") {
  if (!detail) return;
  try {
    detail = /** @type {Detail} */ (
      await write(
        "PUT",
        `/api/personalities/${encodeURIComponent(detail.id)}/voice`,
        {
          audio_base64: audio,
          filename,
        },
      )
    );
    writeForm(detail);
    say(audio ? "Voice sample saved." : "Voice sample removed.");
    await loadList();
  } catch (e) {
    say(reason(e), true);
  }
}

export function initPersonalities() {
  on("tab", (/** @type {string} */ name) => {
    if (name !== "personalities") return;
    void loadEngines();
    if (!isDirty()) void loadList();
  });
  ui.saveCurrent.onclick = () => void create(true);
  ui.createEmpty.onclick = () => void create(false);
  ui.save.onclick = () => void save();
  ui.revert.onclick = () => detail && writeForm(detail);
  ui.del.onclick = () => void remove();
  ui.load.onclick = () => void loadIt();
  ui.exportBtn.onclick = exportIt;
  ui.animationsMake.onclick = () => void makeAnimations();
  // Moving a slider is a choice: it ticks "its own" so the level is kept.
  ui.fluency.addEventListener("input", () => (ui.fluencyOwn.checked = true));
  ui.cs.addEventListener("input", () => (ui.csOwn.checked = true));
  for (const box of [ui.fluencyOwn, ui.fluency, ui.csOwn, ui.cs])
    box.addEventListener("input", showLanguageState);
  ui.addLanguage.onclick = () => {
    langRows.push({ language: "", level: levelOf(ui.fluency.value, 100) });
    renderLangRows();
    refresh();
  };
  ui.byLanguage.addEventListener("input", (event) => {
    const target = event.target;
    const row = target instanceof Element ? target.closest(".ps-bylang") : null;
    if (!(target instanceof HTMLInputElement) || !(row instanceof HTMLElement))
      return;
    const entry = langRows[Number(row.dataset.i)];
    if (!entry) return;
    if (target.dataset.f === "level") {
      entry.level = levelOf(target.value, entry.level);
      const out = row.querySelector(".out");
      if (out) out.textContent = String(entry.level);
    } else entry.language = target.value;
    refresh();
  });
  ui.byLanguage.addEventListener("click", (event) => {
    const target = event.target;
    if (!(target instanceof HTMLElement) || target.dataset.remove === undefined)
      return;
    langRows.splice(Number(target.dataset.remove), 1);
    renderLangRows();
    refresh();
  });
  ui.importPick.onclick = () => ui.importFile.click();
  ui.importFile.onchange = () => void readImport();
  ui.importDo.onclick = () => void doImport();
  ui.importCancel.onclick = closeImport;
  ui.voiceUpload.onclick = () => void uploadVoice();
  ui.play.onclick = () => void playPreview();
  void loadEngines();
  ui.engineReset.onclick = () => {
    draft.order = [];
    renderEngineList();
    refresh();
  };
  ui.engineList.addEventListener("click", (event) => {
    const t = event.target;
    const button = t instanceof Element ? t.closest("[data-act]") : null;
    const row = t instanceof Element ? t.closest(".ps-engine") : null;
    if (!(button instanceof HTMLElement) || !(row instanceof HTMLElement))
      return;
    const name = row.dataset.name ?? "";
    const act = button.dataset.act;
    if (act === "settings") {
      if (!openPanels.delete(name)) openPanels.add(name);
      renderEngineList();
      return;
    }
    const order = effectiveOrder();
    const at = order.indexOf(name);
    const to = act === "up" ? at - 1 : at + 1;
    if (at < 0 || to < 0 || to >= order.length) return;
    [order[at], order[to]] = [order[to], order[at]];
    draft.order = order;
    renderEngineList();
    refresh();
  });
  ui.voiceRemove.onclick = () => void sendVoice(null);
  ui.voiceFile.onchange = () =>
    (ui.voiceUpload.disabled = !ui.voiceFile.files?.length);
  ui.cards.addEventListener("click", (event) => {
    const swap =
      event.target instanceof Element
        ? event.target.closest(".ps-switch")
        : null;
    if (swap instanceof HTMLElement && swap.dataset.switch) {
      void switchTo(swap.dataset.switch);
      return;
    }
    const tile =
      event.target instanceof Element ? event.target.closest(".ps-tile") : null;
    if (tile instanceof HTMLElement && tile.dataset.id)
      void open(tile.dataset.id);
  });
  for (const input of [
    ui.display,
    ui.identity,
    ui.persona,
    ui.lookLock,
    ui.model,
    ui.langHome,
    ui.gender,
    ui.fluencyOwn,
    ui.fluency,
    ui.csOwn,
    ui.cs,
    ui.voiceText,
    ui.voiceParams,
    ui.mode,
  ])
    input.addEventListener("input", refresh);
  ui.persona.addEventListener("input", showPersonaCount);
  ui.voiceText.addEventListener("input", showTranscriptCount);
  // While the box still holds the default, it follows the name as it is typed.
  for (const nameInput of [ui.identity, ui.display]) {
    nameInput.addEventListener("beforeinput", () => {
      defaultBefore = defaultPersona();
    });
    nameInput.addEventListener("input", () => {
      if (ui.persona.value.trim() === defaultBefore.trim()) {
        ui.persona.value = defaultPersona();
        showPersonaCount();
        refresh();
      }
    });
  }
  ui.traits.addEventListener("input", (event) => {
    const t = event.target;
    if (!(t instanceof HTMLInputElement) || !t.dataset.trait) return;
    // An emptied or half-typed box keeps the last value until there is a number again.
    if (t.value === "") return;
    const value = Math.min(100, Math.max(0, Math.round(Number(t.value))));
    traits[t.dataset.trait] = value;
    // Keep the slider and the box together, without rewriting the one being used.
    for (const other of t.parentElement?.querySelectorAll("input") ?? [])
      if (other !== t) other.value = String(value);
    refresh();
  });
  // Leaving the box shows the value that was kept (in range, whole).
  ui.traits.addEventListener("change", (event) => {
    const t = event.target;
    if (!(t instanceof HTMLInputElement) || !t.dataset.trait) return;
    t.value = String(Math.round(traits[t.dataset.trait] ?? 50));
  });
  ui.notes.addEventListener("input", (event) => {
    const t = event.target;
    const row = t instanceof Element ? t.closest(".ps-note") : null;
    if (!(t instanceof HTMLInputElement) || !(row instanceof HTMLElement))
      return;
    const entry = notes[Number(row.dataset.i)];
    if (entry) entry.note = t.value;
    refresh();
  });
  ui.notes.addEventListener("click", (event) => {
    const t = event.target;
    if (!(t instanceof HTMLElement) || t.dataset.remove === undefined) return;
    notes.splice(Number(t.dataset.remove), 1);
    renderNotes();
    refresh();
  });
  ui.addNote.onclick = () => {
    notes.push({ ts: Date.now() / 1000, note: "" });
    renderNotes();
    refresh();
    const last = ui.notes.querySelector(".ps-note:last-child input");
    if (last instanceof HTMLInputElement) last.focus();
  };
  void loaded;
}
