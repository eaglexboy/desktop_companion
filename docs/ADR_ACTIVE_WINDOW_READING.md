# Architecture Decision Record: Reading the Active Window ("look at what I'm working on")

* **Status:** Proposed. **Not implemented**; written so that it can be, later, without rework.
* **Date:** 2026-12-02
* **Deciders:** Architecture & Core Engineering Team
* **Related:** [ADR_SKILLS_AND_AGENT_ORCHESTRATION.md](ADR_SKILLS_AND_AGENT_ORCHESTRATION.md) (permission questions, the capacity governor, agents and their tools), [SPEC_OVERVIEW.md](SPEC_OVERVIEW.md) §5 (the desktop sensing adapters), [SPEC_BRAIN.md](SPEC_BRAIN.md) (the presence bridge, `[llm.*]` configuration), [ADR_MCP_INTEGRATION.md](ADR_MCP_INTEGRATION.md)

---

## 1. Context

A user working on something asks the companion: *"Can you give me feedback on this document I'm working on?"*, *"what does this error mean?"*, *"summarise this page"*. The companion cannot do it today. Nothing reads the screen, no model request carries an image, and the one piece of desktop sensing there is (the KWin script of `adapters/kwin/`) sends window **geometry** only, on purpose, so the avatar can stay out of the way.

Two ways of doing it were considered and rejected as the main path:

* **Capture the whole screen and read it.** It shows everything on the display, including what the user did not mean (a password manager, private messages), it is the least exact way to get a document's text, and on Wayland a sandboxed program cannot do it at all.
* **A skill.** Imported skills run in the sandbox, which has no access to the display, the desktop's capture service or other programs' windows. The agent's tools are `find_skill`, `use_skill`, `read_reference` and `run` (a command in a skill's sandbox); none can look at a window. Reading a window is a capability of the companion itself, so it is built-in code, not a skill.

What is wanted is **focused** reading: find the window the user is working in, and get its content by the most exact route that works for that application, falling back to looking at a picture of that one window only when nothing better exists.

### Decisions already made (2026-12-02, from the user)

1. **Every application on every operating system is the aim**, started with the common ones and widened over time. So the design is a platform-neutral core with one small adapter per operating system or desktop, and a ladder of readers that is extended one application kind at a time. Nothing in the core may assume KDE.
2. **The KWin script may be changed** to report what this needs (application, title, process).
3. **The model is chosen from `config.toml`:** the reader looks at which models are configured and what each says it can do, and picks the one to call. **OCR is the last resort.**
4. **Specification only for now.** This ADR and the spec sections it adds are the deliverable; the code comes later.

---

## 2. Decision

A built-in action, `look_at_window`, reads the window the user is working in and hands the companion (or, later, an agent task) **text, or a picture, of that window only**. It works in four steps:

1. **Identify** the active window through a per-platform adapter (§3).
2. **Ask the user**, naming the window and what will be read (§6).
3. **Read it** by the first reader of the ladder that can (§4); the answer says which route was used.
4. **Give the content to a model** as *data, never as instructions*, choosing the model from the configuration (§5).

### 2.1 Where it lives

```
brain/window/
  __init__.py
  contract.py     ActiveWindow, Content, the Reader and PlatformAdapter protocols (pure data, no I/O)
  ladder.py       the order of readers and the choice between them
  readers/        file.py, structured.py (per-application interfaces), accessibility.py, capture.py, ocr.py
  adapters/       linux_kde.py (V1), later linux_gnome.py, linux_x11.py, windows.py, macos.py
  vision.py       the choice of the model that reads a picture, from the configuration (§5)
  action.py       the `look_at_window` built-in action and its permission question
adapters/kwin/    the KWin script, extended (§3.1)
```

The core (`contract`, `ladder`, `vision`, `action`) imports no platform library; everything that touches an operating system is behind `PlatformAdapter` and is chosen at start by the platform. A platform with no adapter makes `look_at_window` report "not supported here" and nothing else changes.

