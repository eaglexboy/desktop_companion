"""Importing skills from a git URL in two steps, for a person at the status
page: look (clone, validate and scan every skill without installing any), then
install the ones they pick, one after another.

The clone is kept for a short while between the two steps so the second does not
fetch again, and so what is installed is exactly what was shown. All the checks
and the install itself are the importer's (`brain/skills/importer.py`); this
only holds the clone and chooses what to hand it. Only https URLs are accepted,
nothing is run, and an installed skill is still disabled until it is enabled.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from brain.skills import hub_clawhub, importer, needs, needs_linux, updates
from brain.skills.sandbox import sandbox_available

SESSION_TTL_S = 900.0
MAX_SESSIONS = 3
MAX_PICKS = 300
MAX_HUB_REFS = 20


MAX_DOC_CHARS = 60_000
MAX_DOCS = 6
MAX_LISTED_FILES = 300
_DOC_WORDS = ("readme", "install", "setup", "requirements", "usage")
_DOC_SUFFIXES = (".md", ".markdown", ".txt", ".rst", "")


def _read(path: Path) -> str:
    try:
        with path.open("rb") as f:
            return f.read(MAX_DOC_CHARS * 4 + 1).decode("utf-8", "replace")
    except OSError:
        return ""


def _doc(title: str, text: str) -> dict:
    return {
        "title": title,
        "text": text[:MAX_DOC_CHARS],
        "truncated": len(text) > MAX_DOC_CHARS,
    }


def _readme_files(directory: Path, only_readme: bool = False) -> list[Path]:
    """Files at the top of `directory` that are written for a person: a README,
    and (inside a skill) INSTALL, SETUP and the like. Not links."""
    words = _DOC_WORDS[:1] if only_readme else _DOC_WORDS
    found = []
    try:
        entries = sorted(directory.iterdir())
    except OSError:
        return []
    for path in entries:
        if path.is_symlink() or not path.is_file():
            continue
        if path.suffix.lower() in _DOC_SUFFIXES and any(
            path.stem.lower().startswith(w) for w in words
        ):
            found.append(path)
    return found[:4]


def _list_files(directory: Path) -> list[dict]:
    files: list[dict] = []
    for path in sorted(directory.rglob("*")):
        if len(files) >= MAX_LISTED_FILES:
            files.append({"path": "…", "size": 0})
            break
        if path.is_symlink() or not path.is_file():
            continue
        if ".git" in path.relative_to(directory).parts:
            continue
        try:
            size = path.stat().st_size
        except OSError:
            continue
        files.append(
            {"path": path.relative_to(directory).as_posix(), "size": size}
        )
    return files


def _repo_readme(session_dir: Path, skill_dir: Path) -> str:
    """The text of the repository's own README (only for a skill inside one)."""
    root = session_dir / "repo"
    if skill_dir == root:
        return ""
    for path in _readme_files(root, only_readme=True):
        return _read(path)[:MAX_DOC_CHARS]
    return ""


def _update_facts(old: updates.Installed, new_dir: Path, info: dict) -> dict:
    """How a fetched version differs from the installed one."""
    keep = old.with_scripts
    diff = updates.diff_files(
        updates.content_files(old.directory, with_scripts=keep),
        updates.content_files(new_dir, with_scripts=keep),
    )
    gained = sorted(
        set(info.get("dangerous_tools") or [])
        - set(old.prov.get("dangerous_tools") or [])
    )
    widened = []
    if gained:
        widened.append("it now asks for " + ", ".join(gained))
    if (
        old.prov.get("trust_tier") != "flagged"
        and info.get("tier") == "flagged"
    ):
        widened.append("it is now flagged by the scan")
    return {
        "installed_commit": old.commit,
        "installed_tier": str(old.prov.get("trust_tier") or ""),
        "files": diff,
        "changed": any(diff.values()),
        "widened": widened,
        "keeps_scripts": keep,
    }


class ImportRefused(Exception):
    """The message is shown to the person."""


@dataclass
class _Session:
    directory: Path
    origin: str
    commit: str
    label: str
    dirs: dict[str, Path]
    infos: dict[str, dict]
    expires: float
    commits: dict[str, str] | None = (
        None  # per skill, where it differs (a hub's versions)
    )
    origins: dict[str, str] | None = None
    updating: dict[str, updates.Installed] | None = (
        None  # skill id -> what is installed now
    )


