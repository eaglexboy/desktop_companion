# 1. Talking to the companion

The companion is a 3D character that stands on your desktop. It moves out of the way of the window you are working in (and to a second screen if a window is fullscreen), reacts to your mood and to what you say, and speaks its replies aloud with lip-sync.

## Ways to talk

* **Type.** Press the *toggle interaction* shortcut (default `Meta+Alt+D` Linux/`Ctrl+Alt+D` Windows) to open the small input bar under the companion, type, and press Enter. Press the shortcut again to dismiss it.
* **Speak.** Use the *push-to-talk* shortcut (default `Meta+Alt+M` Linux/`Ctrl+Alt+M` Windows) or the round **PTT** button beside the input bar. In `hold` mode you talk while the keys are held; in `toggle` mode one press starts and the next ends (a pause also ends your sentence). Speech is transcribed locally or by a remote service, per [Settings → Voice](05-settings.md#voice).
* **Use the tray icon.** Right-click it (Linux and Windows) for *Show companion*, *Talk to companion…* (it becomes *Close input* while the bar is open), *Stop the task* while a background job runs, and *Quit*. This works without a shortcut.

  <img src="../images/tray-icon.png" alt="The companion's tray icon, a blue robot" width="48">

  ![The tray menu](../images/admin/tray-menu-icon.png)

  The menu above is the Linux one with no task running; *Stop the task* appears only while a background job does.
* **Answer questions.** When a skill needs permission, a prompt appears beside the companion. Click *Allow once*, *Always allow* or *Deny*, or type the answer into the input bar.

Both shortcuts and the push-to-talk mode are editable on [Settings → Shortcuts](05-settings.md#shortcuts).

**On Windows**

* The defaults use `Ctrl+Alt` rather than `Meta+Alt` (the Windows key), because `Win+Alt+D` and `Win+Alt+M` already belong to Windows and the Game Bar. If another program already holds the combination you choose, the shortcut cannot be registered and you are told; pick a different one.
* There is no layer-shell overlay layer; the companion is a transparent, always-on-top window that does not take focus from what you are typing in. Clicks outside the character pass through to the windows behind it.
* While another application is **fullscreen** on the companion's monitor, the companion hides itself so it never covers a game or a video.

## What you can ask it to do

The companion acts through **skills**: the model decides when one fits and the brain runs it. The built-in list below is exactly what the [Skills page](03-companion-pages.md#skills) shows.

| Ask for… | Skill | Example |
|---|---|---|
| A quick body reaction | `gesture` (greet, agree, disagree, celebrate, shrug, angry, hip_thrust) | "Do a little celebration." It also gestures on its own while replying; gestures are bigger when it is in a good mood. |
| Something to be remembered | `remember` | "Always remember I take my coffee black." *Always* makes a standing note that goes into every reply and is never pruned. A changed preference rewrites the old note instead of piling up beside it. |
| A new look | `change_look`, `revert_look`, `unlock_look` | "Look like a wizard." / "Go back to version 1." / "You may change your look again." An imported model is kept until you free it. |
| Another language | `set_language`, `get_language`, `auto_language`, `set_user_gender` | "Talk to me in Spanish." / "Go back to detecting my language." |
| Another character | `list_personalities`, `load_personality`, `save_personality`, `create_personality` | "Load personality Pip." Loading saves the active one first and takes a short while. |
| A multi-step job done in the background | `start_task`, `task_status`, `cancel_task` | The companion looks busy while a helper works, and you can keep talking. Stop it by asking, or on the [Skills page](03-companion-pages.md#skills). |
| A transcript | `transcribe_audio` | "Transcribe /home/me/meeting.wav." (on Windows, give a path such as `C:\Users\me\meeting.wav`) |

Skills you import (see [Skills](03-companion-pages.md#skills)) are added to this list once enabled. Anything that touches your files or the network asks first, and runs in a sandbox: Bubblewrap on Linux, and an AppContainer with a Job Object on Windows. On Windows a skill that needs a Unix shell or Unix-only tools is refused at import (with the reason shown) unless you have set up and allowed WSL2; skills that run on Windows import normally. If a sandbox is not available on the machine, imported skills are switched off and the Admin app says so; the built-in skills above keep working.

## Pinned notes from the command line

Pinned notes can also be managed without the Admin app: `python -m brain.personality.pins list` shows them, and `pin` / `unpin <id>` changes them.

## It has moods and a personality

Each reply changes its **mood** (energy, valence, stress), which decays back to its resting point over time. Periodically it **reflects** on recent conversations and nudges its **traits** a few points at most, so it drifts slowly rather than swinging. You can watch both on the [Mood timeline](03-companion-pages.md#mood-timeline), and set where a character starts on the [Personalities page](03-companion-pages.md#personalities).