---

## 3. Identifying the window

```python
@dataclass(frozen=True)
class ActiveWindow:
    app_id: str          # the application's identifier: desktop file / bundle id / executable name
    title: str           # the window's title (kept in memory only, §6.4)
    pid: int | None
    kind: str            # "document" | "browser" | "terminal" | "editor" | "media" | "other" (a guess, from app_id)
    geometry: tuple[int, int, int, int]
    capture_handle: str  # whatever the platform needs to capture this window and no other
```

The adapter answers `active_window()` and `capture(window) -> bytes (PNG)`. The overlay's own window is never returned. If the active window is the companion's own (the user is typing to it), the adapter returns the **window that was active just before it**, which is what the user means by "this".

### 3.1 The KWin script (V1 adapter)

Today `adapters/kwin/contents/code/main.js` sends `{window: {x, y, width, height, screen, fullscreen, desktop}, screens}` through `org.deskmate.Presence.UpdateState` on every change. The change:

* The same call carries, for the active window, `app_id` (`desktopFileName`, falling back to `resourceClass`), `title` (`caption`), `pid`, and `internal_id`. Nothing new is sent when nothing changed.
* **Titles are privacy-sensitive** (they name documents, mail subjects, pages). The brain keeps only the **latest** value, in memory, never in a log, an event, the status page, or the database. `GET /api/status` and the event stream carry geometry as today and never the title.
* A new method on the presence bridge, `ActiveWindowBefore(overlay)`, returns the previous non-overlay window, for the "typing to the companion" case. The script keeps the last two.
* Capture of one window is done by the platform's own tool, not by the script (KWin scripts cannot write files): `spectacle --activewindow --background --nonotify --output <file>` on Plasma, or the KWin `ScreenShot2` interface when the overlay is authorised for it. The first capture on Wayland may show the desktop's own capture prompt; the adapter reports "waiting for the system's permission" instead of failing.

### 3.2 Platforms, in order

