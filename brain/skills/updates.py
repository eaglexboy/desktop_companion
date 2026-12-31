"""Finding installed skills that have a newer version at their source.

Every skill the importer installed has a `.source` file with where it came from
and which commit or version. This looks at those sources again and says, for
each skill: `current`, `update` (its own files changed upstream, not just the
repository around it), `gone` (no longer there), `unchecked` (installed by hand,
or from a place that cannot be asked) or `error`.

Nothing is installed or changed here. Applying an update goes through the
importer's two steps (`SkillImporter.preview_update`, then `install`), so an
update is looked at, scanned and confirmed like any import.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from brain.skills import hub_clawhub, importer
from brain.skills.agentskills import (
    SkillParseError,
    load_skill_dir,
    read_provenance,
)

_IGNORED = (".git", ".github", ".source")


@dataclass(frozen=True)
class Installed:
    id: str  # "source/name"
    name: str
    source: str
    directory: Path
    prov: dict

    @property
    def origin(self) -> str:
        return str(self.prov.get("origin") or "")

    @property
    def commit(self) -> str:
        return str(self.prov.get("commit") or "")

    @property
    def with_scripts(self) -> bool:
        return self.prov.get("scripts_installed") is True


def installed_skills(dest: Path) -> list[Installed]:
    """Skills under `dest/<source>/<name>/` that the importer wrote a `.source` for."""
    out = []
    if not dest.is_dir():
        return out
    for source_dir in sorted(p for p in dest.iterdir() if p.is_dir()):
        for d in sorted(p for p in source_dir.iterdir() if p.is_dir()):
            prov = read_provenance(d)
            if prov:
                out.append(
                    Installed(
                        f"{source_dir.name}/{d.name}",
                        d.name,
                        source_dir.name,
                        d,
                        prov,
                    )
                )
    return out


def content_files(directory: Path, *, with_scripts: bool) -> dict[str, bytes]:
    """The files that make up a skill, as the importer would install them:
    relative path to bytes, without `.git`, `.source` and (unless kept) `scripts/`.
    """
    ignored = _IGNORED + (() if with_scripts else ("scripts",))
    files: dict[str, bytes] = {}
    for path in sorted(directory.rglob("*")):
        rel = path.relative_to(directory)
        if rel.parts[0] in ignored or path.is_symlink() or not path.is_file():
            continue
        files[rel.as_posix()] = path.read_bytes()
    return files


def content_hash(files: dict[str, bytes]) -> str:
    h = hashlib.sha256()
    for name in sorted(files):
        h.update(name.encode() + b"\0" + hashlib.sha256(files[name]).digest())
    return h.hexdigest()


def diff_files(
    old: dict[str, bytes], new: dict[str, bytes]
) -> dict[str, list[str]]:
    return {
        "added": sorted(set(new) - set(old)),
        "removed": sorted(set(old) - set(new)),
        "changed": sorted(n for n in set(old) & set(new) if old[n] != new[n]),
    }


def find_in_repo(root: Path, skill: Installed) -> Path | None:
    """The directory in a fresh clone that is this installed skill: same
    name and category; failing that, the only skill of that name."""
    category = str(skill.prov.get("category") or "")
    same_name = []
    for d in importer.find_skill_dirs(root):
        try:
            if load_skill_dir(d).name != skill.name:
                continue
        except (SkillParseError, OSError, UnicodeDecodeError):
            continue
        cat = (
            d.parent.relative_to(root).as_posix()
            if d != root and d.parent != root
            else ""
        )
        if cat == category:
            return d
        same_name.append(d)
    return same_name[0] if len(same_name) == 1 else None


def ls_remote(url: str) -> str:
    """The commit a repository's HEAD is at, without cloning it."""
    if not url.startswith("https://"):
        raise ValueError("only https:// repositories are accepted")
    env = {
        k: v
        for k, v in os.environ.items()
        if k in {"PATH", "HOME", "LANG", "SSL_CERT_FILE", "SSL_CERT_DIR"}
    }
    env["GIT_TERMINAL_PROMPT"] = "0"
    out = subprocess.run(
        [
            "git",
            "-c",
            "protocol.allow=never",
            "-c",
            "protocol.https.allow=always",
            "ls-remote",
            "--",
            url,
            "HEAD",
        ],
        check=True,
        env=env,
        timeout=60,
        capture_output=True,
        text=True,
    )
    return out.stdout.split()[0] if out.stdout.strip() else ""


