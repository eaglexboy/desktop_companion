# 2. Getting around the Admin app

The Admin app is a web page served by its own small process, separate from the brain on purpose: when the brain hangs, this is what you need to still be up. It listens on `http://127.0.0.1:8780` by default (see [Settings → Status page](05-settings.md#status-page)).

## Signing in

Each browser signs in once with the companion's access token. Show the token with:

```
python -m brain.auth
```

then open `/login` on the Admin app and paste it.

![The sign-in page](../images/admin/login.png)

The access token lives in `~/.config/deskmate/auth_token` on Linux and `%LOCALAPPDATA%\deskmate\auth_token` on Windows, and `python -m brain.auth` works the same on both.

Keep the token private: with it, anyone who can reach the Admin app can read your chat history and logs. That is why the app only listens on your own machine.

## The sidebar

Pages are grouped in the left-hand menu; each is linkable by its address (`/#build`, `/#skills`, …). On a narrow screen the groups run across the top. **Theme** (top right) switches light and dark.

| Group | Pages |
|---|---|
| Setup | LLM setup |
| Overview | Overview, Resources, Logs |
| Companion | Thinking, Mood timeline, Chat & memory, Skills, Personalities, Language |
| Appearance | Looks, Build, Animations |
| Settings | General, LLM, Voice, Presence, Shortcuts, Personality, Appearance, Skills, Status page, Server & storage |
| Models | Model settings |

Most pages only *read*. The pages that change something are Build, Model settings, Language, Personalities, Settings and LLM setup; each says so on the page.

A red banner above the page lists problems, for example *overlay is not connected to the brain* or *no backup has been made yet*.

## Overview

![The Overview page](../images/admin/overview-window.png)

* **Services** and **Endpoints**: whether the services are running (systemd user units on Linux, Task Scheduler tasks on Windows), and whether the brain, the local model and the routing classifier answer (with their response time).
* **Companion**: its name, active voice, language and fluency, current look version, whether the overlay is connected, and uptime.
* **Feeling now** and **Traits**: its current mood and the thirteen personality traits, 0–100.
* **Backup**: where the daily backup goes (a systemd timer on Linux, the `deskmate-backup` scheduled task on Windows), when it last ran and when the next one is due.
* **Placement**: where the companion is standing and on which screen.
* **Resources**: current memory, CPU and thread use for each machine you chart, with a link to the full history.

## Resources

![The Resources page](../images/admin/resources.png)

Charts of private, resident and proportional memory, CPU, threads and open files over time, for every machine that runs a **resource sidecar**. The Admin app measures nothing itself; it asks each sidecar every 30 seconds and keeps the history. The **Sidecars** panel at the top lists what is configured and lets you test and add one (name, url, token). A sidecar that stops answering shows as a gap, not as zeros. On Windows the sidecar uses the `psutil` backend and follows processes by port rather than by systemd unit. Setting one up is covered in the README's [Resource sidecars](../../README.md#resource-sidecars) section and [`SPEC_RESOURCE_SIDECAR.md`](../SPEC_RESOURCE_SIDECAR.md).

## Logs

![The Logs page](../images/admin/logs.png)

One pane per service (and per extra log file listed in [Settings → Status page](05-settings.md#status-page)). On Linux each pane is that unit's systemd journal. Windows has no journal for scheduled tasks, so each pane tails the service's own rotating log file under `%LOCALAPPDATA%\deskmate\logs\`. Use **filter** to narrow the lines, **Pause** to stop the scrolling while you read, and **Clear** to empty the view (the log itself is untouched).
