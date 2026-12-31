"""ClawHub (https://clawhub.ai), the public skill hub of OpenClaw, as a source
of skills for the importer.

Only its public read API is used (no account, no token): search or browse for
skills, then download the chosen ones as ZIP files into a folder. What is
fetched is untrusted, so the ZIP is unpacked defensively (no path leaves the
folder, no links, bounded size and count) and then goes through the same
checks as a skill from any other source. ClawHub's own verdict about a skill is
shown to the person but never replaces those checks.

The host is fixed; a hub address is never taken from a request.
"""

from __future__ import annotations

import io
import re
import shutil
import stat
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from brain.constants import MEGABYTE

BASE = "https://clawhub.ai"
LABEL = "clawhub"
TIMEOUT_S = 30.0
MAX_ZIP_BYTES = 15 * MEGABYTE
MAX_UNPACKED_BYTES = 30 * MEGABYTE
MAX_ENTRIES = 500
PAGE = 20
USER_AGENT = "Deskmate-skill-importer"

_PART = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")


class HubError(Exception):
    """The message is shown to the person."""


Get = Callable[[str, dict[str, Any]], httpx.Response]


def _http_get(path: str, params: dict[str, Any]) -> httpx.Response:
    return httpx.get(
        BASE + path,
        params=params,
        timeout=TIMEOUT_S,
        follow_redirects=False,
        headers={"User-Agent": USER_AGENT, "Accept": "*/*"},
    )


def split_ref(ref: str) -> tuple[str, str]:
    """`owner/slug` -> (owner, slug), both checked to be plain names."""
    owner, _, slug = ref.partition("/")
    if not (_PART.match(owner) and _PART.match(slug)):
        raise HubError(f"not a ClawHub skill: {ref[:60]!r}")
    return owner, slug


def page_url(owner: str, slug: str) -> str:
    return f"{BASE}/{owner}/skills/{slug}"


class ClawHub:
    def __init__(self, get: Get = _http_get) -> None:
        self._get = get

    # --- finding skills -------------------------------------------------------

    def _call(self, path: str, params: dict[str, Any]) -> httpx.Response:
        try:
            r = self._get(path, params)
        except httpx.HTTPError as exc:
            raise HubError(f"ClawHub could not be reached: {exc}") from exc
        if r.status_code == 429:
            raise HubError(
                "ClawHub asked for a pause (too many requests); try again in "
                f"{r.headers.get('retry-after', 'a minute')} s"
            )
        if r.status_code >= 400:
            raise HubError(
                f"ClawHub answered {r.status_code}: {r.text.strip()[:200]}"
            )
        return r

    def search(
        self, query: str = "", cursor: str = "", *, safe_only: bool = True
    ) -> dict:
        """Skills matching `query`, or the most downloaded ones for an empty
        query (continue with `next_cursor`). Each hit is `{ref, name, owner,
        slug, summary, downloads, stars, categories, suspicious, importable,
        why_not, url}`."""
        query = query.strip()[:200]
        if query:
            params: dict[str, Any] = {"q": query}
            if safe_only:
                params["nonSuspiciousOnly"] = "true"
            data = self._call("/api/v1/search", params).json()
            rows = [self._from_search(r) for r in data.get("results", [])]
            return {"hits": rows[:PAGE], "next_cursor": None}
        params = {"limit": PAGE, "sort": "downloads"}
        if cursor:
            params["cursor"] = cursor[:2000]
        if safe_only:
            params["nonSuspiciousOnly"] = "true"
        data = self._call("/api/v1/skills", params).json()
        return {
            "hits": [self._from_list(r) for r in data.get("items", [])],
            "next_cursor": data.get("nextCursor") or None,
        }

    @staticmethod
    def _hit(owner, slug, **rest) -> dict:
        ok = bool(owner and slug and _PART.match(owner) and _PART.match(slug))
        return {
            "ref": f"{owner}/{slug}" if ok else "",
            "owner": owner,
            "slug": slug,
            "url": page_url(owner, slug) if ok else "",
            "importable": ok,
            "why_not": "" if ok else "not a skill stored on ClawHub",
            **rest,
        }

    def _from_search(self, r: dict) -> dict:
        skill = (r.get("native") or {}).get("skill") or {}
        hit = self._hit(
            r.get("ownerHandle") or "",
            r.get("slug") or "",
            name=r.get("displayName") or r.get("slug") or "",
            summary=(r.get("summary") or "")[:400],
            downloads=int(r.get("downloads") or 0),
            stars=int((skill.get("stats") or {}).get("stars") or 0),
            categories=list(r.get("categories") or []),
            suspicious=bool(skill.get("isSuspicious")),
        )
        if (r.get("install") or {}).get("kind") != "clawhub":
            hit.update(
                importable=False,
                why_not="listed from another hub ("
                f"{(r.get('install') or {}).get('kind', 'unknown')}): "
                "use its repository address in the box above",
            )
        return hit

    def _from_list(self, r: dict) -> dict:
        stats = r.get("stats") or {}
        return self._hit(
            r.get("ownerHandle") or "",
            r.get("slug") or "",
            name=r.get("displayName") or r.get("slug") or "",
            summary=(r.get("summary") or "")[:400],
            downloads=int(stats.get("downloads") or 0),
            stars=int(stats.get("stars") or 0),
            categories=list(r.get("categories") or []),
            suspicious=False,
        )

    def latest_version(self, slug: str, owner: str = "") -> str | None:
        """The newest version of a skill, or None if ClawHub no longer lists it.
        Many authors can share a slug ("weather"): `owner` says whose."""
        if not _PART.match(slug) or (owner and not _PART.match(owner)):
            raise HubError(f"not a ClawHub skill: {slug[:60]!r}")
        try:
            r = self._get(
                f"/api/v1/skills/{slug}", {"owner": owner} if owner else {}
            )
        except httpx.HTTPError as exc:
            raise HubError(f"ClawHub could not be reached: {exc}") from exc
        if r.status_code in (404, 410):
            return None
        if r.status_code >= 400:
            raise HubError(f"ClawHub answered {r.status_code}")
        return (
            str((r.json().get("latestVersion") or {}).get("version") or "")
            or None
        )

    # --- fetching one ---------------------------------------------------------

    def download(self, ref: str, into: Path) -> str:
        """Unpacks the skill `owner/slug` into `into` and returns its version.
        Refuses anything that is not a plain hosted skill package."""
        owner, slug = split_ref(ref)
        # Different authors can publish the same slug, so ClawHub is always told whose one is meant.
        info = self._call(f"/api/v1/skills/{slug}", {"owner": owner}).json()
        found = ((info.get("owner") or {}).get("handle") or "").lower()
        if found != owner.lower():
            raise HubError(
                f"{slug} on ClawHub belongs to {found or 'someone else'}"
            )
        version = str((info.get("latestVersion") or {}).get("version") or "")
        r = self._call("/api/v1/download", {"slug": slug, "owner": owner})
        if "json" in r.headers.get("content-type", "").lower():
            kept = ""
            try:
                kept = str(r.json().get("repo") or "")
            except ValueError:
                pass
            raise HubError(
                "this skill is kept on GitHub"
                + (f" ({kept[:120]})" if kept else "")
                + ", not on ClawHub: use its repository address in the box above"
            )
        if len(r.content) > MAX_ZIP_BYTES:
            raise HubError("the package is larger than 15 MiB")
        unpack(r.content, into)
        return version


