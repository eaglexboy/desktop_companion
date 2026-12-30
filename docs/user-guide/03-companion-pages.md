# 3. Companion pages

## Thinking

![The Thinking page](../images/admin/thinking.png)

A live feed of cards, one per thing you said. Each card shows the prompt it was given (collapsed), which model pool the router chose and why, each model call with its latency and token counts, the **raw response** exactly as the model returned it next to what was finally said (with a word diff), the skills it ran (**Did:**) or refused (**Refused:**), and the spoken reply. Reflection runs appear as their own cards; **Background events** also shows placement moves and mood shifts, and **Clear** empties the feed. If a reply was not the expected structure, the card flags it.

Reasoning is off by default; the page tells you how to switch it on (`reasoning = true` under `[llm.local]`) and warns that replies get slower.

## Mood timeline

![Mood over time](../images/admin/timeline-mood.png)

Valence, energy and stress over a range you choose (1 hour to 30 days), with a strip along the bottom naming the feeling (neutral, excited, …) at each moment. Switch the first selector to **Traits** to see slow personality drift instead; **Table** shows the numbers.

![Trait drift over time](../images/admin/timeline-traits.png)

## Chat & memory

![Recent chat and memory notes](../images/admin/chat-and-memory.png)

**Recent chat** is the stored conversation, including the language and which model answered each reply; expand *raw response* to see what the model actually wrote. **Memory notes** are what it keeps about you. Notes marked *(always remembered)* are your standing preferences, put into every reply.

## Skills

![The Skills page](../images/admin/skills.png)

The table lists every skill the companion has (what it does, its arguments, whether it is enabled, and how often it was used, failed or was refused). Below it:

* **Tasks**: jobs handed to a background helper. While one works the companion looks busy; you can keep talking to it, and stop a job here.
* **Saved permissions**: what skills may do without asking because you chose *Always allow*. **Revoke** makes it ask again. Permissions can only be given by answering the companion's question, never from this page.
* **Import skills**: paste the `https://` address of a git repository of skills (or a GitHub folder) and press **Look**: every skill is checked without installing anything, then you pick which to import. They install **disabled**, and nothing in them runs until enabled. You can also search ClawHub (suspicious skills are hidden by default) and **Check installed skills for updates**.
* **Installed Agent Skills**: third-party `SKILL.md` skills, with per-skill settings such as the API key or address it reads from its environment.
* **Recent activity** and **What the model is told**: the last skill runs, and the exact block added to the system prompt, which is the only way the model knows what it can do.

Sandboxed skills run with only the files, programs and network access they were granted. On Windows the sandbox is an AppContainer: a granted folder lets a skill open files whose names it already knows, but not browse the folder, and a skill's network connections are opened by the brain on its behalf under the same approval policy as on Linux. Skills that need Linux are listed but refused unless WSL2 is set up and allowed.

## Personalities

A personality is a saved character: its look, temperament, name, description, private memories and voice. Exactly one is active. What you have told the companion about yourself is shared by all of them.

![The personality list](../images/admin/personalities-list.png)

* **Save the companion as this** saves what it has become under a new name; **Add an empty one** makes a blank character; **Import personality** loads an exported `.zip`.
* Click a card to edit it. **Switch to …** makes it active (the old one is saved first; a new look takes about half a minute to build).
* You can also ask the companion: *"load personality Pip"*.

![The personality editor](../images/admin/personalities-editor.png)

The editor has three columns:

* **Identity**: the list name, what it calls itself, **who it is and how it talks** (written into every reply), its **model** (body), and **changing the look**: *Automatic* keeps an imported model but may change a generated look; *Locked* never changes it; *Accessories only*; *Unlocked*.
* **Temperament**: where each of the thirteen traits starts. They keep drifting with use and are saved back when you swap away.
* **Voice**: a reference audio sample (WAV, a few seconds to 60 s, at most 8 MB) and its transcript for engines that clone a voice; the **speech engines in order of preference** (the first that can speak the language of the moment is used; Piper is always the last resort); languages, fluency and code-switching for this character; and **Play preview**.

Further down: **Memory** (the character's private notes, with who can see them) and the **Delete / Export / Load / Discard changes / Save** bar. A personality without a voice sample uses the engine's own voice.

## Language

![The Language page](../images/admin/language.png)

How the companion handles languages. **Save** applies at once with no restart, and the result is kept in the deploy directory; `config.toml` is never written and stays the default you can go back to.

* **Talking in**: pin a language (the same as saying "talk to me in German"), or *Follow my language* to detect it from what you write or say.
* **The character**: home language, grammatical gender, **fluency** in other languages (below the native level it speaks them with its home accent; per-language overrides are available) and **code-switching** (0 keeps one language per reply; higher mixes languages like you do, and from 50 it switches on its own).
* **Detection and levels**: default language, the languages in use (so detected Spanish can become your regional es-mx), how many messages are considered, and the switch margin.

What it can *speak* depends on the installed voices (shown on the Overview).
