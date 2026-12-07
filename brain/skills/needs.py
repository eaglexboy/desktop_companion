"""What an installed skill needs from the person who installs it: the
environment variables it reads (a key, an address) and where to say what they
are.

A skill can say so itself, and a few ecosystems do:

* `metadata: {deskmate.env: "NAME, OTHER?"}` -- ours (`?` = optional);
* OpenClaw's `metadata.openclaw.requires.env` and `primaryEnv`.

Most skills say nothing, so the files of the skill (its instructions, rules,
scripts, README) are also searched for names that look like settings
(`FIRECRAWL_API_KEY`, `..._URL`, `..._TOKEN`). Those are *suggestions*: shown as
found, never required, and the person decides what to set. Nothing here reads
a value or runs anything.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any

from brain.skills.agentskills import AgentSkill

NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
_SUFFIXES = (
    "API_KEY|API_URL|API_TOKEN|API_SECRET|ACCESS_TOKEN|AUTH_TOKEN|BASE_URL|"
    "TOKEN|SECRET|PASSWORD|KEY|URL|HOST|ENDPOINT"
)
_FOUND = re.compile(rf"\b[A-Z][A-Z0-9]+(?:_[A-Z0-9]+)*_(?:{_SUFFIXES})\b")
_SECRET = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|PASS\b")
_TEXT_SUFFIXES = {
    ".md",
    ".markdown",
    ".txt",
    ".rst",
    ".sh",
    ".py",
    ".js",
    ".ts",
    ".json",
    ".toml",
    ".yaml",
    ".yml",
    ".example",
    ".env",
}
MAX_FILES = 40
MAX_FILE_BYTES = 200_000
MAX_FOUND = 12

# Names that change how a program starts or reaches the network: never a setting.
_BLOCKED_EXACT = {
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "PWD", "OLDPWD", "IFS", "TMPDIR",
    "TERM", "LANG", "ENV", "DISPLAY", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
    "NO_PROXY", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
}  # fmt: skip
_BLOCKED_PREFIX = (
    "LD_", "DYLD_", "XDG_", "DBUS_", "PYTHON", "NODE_", "BASH_", "GIT_", "SSL_",
    "LC_", "DESKMATE_",
)  # fmt: skip


def name_problem(name: str) -> str:
    """Why `name` may not be a setting, or ''."""
    if not NAME_RE.match(name):
        return "a name is capital letters, digits and underscores, starting with a letter"
    lowered = name.upper()
    if lowered in _BLOCKED_EXACT or lowered.startswith(_BLOCKED_PREFIX):
        return f"{name} changes how programs start or connect, so it cannot be set for a skill"
    return ""


def is_secret(name: str) -> bool:
    return bool(_SECRET.search(name))


@dataclass(frozen=True)
class Need:
    name: str
    secret: bool
    required: bool
    origin: str  # "declared" or "found in <file>"


def _declared(skill: AgentSkill) -> list[Need]:
    out: dict[str, Need] = {}

    def add(name: Any, required: bool, origin: str) -> None:
        name = str(name).strip()
        if not name or name_problem(name):
            return
        old = out.get(name)
        out[name] = Need(
            name,
            is_secret(name),
            required or (old.required if old else False),
            origin,
        )

    ours = skill.metadata.get("deskmate.env", "")
    for part in re.split(r"[,\s]+", str(ours)):
        if part:
            add(
                part.rstrip("?"),
                not part.endswith("?"),
                "declared by the skill",
            )
    claw = skill.metadata.get("openclaw")
    if isinstance(claw, dict):
        requires = claw.get("requires")
        names = requires.get("env") if isinstance(requires, dict) else None
        for name in names if isinstance(names, list) else []:
            add(name, True, "declared by the skill (openclaw)")
        if claw.get("primaryEnv"):
            add(claw["primaryEnv"], True, "declared by the skill (openclaw)")
    return list(out.values())


def _texts(skill: AgentSkill) -> list[tuple[str, str]]:
    found = [("SKILL.md", f"{skill.description}\n{skill.body}")]
    if skill.path is None:
        return found
    seen = 0
    for path in sorted(skill.path.rglob("*")):
        if seen >= MAX_FILES:
            break
        rel = path.relative_to(skill.path)
        if (
            path.is_symlink()
            or not path.is_file()
            or rel.name in ("SKILL.md", ".source")
            or (
                path.suffix.lower() not in _TEXT_SUFFIXES
                and path.name != ".env.example"
            )
            or ".git" in rel.parts
        ):
            continue
        try:
            if path.stat().st_size > MAX_FILE_BYTES:
                continue
            found.append(
                (
                    rel.as_posix(),
                    path.read_text(encoding="utf-8", errors="replace"),
                )
            )
            seen += 1
        except OSError:
            continue
    return found


def needs_of(
    skill: AgentSkill,
    extra: tuple[tuple[str, str], ...] = (),
    hints: tuple[str, ...] = (),
) -> list[Need]:
    """Declared needs first, then names found in the skill's files, in `extra`
    texts (e.g. the repository's README) and, as noted at install, `hints`."""
    needs = {n.name: n for n in _declared(skill)}
    for name in hints:
        if name not in needs and not name_problem(str(name)):
            needs[name] = Need(
                name,
                is_secret(name),
                False,
                "found in the repository when installed",
            )
    for where, text in (*_texts(skill), *extra):
        for name in dict.fromkeys(_FOUND.findall(text)):
            if len(needs) >= MAX_FOUND + len(_declared(skill)):
                break
            if name in needs or name_problem(name):
                continue
            needs[name] = Need(
                name, is_secret(name), False, f"found in {where}"
            )
    return list(needs.values())


def needs_json(
    skill: AgentSkill,
    extra: tuple[tuple[str, str], ...] = (),
    hints: tuple[str, ...] = (),
) -> list[dict]:
    return [asdict(n) for n in needs_of(skill, extra, hints)]


def found_names(text: str) -> list[str]:
    """Names in `text` that look like settings."""
    return [
        n for n in dict.fromkeys(_FOUND.findall(text)) if not name_problem(n)
    ][:MAX_FOUND]
