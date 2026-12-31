# Locales

One `<tag>.toml` per language (`de.toml`, `pt-br.toml`), named by its lower-case
tag. Adding or extending a language needs no code. Restart the brain to load a
change, and run `pytest brain/tests/test_locales.py brain/tests/test_messages.py`.

Copy `es.toml` as a starting point. `en.toml` has every section and explains
each one in a comment. Every section is optional.

| Top-level key | Meaning |
|---|---|
| `name`, `native_name` | Required: the name in English and in the language itself |
| `priority` | Order in which languages are tried and ties are broken |
| `codes` | Three-letter codes (`spa`) |
| `rtl` | `true` for a right-to-left script |
| `grammatical_gender` | `true` if a speaker or listener is marked for gender |
| `script` | A regex character class, for a language told apart by its script |

| Section | What it covers | Used |
|---|---|---|
| `messages` | Lines the companion says; `ask.*` permission questions and `overlay.*` text of the screen | for the turn's language; questions and screen text for the pinned or home language |
| `speech.cues` | Sounds said for `*sigh*` and the like | for the turn's language |
| `gendered_lines` | Variants of a line in `messages` by `self_*` or `user_*` gender; the plain line is the neutral one | for the turn's language |
| `user_gender` | The user saying their gender | all languages at once |
| `user_name` | How a note about the user states their name (`{name}` marks where it goes), and words that are not names | all languages at once |
| `language_names` | What speakers call other languages | all languages at once |
| `identify` | Recognising the language of typed text | all languages at once |
| `answers` | Yes, no and permission answers | all languages at once |
| `stop` | Stopping a running task | all languages at once |
| `language_request` | "Talk to me in ..." | all languages at once |
| `advance`, `revoke` | Giving and taking back permissions | all languages at once |
| `transcribe` | Asking for a transcript | all languages at once |
| `appearance` | Requests about the companion's look | all languages at once |
| `search`, other `speech` keys | Skill search, text splitting, stage directions | all languages at once |

A regional file (`es-mx`) holds only what differs from its primary language.

## Writing entries

- Plain lists (`answers`, `appearance` keywords) are lower-case words or phrases.
- Most other entries are regular expressions. Write them in single quotes
  (`'por\s+favor'`), or `'''...'''` when they contain an apostrophe, and use
  `\s+` for a space.
- "All languages at once" means an entry also applies while someone is speaking
  another language, so avoid words that mean something else elsewhere. A word
  listed as both yes and no counts as no.
- `advance` widens what a task may do. Prefer matching too little (the companion
  then just asks), and always list the language's negations.