class SkillImporter:
    def __init__(
        self,
        dest: Callable[[], Path],
        *,
        clock: Callable[[], float] = time.monotonic,
        fetch: Callable[..., str] = importer.fetch_git,  # (url, into[, ref])
        hub: hub_clawhub.ClawHub | None = None,
        remote: Callable[[str], str] = updates.ls_remote,
        available: Callable[[], bool] = sandbox_available,
        wsl2_allowed: Callable[[], bool] = needs_linux.wsl2_allowed,
    ) -> None:
        self._remote = remote
        self._hub = hub or hub_clawhub.ClawHub()
        self._dest = dest
        self._clock = clock
        self._fetch = fetch
        self._available = available
        self._wsl2_allowed = wsl2_allowed
        self._sessions: dict[str, _Session] = {}
        self._lock = threading.Lock()  # one fetch or install at a time

    def _drop(self, key: str) -> None:
        session = self._sessions.pop(key, None)
        if session is not None:
            shutil.rmtree(session.directory, ignore_errors=True)

    def _expire(self) -> None:
        now = self._clock()
        for key in [k for k, s in self._sessions.items() if s.expires < now]:
            self._drop(key)

    def close(self) -> None:
        with self._lock:
            for key in list(self._sessions):
                self._drop(key)

    def discard(self, preview_id: str) -> None:
        with self._lock:
            self._drop(preview_id)

    def preview(self, url: str) -> dict:
        """Clones `url` and describes every skill in it."""
        url = url.strip()
        if not url.startswith("https://") or len(url) > 300:
            raise ImportRefused("only https:// repository addresses work")
        with self._lock:
            self._expire()
            while len(self._sessions) >= MAX_SESSIONS:
                self._drop(next(iter(self._sessions)))
            directory = Path(tempfile.mkdtemp(prefix="deskmate-skill-import-"))
            url, ref, inside = importer.normalize_repo_url(url)
            try:
                commit = (
                    self._fetch(url, directory / "repo", ref)
                    if ref
                    else self._fetch(url, directory / "repo")
                )
            except subprocess.TimeoutExpired as exc:
                shutil.rmtree(directory, ignore_errors=True)
                raise ImportRefused("fetching took too long") from exc
            except (subprocess.CalledProcessError, ValueError, OSError) as exc:
                shutil.rmtree(directory, ignore_errors=True)
                detail = (getattr(exc, "stderr", None) or str(exc)).strip()
                if "could not read Username" in detail:
                    # GitHub answers this way for a repository that does not exist
                    # (or is private): there is no one to ask for a password.
                    detail = (
                        "the repository was not found, or it needs a login "
                        "(check the address; private repositories are not supported)"
                    )
                raise ImportRefused(
                    f"could not fetch it: {detail[:300]}"
                ) from exc
            return self._open(
                directory,
                url,
                commit,
                importer._label_from(url, self._dest()),
                inside=inside,
            )

    def search_hub(self, hub: str, query: str, cursor: str, safe: bool) -> dict:
        """Skills a hub lists for `query` (nothing is downloaded)."""
        if hub != hub_clawhub.LABEL:
            raise ImportRefused("unknown hub")
        try:
            return self._hub.search(query, cursor, safe_only=safe)
        except hub_clawhub.HubError as exc:
            raise ImportRefused(str(exc)) from exc

    def preview_hub(self, hub: str, refs: list[str]) -> dict:
        """Downloads the chosen hub skills and describes them like a clone."""
        if hub != hub_clawhub.LABEL:
            raise ImportRefused("unknown hub")
        refs = list(dict.fromkeys(r.strip() for r in refs if r.strip()))
        if not 1 <= len(refs) <= MAX_HUB_REFS:
            raise ImportRefused(f"choose between 1 and {MAX_HUB_REFS} skills")
        with self._lock:
            self._expire()
            while len(self._sessions) >= MAX_SESSIONS:
                self._drop(next(iter(self._sessions)))
            directory = Path(tempfile.mkdtemp(prefix="deskmate-skill-import-"))
            commits: dict[str, str] = {}
            origins: dict[str, str] = {}
            not_fetched: list[dict] = []
            for ref in refs:
                try:
                    owner, slug = hub_clawhub.split_ref(ref)
                    version = self._hub.download(
                        ref, directory / "repo" / owner / slug
                    )
                except hub_clawhub.HubError as exc:
                    not_fetched.append({"ref": ref, "reason": str(exc)})
                    continue
                commits[f"{owner}/{slug}"] = (
                    f"clawhub:{version or 'unversioned'}"
                )
                origins[f"{owner}/{slug}"] = hub_clawhub.page_url(owner, slug)
            if not commits:
                shutil.rmtree(directory, ignore_errors=True)
                raise ImportRefused(
                    "; ".join(
                        f"{n['ref']}: {n['reason']}" for n in not_fetched
                    )[:600]
                )
            out = self._open(
                directory,
                hub_clawhub.BASE,
                "clawhub",
                hub_clawhub.LABEL,
                commits=commits,
                origins=origins,
            )
            out["not_fetched"] = not_fetched
            return out

    def _open(
        self,
        directory: Path,
        origin: str,
        commit: str,
        label: str,
        *,
        commits: dict[str, str] | None = None,
        origins: dict[str, str] | None = None,
        updating: dict[str, updates.Installed] | None = None,
        inside: str = "",
    ) -> dict:
        """Describes every skill under `directory/repo` and keeps the folder
        for the install step. Called with the lock held."""
        root = directory / "repo"
        dest = self._dest()
        dirs: dict[str, Path] = {}
        infos: dict[str, dict] = {}
        skills = []
        for d in importer.find_skill_dirs(root):
            skill_id = d.relative_to(root).as_posix()
            if inside and not (
                skill_id == inside or skill_id.startswith(inside + "/")
            ):
                continue  # the address named a folder: only what is in it
            dirs[skill_id] = d
            old = (updating or {}).get(skill_id)
            if old is not None:
                # What is installed already is the point of an update, not an obstacle.
                info = importer.inspect_skill(
                    d,
                    directory / "no-such-skills-dir",
                    source=old.source,
                    wsl2_allowed=self._wsl2_allowed,
                )
                info["category"] = str(old.prov.get("category") or "")
                info["update"] = _update_facts(old, d, info)
                if info["status"] != "refused" and info["name"] != old.name:
                    info.update(
                        status="refused",
                        reason=f"its name changed to {info['name']!r}; install it as a new skill",
                    )
                elif (
                    info["status"] != "refused"
                    and not info["update"]["changed"]
                ):
                    info.update(
                        status="refused", reason="nothing in it has changed"
                    )
            else:
                info = importer.inspect_skill(
                    d, dest, source=label, wsl2_allowed=self._wsl2_allowed
                )
                info["category"] = (
                    d.parent.relative_to(root).as_posix()
                    if d != root and d.parent != root
                    else ""
                )
            info["id"] = skill_id
            if commits and skill_id in commits:
                info["version"] = commits[skill_id]
                info["origin"] = (origins or {}).get(skill_id, origin)
            infos[skill_id] = info
            skills.append(info)
        if not skills:
            shutil.rmtree(directory, ignore_errors=True)
            raise ImportRefused(
                f"no SKILL.md packages found in {inside!r} there"
                if inside
                else "no SKILL.md packages found there"
            )
        key = directory.name.removeprefix("deskmate-skill-import-")
        self._sessions[key] = _Session(
            directory,
            origin,
            commit,
            label,
            dirs,
            infos,
            self._clock() + SESSION_TTL_S,
            commits,
            origins,
            updating,
        )
        skills.sort(key=lambda s: (s["category"], s["name"]))
        return {
            "preview_id": key,
            "origin": origin,
            "commit": commit,
            "source": label,
            "skills": skills,
            "expires_in_s": SESSION_TTL_S,
            **({"kind": "update"} if updating else {}),
        }

    # --- updates --------------------------------------------------------------

    def check_updates(self) -> list[dict]:
        """Which installed skills have something newer at their source."""
        with self._lock:
            return updates.check(
                self._dest(),
                hub=self._hub,
                fetch=self._fetch,
                remote=self._remote,
            )

    def preview_update(self, ids: list[str]) -> dict:
        """Fetches the newer version of each skill in `ids` and describes it
        beside what is installed, like a preview. Installs nothing."""
        ids = list(dict.fromkeys(ids))
        if not 1 <= len(ids) <= MAX_PICKS:
            raise ImportRefused(f"choose between 1 and {MAX_PICKS} skills")
        with self._lock:
            self._expire()
            have = {s.id: s for s in updates.installed_skills(self._dest())}
            missing = [i for i in ids if i not in have]
            if missing:
                raise ImportRefused(
                    f"not an installed skill: {missing[0][:80]}"
                )
            while len(self._sessions) >= MAX_SESSIONS:
                self._drop(next(iter(self._sessions)))
            directory = Path(tempfile.mkdtemp(prefix="deskmate-skill-import-"))
            chosen: dict[str, updates.Installed] = {}
            commits: dict[str, str] = {}
            origins: dict[str, str] = {}
            not_fetched: list[dict] = []
            clones: dict[str, tuple[Path, str] | str] = {}
            for sid in ids:
                s = have[sid]
                target = directory / "repo" / s.source / s.name
                try:
                    ref = updates.hub_ref(s.origin)
                    if ref is not None:
                        version = self._hub.download(
                            f"{ref[0]}/{ref[1]}", target
                        )
                        commits[sid] = f"clawhub:{version or 'unversioned'}"
                    elif s.origin.startswith("https://"):
                        if s.origin not in clones:
                            try:
                                n = len(clones)
                                clones[s.origin] = (
                                    directory / f"clone{n}",
                                    self._fetch(
                                        s.origin, directory / f"clone{n}"
                                    ),
                                )
                            except (
                                subprocess.SubprocessError,
                                ValueError,
                                OSError,
                            ) as exc:
                                clones[s.origin] = (
                                    f"could not fetch it: {str(exc)[:200]}"
                                )
                        got = clones[s.origin]
                        if isinstance(got, str):
                            raise ImportRefused(got)
                        found = updates.find_in_repo(got[0], s)
                        if found is None:
                            raise ImportRefused(
                                "it is no longer in the repository"
                            )
                        shutil.copytree(
                            found,
                            target,
                            symlinks=True,
                            ignore=shutil.ignore_patterns(".git", ".github"),
                        )
                        commits[sid] = got[1]
                    else:
                        raise ImportRefused("it has no source to update from")
                except (ImportRefused, hub_clawhub.HubError) as exc:
                    not_fetched.append({"ref": sid, "reason": str(exc)})
                    continue
                origins[sid] = s.origin
                chosen[sid] = s
            if not chosen:
                shutil.rmtree(directory, ignore_errors=True)
                raise ImportRefused(
                    "; ".join(
                        f"{n['ref']}: {n['reason']}" for n in not_fetched
                    )[:600]
                )
            # the skill's id in the list is its installed id, whatever the repository calls its folder
            for clone in {
                c[0] for c in clones.values() if not isinstance(c, str)
            }:
                shutil.rmtree(clone, ignore_errors=True)
            out = self._open(
                directory,
                "updates",
                "",
                "updates",
                commits=commits,
                origins=origins,
                updating=chosen,
            )
            out["not_fetched"] = not_fetched
            return out

    def detail(self, preview_id: str, skill_id: str) -> dict:
        """Everything about one skill of a shown list: what the table row has,
        the rest of its frontmatter, its files, and the text a person reads to
        learn what it needs beyond variables (its instructions, any README,
        INSTALL or SETUP file in it, and the repository's README). Nothing is
        run; the text is shown, never interpreted."""
        with self._lock:
            self._expire()
            session = self._sessions.get(preview_id)
            if session is None:
                raise ImportRefused(
                    "that list has expired; look at the repository again"
                )
            session.expires = self._clock() + SESSION_TTL_S
            directory = session.dirs.get(skill_id)
            if directory is None:
                raise ImportRefused("not in the list that was shown")
            out = dict(session.infos[skill_id])
            out["id"] = skill_id
            root = session.directory / "repo"
            out["path"] = (
                directory.relative_to(root).as_posix()
                if directory != root
                else "."
            )
            out["origin"] = (session.origins or {}).get(
                skill_id, session.origin
            )
            out["commit"] = (session.commits or {}).get(
                skill_id, session.commit
            )
            out["source"] = session.label
            try:
                skill = importer.load_skill_dir(directory)
            except (importer.SkillParseError, OSError, UnicodeDecodeError):
                skill = None
            if skill is not None:
                out["compatibility"] = skill.compatibility
                out["allowed_tools"] = list(skill.allowed_tools)
                out["metadata"] = {
                    str(k): str(v)[:500] for k, v in skill.metadata.items()
                }
            if skill is not None:
                out["needs"] = needs.needs_json(
                    skill,
                    (
                        (
                            "the repository README",
                            _repo_readme(session.directory, directory),
                        ),
                    ),
                )
            out["files"] = _list_files(directory)
            docs = []
            if skill is not None:
                docs.append(_doc("Instructions (SKILL.md)", skill.body))
            for path in _readme_files(directory):
                docs.append(
                    _doc(path.relative_to(directory).as_posix(), _read(path))
                )
            if directory != root:
                for path in _readme_files(root, only_readme=True):
                    docs.append(
                        _doc(
                            f"Repository {path.name}",
                            _read(path),
                        )
                    )
            out["documents"] = docs[:MAX_DOCS]
            return out

    def install(self, preview_id: str, picks: list[dict]) -> list[dict]:
        """Installs the chosen skills one after another. A pick is
        `{id, with_scripts, accept_findings, force}`; one that fails does not
        stop the rest."""
        if not self._available():
            raise ImportRefused(
                "skills cannot run on this computer yet (needs Linux and bwrap), "
                "so none can be installed"
            )
        if not picks or len(picks) > MAX_PICKS:
            raise ImportRefused(f"choose between 1 and {MAX_PICKS} skills")
        with self._lock:
            self._expire()
            session = self._sessions.get(preview_id)
            if session is None:
                raise ImportRefused(
                    "that list has expired; look at the repository again"
                )
            session.expires = self._clock() + SESSION_TTL_S
            dest = self._dest()
            results = []
            for pick in picks:
                skill_id = str(pick.get("id", ""))
                directory = session.dirs.get(skill_id)
                if directory is None:
                    results.append(
                        {
                            "id": skill_id,
                            "name": skill_id,
                            "status": "refused",
                            "messages": ["not in the list that was shown"],
                        }
                    )
                    continue
                old = (session.updating or {}).get(skill_id)
                try:
                    r = importer.install(
                        directory,
                        dest,
                        source=old.source if old else session.label,
                        commit=(session.commits or {}).get(
                            skill_id, session.commit
                        ),
                        origin=(session.origins or {}).get(
                            skill_id, session.origin
                        ),
                        category=(
                            str(old.prov.get("category") or "")
                            if old
                            else (
                                directory.parent.relative_to(
                                    session.directory / "repo"
                                ).as_posix()
                                if directory != session.directory / "repo"
                                and directory.parent
                                != session.directory / "repo"
                                else ""
                            )
                        ),
                        # An update keeps what was chosen at install: the scripts folder is
                        # carried over only if it was installed, and replaces the old files.
                        with_scripts=(
                            old.with_scripts
                            if old
                            else pick.get("with_scripts") is True
                        ),
                        force=True if old else pick.get("force") is True,
                        accept_findings=pick.get("accept_findings") is True,
                        env_hints=tuple(
                            needs.found_names(
                                _repo_readme(session.directory, directory)
                            )
                        ),
                        wsl2_allowed=self._wsl2_allowed,
                    )
                except (OSError, ValueError) as exc:
                    results.append(
                        {
                            "id": skill_id,
                            "name": directory.name,
                            "status": "refused",
                            "messages": [f"failed: {exc}"],
                        }
                    )
                    continue
                results.append(
                    {
                        "id": skill_id,
                        "name": r.name,
                        "status": (
                            "installed"
                            if r.ok
                            else "skipped" if r.skipped else "refused"
                        ),
                        "skill": f"{old.source if old else session.label}/{r.name}",
                        "widened": (
                            session.infos[skill_id]
                            .get("update", {})
                            .get("widened", [])
                            if old and r.ok
                            else []
                        ),
                        "tier": r.tier.value if r.tier else "",
                        "scripts_installed": r.scripts_installed,
                        "messages": r.messages,
                    }
                )
            return results