def hub_ref(origin: str) -> tuple[str, str] | None:
    """(owner, slug) of a ClawHub skill page address, else None."""
    prefix = hub_clawhub.BASE + "/"
    if not origin.startswith(prefix):
        return None
    parts = origin[len(prefix) :].split("/")
    if len(parts) == 3 and parts[1] == "skills":
        try:
            return hub_clawhub.split_ref(f"{parts[0]}/{parts[2]}")
        except hub_clawhub.HubError:
            return None
    return None


def _row(s: Installed, status: str, reason: str = "", latest: str = "") -> dict:
    return {
        "id": s.id,
        "name": s.name,
        "source": s.source,
        "origin": s.origin,
        "installed": (
            s.commit[:12] if not s.commit.startswith("clawhub:") else s.commit
        ),
        "latest": latest,
        "status": status,
        "reason": reason,
    }


def check(
    dest: Path,
    *,
    hub: hub_clawhub.ClawHub | None = None,
    remote: Callable[[str], str] = ls_remote,
    fetch: Callable[[str, Path], str] = importer.fetch_git,
    only: list[str] | None = None,
) -> list[dict]:
    """The state of every installed skill (or just those in `only`)."""
    hub = hub or hub_clawhub.ClawHub()
    skills = [s for s in installed_skills(dest) if only is None or s.id in only]
    rows: list[dict] = []
    by_origin: dict[str, list[Installed]] = {}
    for s in skills:
        ref = hub_ref(s.origin)
        if ref is not None:
            try:
                latest = hub.latest_version(ref[1], ref[0])
            except hub_clawhub.HubError as exc:
                rows.append(_row(s, "error", str(exc)))
                continue
            if latest is None:
                rows.append(_row(s, "gone", "ClawHub no longer lists it"))
            elif f"clawhub:{latest}" != s.commit:
                rows.append(_row(s, "update", latest=f"clawhub:{latest}"))
            else:
                rows.append(_row(s, "current", latest=s.commit))
        elif s.origin.startswith("https://") and s.commit:
            by_origin.setdefault(s.origin, []).append(s)
        else:
            rows.append(
                _row(
                    s,
                    "unchecked",
                    "installed from a folder or by hand: no source to ask",
                )
            )
    for origin, group in by_origin.items():
        try:
            head = remote(origin)
        except (subprocess.SubprocessError, ValueError, OSError) as exc:
            reason = "the repository could not be reached"
            if "could not read Username" in str(
                getattr(exc, "stderr", "") or exc
            ):
                reason = "the repository was not found, or needs a login"
            rows += [_row(s, "error", reason) for s in group]
            continue
        if head and all(s.commit == head for s in group):
            rows += [_row(s, "current", latest=head[:12]) for s in group]
            continue
        # The repository has moved on; look at whether each skill's own files did.
        work = Path(tempfile.mkdtemp(prefix="deskmate-skill-update-"))
        try:
            try:
                new_commit = fetch(origin, work / "repo")
            except (subprocess.SubprocessError, ValueError, OSError):
                rows += [
                    _row(s, "error", "the repository could not be fetched")
                    for s in group
                ]
                continue
            for s in group:
                found = find_in_repo(work / "repo", s)
                if found is None:
                    rows.append(_row(s, "gone", "no longer in the repository"))
                    continue
                new = content_hash(
                    content_files(found, with_scripts=s.with_scripts)
                )
                old = content_hash(
                    content_files(s.directory, with_scripts=s.with_scripts)
                )
                rows.append(
                    _row(
                        s,
                        "update" if new != old else "current",
                        latest=new_commit[:12],
                    )
                )
        finally:
            shutil.rmtree(work, ignore_errors=True)
    rows.sort(
        key=lambda r: (
            {"update": 0, "error": 1, "gone": 2}.get(r["status"], 3),
            r["id"],
        )
    )
    return rows