def unpack(data: bytes, into: Path) -> None:
    """Unpacks a skill ZIP into `into` (created). A package that tries to
    write outside it, holds a link, or is too large or too many is refused
    and nothing is left behind."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise HubError("the download was not a valid ZIP file") from exc
    infos = zf.infolist()
    if not infos or len(infos) > MAX_ENTRIES:
        raise HubError(
            f"the package has {len(infos)} files (limit {MAX_ENTRIES})"
        )
    if sum(i.file_size for i in infos) > MAX_UNPACKED_BYTES:
        raise HubError("the package is larger than 30 MiB unpacked")
    into.mkdir(parents=True)
    root = into.resolve()
    written = 0
    try:
        for i in infos:
            name = i.filename
            mode = i.external_attr >> 16
            if stat.S_ISLNK(mode):
                raise HubError("the package contains symlinks")
            if (
                name.startswith(("/", "\\"))
                or "\\" in name
                or ".." in Path(name).parts
                or "\x00" in name
            ):
                raise HubError(f"unsafe path in the package: {name[:80]!r}")
            target = (root / name).resolve()
            if root not in target.parents and target != root:
                raise HubError(f"unsafe path in the package: {name[:80]!r}")
            if i.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(i) as src, target.open("wb") as dst:
                # the sizes in a ZIP's index can lie: count what is really written
                while chunk := src.read(65536):
                    written += len(chunk)
                    if written > MAX_UNPACKED_BYTES:
                        raise HubError(
                            "the package is larger than 30 MiB unpacked"
                        )
                    dst.write(chunk)
        if not (into / "SKILL.md").is_file():
            tops = [p for p in into.iterdir() if p.is_dir()]
            if len(tops) == 1 and (tops[0] / "SKILL.md").is_file():
                for p in list(tops[0].iterdir()):
                    p.rename(into / p.name)
                tops[0].rmdir()
            else:
                raise HubError("the package has no SKILL.md")
    except HubError:
        shutil.rmtree(into, ignore_errors=True)
        raise
