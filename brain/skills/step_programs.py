"""Which programs a command starts, for "Always allow grep" on a step question.

At high oversight a task asks before each step that runs a command. The user may
say that a program is not to be asked about again (for that skill). That only
works if every program a command starts is known, so this reads a command and a
`bash -c` line strictly: anything it cannot be certain of means "ask". It is not
what keeps a command harmless; the sandbox is. A step with network access or a
change outside the task's folder is asked about whatever its programs.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

# Allowing one of these would allow anything: never offered.
_RUNS_ANYTHING = frozenset(
    {
        "bash", "sh", "dash", "zsh", "fish", "ksh", "busybox", "eval", "exec", "source", ".",
        "command", "builtin", "env", "xargs", "sudo", "su", "doas", "nohup", "timeout", "nice",
        "ionice", "setsid", "stdbuf", "time", "watch", "parallel", "flock", "chroot", "unshare",
        "systemd-run", "node", "deno", "bun", "npm", "npx", "pnpm", "yarn", "pip", "pip3",
        "pipx", "uv", "uvx", "ruby", "gem", "perl", "php", "lua", "make", "docker", "podman",
        "flatpak", "snap", "apt", "apt-get", "ssh",
        # words of the shell itself
        "if", "then", "elif", "else", "fi", "for", "while", "until", "do", "done", "case",
        "esac", "select", "function", "trap", "!", "[[", "{", "}",
    }
)  # fmt: skip
_VERSIONED = re.compile(r"^(python|perl|ruby|node|php|lua|pip)[\d.]*$")
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.+-]*$|^\[$")
_SHELLS = frozenset({"bash", "sh"})
_REDIRECT = re.compile(r"\d?(>>|>|<)(&\d)?")


def _may_be_listed(name: str) -> bool:
    return (
        bool(_NAME.match(name))
        and name not in _RUNS_ANYTHING
        and not _VERSIONED.match(name)
    )


def _line_programs(line: str) -> list[str] | None:
    """The first word of each command in a shell line, or None if the line uses
    anything that could start a program this would not see."""
    words: list[tuple[str, str]] = []  # (kind, text): "word", "next", "to"
    word: str | None = None
    quote = ""
    i = 0

    def end() -> None:
        nonlocal word
        if word is not None:
            words.append(("word", word))
            word = None

    while i < len(line):
        c = line[i]
        if quote == "'":
            if c == "'":
                quote = ""
            else:
                word = (word or "") + c
        elif quote == '"':
            if c in "$`":
                return None
            if c == "\\" and i + 1 < len(line):
                i += 1
                word = (word or "") + line[i]
            elif c == '"':
                quote = ""
            else:
                word = (word or "") + c
        elif c in "'\"":
            quote = c
            word = word or ""
        elif c == "\\":
            if i + 1 >= len(line) or line[i + 1] == "\n":
                return None
            i += 1
            word = (word or "") + line[i]
        elif c in "$`(){}" or (c == "#" and word is None):
            return None
        elif c in " \t":
            end()
        elif c in ";\n|":
            end()
            words.append(("next", c))
        elif c == "&":
            if line[i : i + 2] != "&&":
                return None  # run in the background
            end()
            words.append(("next", "&&"))
            i += 1
        elif c in "<>":
            if word is not None and word.isdigit():
                word = None  # the 2 of `2>file`
            end()
            match = _REDIRECT.match(line, i)
            if match is None or line[i : i + 2] == "<<":
                return None
            if not match[2]:
                words.append(("to", match[1]))  # the next word is its file
            i = match.end() - 1
        else:
            word = (word or "") + c
        i += 1
    if quote:
        return None
    end()
    programs: list[str] = []
    starts, skip = True, False
    for kind, text in words:
        if kind == "next":
            starts = True
        elif kind == "to":
            skip = True
        elif skip:
            skip = False
        elif starts:
            programs.append(text)
            starts = False
    return programs


def programs_of(command: Sequence[str]) -> tuple[str, ...]:
    """The programs `command` starts, if all of them are certain and each may be
    on a list; else nothing."""
    if not command:
        return ()
    if command[0] in _SHELLS:
        if len(command) != 3 or command[1] != "-c":
            return ()
        found = _line_programs(command[2])
    else:
        found = [command[0]]
    if not found or not all(_may_be_listed(name) for name in found):
        return ()
    return tuple(dict.fromkeys(found))
