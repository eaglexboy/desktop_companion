"""Which files a command would run, among those the companion wrote itself.

A command is a list of strings started directly, so what it runs can be read off it: the program, the
script an interpreter is given, and what a shell is told to run with `-c`. A file in the companion's own
folder or in a task's scratch folder is one it wrote, and running it needs the user's approval
(brain/agents/loop.py). This reads a command as the sandbox would start it; it is not the sandbox, which
stays what limits the damage: a command can still build code from text and run it, and the same goes for
any skill's commands.
"""

from __future__ import annotations

import os
import shlex

from brain.skills.sandbox import SANDBOX_HOME, SANDBOX_SCRATCH

PLACES = (SANDBOX_HOME + "/", SANDBOX_SCRATCH + "/")
SHELLS = frozenset({"bash", "sh", "dash", "zsh", "ksh", "fish"})
INTERPRETERS = SHELLS | frozenset(
    {
        "python", "python3", "python2", "node", "nodejs", "deno", "bun",
        "perl", "ruby", "php", "lua", "luajit", "rscript", "pwsh",
        "powershell", "tclsh", "awk", "gawk", "mawk", "make",
    }
)  # fmt: skip
# Run another command given after their own options and values.
WRAPPERS = frozenset(
    {"env", "nice", "nohup", "time", "timeout", "command", "exec", "stdbuf", "xargs", "setsid"}
)  # fmt: skip
# What an interpreter is given in place of a file: code on the command line.
CODE_FLAGS = frozenset(
    {"-c", "-e", "-E", "-r", "--eval", "--command", "-command"}
)
# In code, words that run or load what a path names; a path in code without one is only data.
RUNS = (
    "exec", "eval", "runpy", "subprocess", "system", "popen", "spawn", "importlib",
    "require(", "dlopen", "ctypes", "fork", "source",
)  # fmt: skip
MAX_DEPTH = 4


def _base(program: str) -> str:
    name = os.path.basename(program).lower()
    for suffix in (".exe",):
        name = name.removesuffix(suffix)
    # python3.12, node20 ...
    stem = name.rstrip("0123456789.")
    return stem if stem in INTERPRETERS else name


def _ours(text: str) -> bool:
    return text.startswith(PLACES)


def files_run(command: list[str], _depth: int = 0) -> list[str]:
    """The paths, among those of files the companion may have written, that `command` would run."""
    if not command or _depth > MAX_DEPTH:
        return []
    program, rest = command[0], command[1:]
    found: list[str] = []
    if _ours(program):
        found.append(program)
    kind = _base(program)
    if kind in WRAPPERS:
        # skip options, VAR=value words and a duration; what is left is a command
        i = 0
        while i < len(rest) and (
            rest[i].startswith("-")
            or "=" in rest[i]
            or rest[i].replace(".", "").rstrip("smhd").isdigit()
        ):
            i += 1
        return found + files_run(rest[i:], _depth + 1)
    if kind in INTERPRETERS:
        found += _interpreted(kind, rest, _depth)
    return list(dict.fromkeys(found))


def _interpreted(kind: str, args: list[str], depth: int) -> list[str]:
    found: list[str] = []
    skip = False
    for i, arg in enumerate(args):
        if skip:
            skip = False
            continue
        if arg in CODE_FLAGS and i + 1 < len(args):
            found += _code(kind, args[i + 1], depth)
            skip = True
            continue
        if arg in ("-f", "--file", "-File", "-file", "-m") and i + 1 < len(
            args
        ):
            if arg != "-m" and _ours(args[i + 1]):
                found.append(args[i + 1])
            skip = True
            continue
        if arg.startswith("-"):
            continue
        # the first word that is not an option is the script (or, for make, a target)
        if _ours(arg):
            found.append(arg)
        break
    return found


def _code(kind: str, code: str, depth: int) -> list[str]:
    """Code given on the command line: a shell's is read command by command; another language's is run
    only if it names one of our paths next to a word that runs or loads things.
    """
    if not any(place in code for place in PLACES):
        return []
    if kind in SHELLS:
        found: list[str] = []
        try:
            words = shlex.shlex(code, posix=True, punctuation_chars=True)
            words.whitespace_split = True
            tokens = list(words)
        except ValueError:
            return _words(code)
        segment: list[str] = []
        for token in [*tokens, ";"]:
            if token and set(token) <= set(";&|()\n"):
                if segment:
                    if segment[0] in (".", "source") and len(segment) > 1:
                        segment = segment[1:2]
                        if _ours(segment[0]):
                            found.append(segment[0])
                    else:
                        found += files_run(segment, depth + 1)
                segment = []
            else:
                segment.append(token)
        return found
    return _words(code)


def _words(code: str) -> list[str]:
    lowered = code.lower()
    if not any(word in lowered for word in RUNS):
        return []
    found = []
    for token in (
        code.replace("'", " ")
        .replace('"', " ")
        .replace("(", " ")
        .replace(")", " ")
        .split()
    ):
        if _ours(token):
            found.append(token.rstrip(",;"))
    return found


AWKS = frozenset({"awk", "gawk", "mawk"})


def _code_flag(arg: str) -> bool:
    """An option that gives the program as text: -c, -e, -r, --eval, or a group of short options ending in
    one, as in perl's -pe or bash's -ec."""
    if arg in CODE_FLAGS:
        return True
    return (
        len(arg) > 2
        and arg[0] == "-"
        and arg[1] != "-"
        and arg[1:].isalpha()
        and arg[-1] in "ceEr"
    )


def runs_inline_code(command: list[str], _depth: int = 0) -> bool:
    """Whether the command gives an interpreter a program as text (python3 -c, bash -c, node -e, an awk
    program ...), however it is wrapped. Such code is never run by the companion on its own: a program is
    written to its folder first, where the user can read it, and run only once approved.
    """
    if not command or _depth > MAX_DEPTH:
        return False
    kind, rest = _base(command[0]), command[1:]
    if kind in WRAPPERS:
        i = 0
        while i < len(rest) and (
            rest[i].startswith("-")
            or "=" in rest[i]
            or rest[i].replace(".", "").rstrip("smhd").isdigit()
        ):
            i += 1
        return runs_inline_code(rest[i:], _depth + 1)
    if kind not in INTERPRETERS:
        return False
    if kind in AWKS:
        return not any(a in ("-f", "--file") for a in rest) and any(
            not a.startswith("-") for a in rest
        )
    return any(_code_flag(a) for a in rest)
