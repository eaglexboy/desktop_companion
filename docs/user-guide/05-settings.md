# 5. Settings

Two kinds of page edit configuration: the **LLM setup** wizard, and the **Settings** group, which edits `config.toml`. Pages that change the companion's own character (Personalities, Language, Build) are in the earlier guides.

## LLM setup

![The LLM setup page](../images/admin/llm-setup.png)

Where you point the companion at a language model. Choose **Local server** (any OpenAI-compatible endpoint: vLLM, Ollama, llama.cpp…, with a `base_url`, `model` and optional `api_key`) or **Cloud provider**, then **Test connection** before **Save**. When a model is already set up it says so, and the page is for testing it again or changing it. The same can be done from a terminal with `python -m brain.llm_setup_cli`.

## The Settings pages

General, LLM, Voice, Presence, Shortcuts, Personality, Appearance, Skills, Status page and Server & storage are all views of `config.toml`. They share one behavior:

* **Save** checks the whole file first, keeps your comments and layout, and keeps the previous version as `config.toml.bak`.
* A setting tagged **live** applies at once; one tagged **restart** is read at startup.
* **Filter settings…** narrows the page; **use default** puts a setting back; **Discard changes** drops unsaved edits.
* **Secrets are never shown or changed here.** Put them in `status.env` and refer to them as `env:NAME`.
* The path in the top right of the panel is the file being edited: `~/.config/deskmate/config.toml` on Linux, `%LOCALAPPDATA%\deskmate\config.toml` on Windows. You can still edit `config.toml` by hand; the brain reloads it without restarting.

### General

![General](../images/admin/settings-general.png)

Logging level and whether logs also go to the terminal.

### LLM

![LLM settings](../images/admin/settings-llm.png)

The local model, any cloud model, and how replies are routed between them: the escalation threshold and the small classifier that decides whether a message needs the cloud model.

### Voice

![Voice settings](../images/admin/settings-voice.png)

Speech recognition (local `faster-whisper` or a remote service, and how long a pause ends your sentence), speech synthesis (the engines, their voices and languages, and the **volume** you can change live) and lip-sync. Voice engines are read when the brain starts.

### Presence

![Presence settings](../images/admin/settings-presence.png)

Where the companion stands, how big it is (restart the brain and the overlay after changing the size), which screen it prefers, when it counts you as away, and whether it shows the speech bubble.

### Shortcuts

![Shortcuts settings](../images/admin/settings-shortcuts.png)

The keys for opening the input bar and for push-to-talk, and whether push-to-talk is *hold* or *toggle*. Defaults are `Meta+Alt+D` / `Meta+Alt+M` on Linux and `Ctrl+Alt+D` / `Ctrl+Alt+M` on Windows (see [Talking to the companion](01-talking-to-the-companion.md#ways-to-talk)).

### Personality

![Personality settings](../images/admin/settings-personality.png)

How often it reflects on conversations, how fast its mood decays and settles, and its default name. Its language settings are on the [Language page](03-companion-pages.md#language).

### Appearance

![Appearance settings](../images/admin/settings-appearance.png)

How looks are built, how many recent versions are kept, and how often (and whether) it may redesign itself on its own.

### Skills

![Skills settings](../images/admin/settings-skills.png)

What the companion may do besides talking, and the budgets for third-party skills (how much of the prompt their descriptions may take, how many may be pinned, and the limits for sandboxed runs).

### Status page

![Status page settings](../images/admin/settings-status.png)

This Admin app: where it listens, which services (systemd units on Linux, Scheduled Task names on Windows) and extra log files it shows, and the resource sidecars it asks. Read when the Admin app starts.

### Server & storage

![Server and storage settings](../images/admin/settings-server.png)

Network binding and where your data lives. These are shown but **locked**: a wrong value would lock you out or leave your data behind, so you change them in `config.toml` by hand. Keep `deploy_dir` and `workspace_dir` on a local disk, never a network share, because the database does not work reliably over one.