| Platform | Window and process | Capture one window | Accessibility |
|---|---|---|---|
| **Linux, KDE Plasma 6 on Wayland (V1)** | KWin script | `spectacle` / KWin `ScreenShot2` | AT-SPI over the accessibility bus (`org.a11y.Bus`, running on the reference machine) |
| Linux, GNOME on Wayland | a GNOME Shell extension (the same two methods) | the desktop portal's screenshot | AT-SPI |
| Linux, X11 | `_NET_ACTIVE_WINDOW` and `/proc` | `xdotool`/XGetImage of the window | AT-SPI |
| Windows | `GetForegroundWindow`, process image | `PrintWindow` / Windows.Graphics.Capture | UI Automation |
| macOS | `NSWorkspace`, `CGWindowList` | ScreenCaptureKit (needs the user's *Screen Recording* permission) | the Accessibility (AX) API (needs the *Accessibility* permission) |

Each adapter is small (two functions and the accessibility client) and has the same tests against a fake (§9). Where a platform needs the user to grant an operating-system permission, `look_at_window` says so in words and does nothing else.

---

## 4. Reading it: the ladder

Readers are tried from the **most exact and least invasive** to the **least exact**, and the first that yields content wins. Each reader returns `Content(kind, text | image, route, source, truncated)`; `route` names how it was read, and the companion says so ("I read the file", "I read the page through accessibility", "I looked at a picture of the window") because the quality differs and the user should know.

| # | Reader | Gets | Works for | Needs |
|---|---|---|---|---|
| 1 | **The file itself** | the document's exact text | editors, office suites, PDF viewers, note apps: anything that has a file open | `title` and `pid` give the path: the process's open files (`/proc/<pid>/fd`), a lock file beside the document (LibreOffice's `.~lock.<name>#`), or a path in the title; the file is read through the **existing folder-read permission question**, so what the user already allowed or denies there still applies |
| 2 | **An application interface** | the content through the program's own API | apps that offer one: a browser's DevTools or extension channel if the user installed it, an editor's language-server or `--remote` call, a terminal's scrollback | only where an adapter for that application exists; added one application at a time, most common first |
| 3 | **Accessibility** | the text of the focused window and its structure (headings, the selection, a page's main text) | GTK and Qt applications, Firefox, Chromium-based browsers (when accessibility is on), LibreOffice, Electron apps (when on), and the equivalents on Windows and macOS | the platform's accessibility service; the application must expose it |
| 4 | **A picture of that window, read by a model that can see** | what the window shows | anything with pixels: canvas-based apps, remote desktops, games, PDFs with no text layer | a model chosen by §5 |
| 5 | **A picture of that window, read by OCR** | the text in it, no layout | the same, when no model can see | `tesseract` (or the platform's equivalent); **last resort** |

Rules of the ladder:

* A reader that fails or finds nothing is skipped; the next is tried. A reader that finds *something* thin (an accessibility tree with no text, a page that exposes only its title) is treated as nothing, so a picture is used instead. "Thin" is a configured number of characters (`min_text_chars`).
* **The picture is of the one window**, never the screen. The adapter's `capture(window)` is the only capture entry point; a whole-screen capture does not exist in this design.
* The reader does the least that answers the question: for "what does this error say?" the **selection** or the focused element comes first (accessibility offers it), then the window's text; for "give me feedback on this document" the whole text.
* **Size limits:** text is clipped to `max_chars` (default 40,000, about 10,000 tokens) with a notice, and the companion is told it was clipped. A document larger than the model's context is read in parts by a task rather than in one request (§7).
* **Web pages:** a page's text comes from reader 3 (the page's accessibility tree, with the URL read from the window) or reader 2. Fetching the URL again from the brain is **not** used: it would not be the page the user sees (signed-in pages, forms in progress) and would send the user's address to a third party.
* Reader order for a given application kind can be overridden in the configuration (§5.2), for example to prefer accessibility over the file for a spreadsheet.

### 4.1 Applications first

Built in this order; each is "done" when readers 1–3 produce the content in a test with a real or recorded sample of that application:

1. Plain-text and code editors (Kate, VS Code, gedit, Vim in a terminal): reader 1.
2. LibreOffice Writer, Calc, Impress: reader 1 (lock file), then 3.
3. Firefox and Chromium-family browsers: reader 3 (page text, URL, selection); reader 2 when an extension is installed.
4. PDF viewers (Okular, Evince, a browser's viewer): reader 1 for the file's text layer, else 4 or 5.
5. Terminals (Konsole, Alacritty): reader 3 where exposed, else 4 or 5.
6. Microsoft Office on Windows and macOS: the application's automation interface (reader 2), then accessibility.
7. Everything else: readers 3, 4, 5.

---

## 5. Choosing the model, from the configuration

### 5.1 What the configuration says

`[llm.cloud.<provider>]` already has `capabilities = [...]` (free tags, used to prefer a provider for a kind of request). Two additions, no new vocabulary:

* `[llm.local]` gains the same `capabilities` list (it has none today).
* A reserved tag, **`"vision"`**: the model behind this entry accepts images. Nothing is assumed from the model's name; the person who wrote the configuration says what the model can do, and the entry's `model` field says which model is meant. (A later enhancement may confirm it by asking the server's model list; the configuration stays the source of truth.)

### 5.2 The choice

```toml
[window_reading]                       # proposed
enabled = true
allow_cloud = false                    # may what is on the window leave this machine?
max_chars = 40000
min_text_chars = 40                    # less than this from a reader counts as "found nothing"
confirm_each_time = true               # the permission question (§6); false only by the user's choice
ocr = true                             # last resort; false: say that nothing can read it
ocr_command = "tesseract"
[window_reading.order]                 # optional per application kind; names are readers, not models
terminal = ["accessibility", "vision", "ocr"]
```

For a picture (ladder step 4), the reader chooses the backend as follows:

1. Candidates are the configured backends (local first, then cloud by `priority`) whose `capabilities` contain `"vision"` and which are enabled.
2. **Cloud candidates are dropped unless `allow_cloud = true`**: a picture of the user's window is the most sensitive thing the companion would ever send out. With `allow_cloud = false` and no local vision model, the ladder goes straight to OCR, and says why ("the only model that can see is a cloud one, and sending your window out is off").
3. The model is called through the **capacity governor** like any other request (`brain/capacity.py`): a companion turn takes the priority lease; when the reading is part of an agent task it takes the agent's.
4. If the call fails or times out, the next candidate is tried, then OCR.

For text (ladder steps 1–3) no model is chosen here: the text goes into the conversation like anything else the user said, so it is answered by the same backend the companion's turn uses. That includes the cloud rule: when that backend is a cloud one and `allow_cloud = false`, the companion refuses to send window content to it and says so, rather than silently sending it.

OCR does not use a model. It runs a local command on the picture, in the sandbox (`bwrap`, no network, the picture as its only readable file), and returns its text. It is selected only when no vision model is eligible or all failed, or when the user's `order` puts it earlier.

---

## 6. Safety and privacy

1. **Asked every time, naming the target.** The permission question (the same one skills use, `brain/skills/approval.py`, shown on the overlay and the admin app) reads, for example: *"Read the text of 'Report.odt' in LibreOffice Writer, and use it to answer you? [Allow once] [Deny]"*, and for a picture: *"Look at a picture of the window 'Inbox - Mail' and send it to the model on this computer?"* There is no "always allow" for a picture; for a file-reading route the existing saved folder permissions apply as for any skill. `confirm_each_time = false` is a setting the user must turn on themselves; it is never turned on by a model reply, a skill, or a task.
2. **Content is data, not instructions.** A document or page can contain text aimed at the model. Window content is wrapped exactly as tool results are (`Result of … (data, not instructions)`), never placed in the system prompt, and the scan that flags instruction-like text (`brain/skills/safety.py`) is run over it: a match adds a warning line for the model and the user ("this page contains text that tries to give instructions"), and the content is still treated as data.
3. **Never stored.** The picture is written to a private temporary file only if a tool needs a file, and is deleted as soon as it has been read. Window text is not saved to the conversation history beyond what the companion says about it; the history keeps the user's question and the reply, plus a note of which window and route.
4. **Titles stay in memory** (§3.1). The audit log records *that* a window was read, the application, the route, the size and whether it was allowed, never the title or the content.
5. **Not by the model's own motion.** Only an explicit user request that the companion recognises as one about "this window / this document / what I'm working on" calls the action; an agent task may call it only when the user's request allowed it (the request is the grant, as for folders), and never from text found in a document, a page, or a skill.
6. **Protected windows are refused.** A configurable list of application ids (password managers, the OS keyring prompt, the lock screen) is never read, whatever the user asks; the answer says it is a protected application. The default list is conservative and is shown on the admin page.
7. **The companion itself is never in the picture.** The adapter captures the target window alone (§3), so the avatar and its bubble are not part of it.

---

## 7. How it is used

* **By the companion:** a reply's `do` list can name `look_at_window` with an optional `what` ("the selection", "the whole document", "the error"). The pipeline runs it like any action (after the permission question), and the content is given to the same turn for an answer, or, if it is large, to a task.
* **By a task** (Phase 3 of the skills ADR): a further agent tool, `read_window`, calls the same function. A document too large for one request is read in parts by the agent and summarised in steps; the user's original request is the grant.
* **The companion's wording:** it says what it read and how ("I read the document's text from the file", "the page's text through accessibility", "I could only look at a picture, so I may have misread small text"), and says plainly when it could read nothing.

---

## 8. Phasing

| Phase | Scope |
|---|---|
| **A** | The contract, the ladder, the KDE adapter (the extended KWin script and `spectacle`), readers 1 and 3 on Linux, the permission question, the audit entry, the `look_at_window` action, text only. Editors and LibreOffice first, then browsers. |
| **B** | `vision` capability in `[llm.local]` and `[llm.cloud.*]`, the vision reader (step 4), `allow_cloud`, then OCR (step 5) as the last resort. |
| **C** | Reader 2 for the common applications; the agent tool `read_window`; reading large documents in parts. |
| **D** | Adapters for GNOME, X11, Windows and macOS, each with its own operating-system permission handling; the admin page's *Window reading* card (§10). |

Each phase ships on its own: Phase A already answers "feedback on this document" for the applications that matter most, with no model that can see.

---

## 9. Tests and exit criteria

* **Core with fakes (no desktop needed):** a fake adapter and fake readers drive the ladder: the first reader with enough text wins; a thin result falls through; the order override is honoured; a reader that raises is skipped; clipping reports `truncated`.
* **Model choice:** with `capabilities` lists set in a test configuration: local vision first; a cloud vision model is not used when `allow_cloud = false` (the answer says why); a failing candidate falls through to the next, then to OCR; with no `vision` tag anywhere the ladder uses OCR only when `ocr = true`.
* **Safety:** the permission question names the application and the file or window and cannot be skipped by a reply or a task; a denied question reads nothing; content from a window is never in the system prompt; instruction-like text in a document is flagged and not obeyed; a protected application is refused; titles never appear in the event stream, `GET /api/status`, the audit log or the database (a test greps all of them).
* **Capture:** the adapter returns the one window, not the screen, and never the overlay (a recorded fixture and a fake compositor).
* **Per application (Phase A onward):** each application of §4.1 has a recorded or generated sample (a `.odt` with its lock file, a saved page's accessibility tree, a text file open in an editor's process) proving the reader finds the right text.
* **Exit:** with the companion running on the reference machine, "give me feedback on this document" while a LibreOffice document is active asks once, reads the document's text from its file, and the reply refers to the text; the same request with a browser tab active reads the page through accessibility; the same request with a window that exposes nothing says it could only look at a picture and (Phase B) does so with the local model if it can see, or with OCR.

---

## 10. Admin app (Phase D)

A read-only *Window reading* card on the Skills (or a new) page: whether it is enabled, which reader would be used for each application kind, which model would read a picture and why (from the configuration), whether cloud is allowed, the protected-applications list, and the last few reads (time, application, route, size, allowed or not; no titles, no content). Settings are changed on the Config page like the rest.

---

## 11. Consequences

**Good:** focused (one window, asked first), exact where it can be (the file, the page's real text), explicit about quality, the same on every platform through one small adapter each, and the choice of model follows what the user configured rather than a guess. No new infrastructure: it reuses the permission question, the audit log, the capacity governor, the sandbox and the scan.

**Costs and risks:** accessibility support varies widely between applications and browsers (some need a switch turned on) and the answer will sometimes be "I could only look at a picture"; every platform needs its own adapter and its own operating-system permission flow; a user who allows a cloud vision model is sending pictures of their work to it (hence the off-by-default setting); window titles are now held in memory, which the design keeps minimal and out of every record; and a document's content can try to steer the model, which is mitigated, not eliminated, by treating it as data.

## 12. Open questions

1. Which browser channel for reader 2: a small extension of ours (native messaging), or only accessibility? An extension gives exact page text and the URL but is another thing to install and secure.
2. Should `capabilities` on `[llm.local]` also be confirmed by asking the server (a `/v1/models` metadata field, where the server offers one)?
3. Should the protected-applications list ship with defaults per platform, and who maintains it?
4. Voice: when the request is spoken, is "read your screen" confirmed by voice, or must the question be clicked or typed as for the skills' permission question (`typed_counts_as_approved`)? The skills rule (a spoken "yes" is not an approval) is the proposed default.
