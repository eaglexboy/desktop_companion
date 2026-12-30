"""Whether a skill can run on Windows, or needs a real Unix shell
(docs/ADR_WINDOWS_PORT.md, "Skills that need Linux").

One check, used wherever a skill is imported, updated or loaded, so the three
possible answers -- **runs on Windows**, **needs Linux**, **cannot tell** --
are never computed two different ways. Nothing here reads a skill's own
scripts.sh or runs anything; it only looks at text.

Signs of needing Linux, per the ADR: a shell script, or a script whose first
line names `sh`/`bash`; shell syntax or Unix-only commands in the
instructions' own fenced command blocks; Unix paths; a platform the skill
declares for itself. Declaring the `Bash` tool in `allowed-tools` is *not* a
sign by itself -- a cross-platform command-line program does that too, so
`allowed_tools` is never consulted here.

A wrong "runs on Windows" fails safely elsewhere (the run happens in
AppContainer and errors); a wrong "needs Linux" would needlessly block a
skill, so evidence here is kept to signals a human would also point to.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from brain.skills.agentskills import AgentSkill

Category = Literal["windows_ok", "needs_linux", "unknown"]

MAX_FILES = 40
MAX_FILE_BYTES = 200_000
_SCRIPT_SUFFIXES = {".sh", ".bash", ".zsh"}
_SHEBANG_RE = re.compile(r"^#!.*\b(?:ba|z)?sh\b")

_FENCE_RE = re.compile(r"```([a-zA-Z0-9_+-]*)\n(.*?)```", re.DOTALL)
_SHELL_LANGS = {"bash", "sh", "shell", "zsh", "console"}

# Commands and paths that only mean something on a Unix box. Kept to names
# that are unambiguous, not to generic punctuation (`&&`/`||` work in both
# cmd.exe and PowerShell 7+, so they prove nothing on their own).
_UNIX_COMMANDS = re.compile(
    r"(?:^|[\s;|&])(?:sudo|apt-get|apt|dpkg|yum|dnf|pacman|brew|systemctl|"
    r"chmod|chown|ldconfig|useradd|groupadd|mount|umount|lsattr|modprobe)\b"
)
_UNIX_PATH_RE = re.compile(
    r"(?<![:/\w])/(?:usr|etc|home|var|opt|bin|sbin|lib|proc|sys|tmp)/[\w./-]*"
)
_WEAK_UNIX_HINTS = re.compile(
    r"(?:^|[\s;|&])(?:grep|awk|sed|ls|chmod|rsync|cron|crontab)\b"
)
_SHEBANG_IN_TEXT_RE = re.compile(r"#!\s*/\S*\b(?:ba|z)?sh\b")

_DECLARES_LINUX_ONLY = re.compile(
    r"\b(?:linux|unix|posix)\b.*\bonly\b|\bonly\b.*\b(?:linux|unix|posix)\b",
    re.IGNORECASE,
)
_MENTIONS_WINDOWS = re.compile(r"\bwindows\b", re.IGNORECASE)
_MENTIONS_LINUX_OR_UNIX = re.compile(
    r"\b(?:linux|unix|macos|darwin)\b", re.IGNORECASE
)


@dataclass(frozen=True)
class PlatformNeed:
    category: Category
    evidence: tuple[str, ...] = ()


def _script_files(skill: AgentSkill) -> list[tuple[str, str]]:
    if skill.path is None:
        return []
    out: list[tuple[str, str]] = []
    seen = 0
    for path in sorted(skill.path.rglob("*")):
        if seen >= MAX_FILES:
            break
        if path.is_symlink() or not path.is_file() or ".git" in path.parts:
            continue
        try:
            if path.stat().st_size > MAX_FILE_BYTES:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        out.append((path.relative_to(skill.path).as_posix(), text))
        seen += 1
    return out


def _declared_platform(skill: AgentSkill) -> str | None:
    """A platform the skill states for itself, or None if it says nothing."""
    declared = str(skill.metadata.get("deskmate.platform", "")).strip().lower()
    if declared:
        return declared
    compat = skill.compatibility.strip()
    if not compat:
        return None
    mentions_linux = bool(_MENTIONS_LINUX_OR_UNIX.search(compat))
    mentions_windows = bool(_MENTIONS_WINDOWS.search(compat))
    if mentions_linux and not mentions_windows:
        return "linux"
    return None


def classify(skill: AgentSkill) -> PlatformNeed:
    """What this skill needs, from its instructions and files alone."""
    evidence: list[str] = []

    declared = _declared_platform(skill)
    if declared in ("linux", "unix", "macos", "darwin"):
        evidence.append(f"declares its platform as {declared!r}")
        return PlatformNeed("needs_linux", tuple(evidence))

    weak_hits: list[str] = []
    for rel, text in _script_files(skill):
        first_line = text.splitlines()[0] if text.splitlines() else ""
        if _SHEBANG_RE.match(first_line.strip()):
            evidence.append(
                f"{rel} starts with a shell shebang ({first_line.strip()!r})"
            )
        elif any(rel.endswith(suf) for suf in _SCRIPT_SUFFIXES):
            # The extension alone is common as a placeholder in a skill's own
            # examples and proves nothing about the content -- a real `.sh`
            # script that actually needs a shell almost always says so with a
            # shebang, caught above. Kept as weak evidence, not a conclusion.
            weak_hits.append(f"{rel} has a shell-script extension")
    if evidence:
        return PlatformNeed("needs_linux", tuple(evidence))

    body = skill.description + "\n" + skill.body
    strong_hits: list[str] = []

    for lang, content in _FENCE_RE.findall(body):
        lang = lang.lower()
        if lang in _SHELL_LANGS:
            strong_hits.append(f"a {lang!r} command block in the instructions")
            continue
        if _SHEBANG_IN_TEXT_RE.search(content):
            strong_hits.append(
                "a command block whose first line is a shell shebang"
            )
            continue
        unix_cmd = _UNIX_COMMANDS.search(content)
        if unix_cmd:
            strong_hits.append(
                f"{unix_cmd.group(0).strip()!r} in a command block"
            )
            continue
        unix_path = _UNIX_PATH_RE.search(content)
        if unix_path:
            strong_hits.append(
                f"the Unix path {unix_path.group(0)!r} in a command block"
            )
            continue
        if _WEAK_UNIX_HINTS.search(content):
            weak_hits.append("a Unix-flavoured command name in a command block")

    if _DECLARES_LINUX_ONLY.search(body):
        strong_hits.append("the instructions say this is Linux/Unix-only")

    if strong_hits:
        evidence.extend(dict.fromkeys(strong_hits))
        return PlatformNeed("needs_linux", tuple(evidence))

    if weak_hits:
        evidence.extend(dict.fromkeys(weak_hits))
        return PlatformNeed("unknown", tuple(evidence))
    if _UNIX_PATH_RE.search(body) or _WEAK_UNIX_HINTS.search(body):
        evidence.append(
            "mentions Unix-flavoured commands or paths outside a command block"
        )
        return PlatformNeed("unknown", tuple(evidence))

    return PlatformNeed("windows_ok", ())


def wsl2_allowed() -> bool:
    """Whether the user has turned WSL2 execution on (`[skills] wsl2_allowed`,
    set from the Admin app -- docs/ADR_WINDOWS_PORT.md §2.5, phase 9). Kept as
    its own function, injectable the same way `sandbox_available` is, so
    callers do not need to change again.

    This is the user's own permission only, not whether WSL2 is actually set
    up and working: that needs an real check (spawning `wsl.exe`), too slow
    for every skill-list build, which calls this. `brain.skills.sandbox_wsl2`'s
    `WSL2SandboxRunner` re-checks readiness, and fails closed, every time a
    run is actually attempted -- the same "fails safely" shape this module's
    own `classify()` already has for an ambiguous skill."""
    from brain.config import get_settings

    return get_settings().skills.wsl2_allowed


@dataclass(frozen=True)
class Decision:
    need: PlatformNeed
    blocked: bool
    reason: str  # why blocked, or "" if not


def decide(
    skill: AgentSkill,
    *,
    is_windows: bool,
    wsl2_allowed: bool,
) -> Decision:
    """Whether `skill` may be imported/run here, given the host and whether
    the user has allowed WSL2 (always False until phase 9 exists). Off
    Windows this never blocks: the host already is (or acts like) Linux."""
    need = classify(skill)
    if not is_windows or need.category != "needs_linux":
        return Decision(need, False, "")
    if wsl2_allowed:
        return Decision(need, False, "")
    reason = (
        "needs Linux ("
        + "; ".join(need.evidence)
        + "); not available without WSL2"
    )
    return Decision(need, True, reason)
