// @ts-check
// What the Model settings page knows (docs/ADR_MODEL_SETTINGS_PAGE.md). The draft is the document
// the user is editing; `saved` is what the brain has. They differ until Save.
import { createStore } from "./store.js";
import { empty } from "./settings-doc.js";

/**
 * @typedef {import("./settings-doc.js").Settings} Settings
 * @typedef {import("./settings-doc.js").Pose} Pose
 */

/**
 * @typedef {object} ListedModel
 * @property {string} id
 * @property {string | null} held  why it is held back, or null
 * @property {boolean} customised
 * @property {Array<string>} problems
 * @property {string} credit
 */

/**
 * @typedef {object} ChoiceClip
 * @property {string} name
 * @property {Array<string>} roles  the roles it fills by default
 */
/**
 * @typedef {object} ChoiceLibrary
 * @property {string} name
 * @property {Array<string>} gaps
 * @property {Array<ChoiceClip>} clips
 */
/**
 * @typedef {object} Limits
 * @property {number} offset
 * @property {Array<number>} scale
 * @property {number} rotation
 * @property {number} arm_spread
 * @property {number} emissive_gain
 * @property {number} face_yaw
 */
/**
 * @typedef {object} Choices
 * @property {Array<string>} roles
 * @property {Array<ChoiceLibrary>} libraries
 * @property {boolean} has_rig
 * @property {Array<string>} sockets
 * @property {Record<string, Array<string>>} items
 * @property {Array<string>} model_items  "socket/item" for the accessories that are model files
 * @property {Limits} limits
 */
/** @typedef {Record<string, Record<string, number>>} Face */
/**
 * @typedef {object} Credits
 * @property {string} [title]
 * @property {string} [author]
 * @property {string} [source]
 * @property {string} [license]
 * @property {Array<string>} [notes]
 */
/**
 * One body, from `GET /appearance/model-settings`.
 * @typedef {object} Info
 * @property {string} id
 * @property {string | null} held
 * @property {Settings} settings
 * @property {Array<string>} problems  why a settings file was ignored
 * @property {Array<string>} stale  entries that name something no longer there
 * @property {Choices} choices
 * @property {Pose} pose_file  what the older `.pose.json` says
 * @property {Face | null} face
 * @property {Credits | null} credits
 * @property {Array<string>} licence_asks
 * @property {boolean} in_current_look
 */
/**
 * @typedef {object} Checked
 * @property {Array<string>} errors
 * @property {Array<string>} stale
 * @property {boolean} ok
 */

/**
 * The accessory whose placement is open.
 * @typedef {object} Focus
 * @property {string} socket
 * @property {string} item
 */

/**
 * @typedef {object} SettingsState
 * @property {Array<ListedModel> | null} models
 * @property {boolean} unreachable
 * @property {string | null} id  the chosen model
 * @property {Info | null} info
 * @property {Settings} saved
 * @property {Settings} draft
 * @property {Checked | null} checked  the brain's verdict on the draft
 * @property {Focus | null} focus  the item whose placement is open
 * @property {boolean} showAllClips
 * @property {Record<string, string | null>} sheetPicks  what the alignment sheet wears, socket by socket: an item, null for nothing; a socket not here has its default
 * @property {boolean} heldOnly  list only the models held back
 * @property {boolean} saving
 */

/** @type {SettingsState} */
const initial = {
  models: null,
  unreachable: false,
  id: null,
  info: null,
  saved: empty(),
  draft: empty(),
  checked: null,
  focus: null,
  showAllClips: false,
  sheetPicks: {},
  heldOnly: false,
  saving: false,
};

export const page = createStore(initial);
export const S = page.state;
