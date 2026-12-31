"""ClawHub as a source of skills: finding them, and unpacking what is downloaded."""

from __future__ import annotations

import io
import json
import zipfile

import httpx
import pytest

from brain.skills import hub_clawhub
from brain.skills.hub_clawhub import ClawHub, HubError, unpack
from brain.skills.import_session import ImportRefused, SkillImporter

SKILL = "---\nname: firecrawl\ndescription: Scrape web pages.\n---\n# Firecrawl\nNeeds a key.\n"


def make_zip(
    files: dict[str, str | bytes], links: dict[str, str] | None = None
):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
        for name, target in (links or {}).items():
            info = zipfile.ZipInfo(name)
            info.external_attr = 0o120777 << 16
            zf.writestr(info, target)
    return buf.getvalue()


class Fake:
    """A stand-in for the ClawHub web API."""

    def __init__(self, package=None, content_type="application/zip"):
        self.calls: list[tuple[str, dict]] = []
        self.package = package or make_zip(
            {"SKILL.md": SKILL, "README.md": "hi"}
        )
        self.content_type = content_type
        self.owner = "byungkyu"
        self.shared_slug = False  # several authors publish this slug

    def __call__(self, path, params):
        self.calls.append((path, params))
        if (
            self.shared_slug
            and not params.get("owner")
            and (
                path.startswith("/api/v1/skills/") or path == "/api/v1/download"
            )
        ):
            return httpx.Response(
                409,
                text='{"code":"AMBIGUOUS_SKILL_SLUG","message":"Found multiple skills with the slug"}',
            )
        if path == "/api/v1/search":
            body = {
                "results": [
                    {
                        "ownerHandle": "byungkyu",
                        "slug": "firecrawl-api",
                        "displayName": "Firecrawl",
                        "summary": "Scrape.",
                        "downloads": 5,
                        "categories": ["integrations"],
                        "install": {"kind": "clawhub"},
                        "native": {
                            "skill": {
                                "isSuspicious": True,
                                "stats": {"stars": 2},
                            }
                        },
                    },
                    {
                        "ownerHandle": "x",
                        "slug": "y",
                        "install": {"kind": "skills-sh"},
                    },
                ]
            }
        elif path == "/api/v1/skills":
            body = {
                "items": [
                    {
                        "ownerHandle": "a",
                        "slug": "b",
                        "displayName": "B",
                        "stats": {"downloads": 9, "stars": 1},
                    }
                ],
                "nextCursor": "NEXT",
            }
        elif path.startswith("/api/v1/skills/"):
            body = {
                "owner": {"handle": self.owner},
                "latestVersion": {"version": "1.2.9"},
            }
        elif path == "/api/v1/download":
            return httpx.Response(
                200,
                content=self.package,
                headers={"content-type": self.content_type},
            )
        else:
            return httpx.Response(404, text="Skill not found")
        return httpx.Response(
            200,
            content=json.dumps(body).encode(),
            headers={"content-type": "application/json"},
        )


def test_search_lists_hits_and_marks_what_cannot_be_imported():
    hub = ClawHub(Fake())
    found = hub.search("firecrawl")
    first, other = found["hits"]
    assert (
        first["ref"] == "byungkyu/firecrawl-api" and first["suspicious"] is True
    )
    assert first["url"] == "https://clawhub.ai/byungkyu/skills/firecrawl-api"
    assert first["stars"] == 2 and first["importable"] is True
    assert other["importable"] is False and "another hub" in other["why_not"]


def test_an_empty_search_browses_the_most_downloaded_and_continues():
    fake = Fake()
    found = ClawHub(fake).search("", "CUR")
    assert found["next_cursor"] == "NEXT" and found["hits"][0]["downloads"] == 9
    assert fake.calls[-1][1]["cursor"] == "CUR"
    assert fake.calls[-1][1]["sort"] == "downloads"
    assert fake.calls[-1][1]["nonSuspiciousOnly"] == "true"


def test_a_download_is_unpacked_and_its_version_returned(tmp_path):
    version = ClawHub(Fake()).download("byungkyu/firecrawl-api", tmp_path / "s")
    assert version == "1.2.9"
    assert (tmp_path / "s" / "SKILL.md").is_file()


def test_a_slug_several_authors_share_is_fetched_by_its_owner(tmp_path):
    fake = Fake()
    fake.shared_slug = True
    hub = ClawHub(fake)
    assert hub.download("byungkyu/firecrawl-api", tmp_path / "s") == "1.2.9"
    assert hub.latest_version("firecrawl-api", "byungkyu") == "1.2.9"
    asked = [p for _, p in fake.calls if p]
    assert asked and all(p["owner"] == "byungkyu" for p in asked)


def test_a_skill_by_another_owner_or_kept_on_github_is_refused(tmp_path):
    fake = Fake()
    fake.owner = "someone-else"
    with pytest.raises(HubError, match="belongs to"):
        ClawHub(fake).download("byungkyu/firecrawl-api", tmp_path / "a")
    github = Fake(
        package=json.dumps(
            {"sourceRef": "public-github", "repo": "o/r"}
        ).encode(),
        content_type="application/json",
    )
    with pytest.raises(HubError, match="kept on GitHub"):
        ClawHub(github).download("byungkyu/firecrawl-api", tmp_path / "b")
    assert not (tmp_path / "a").exists() and not (tmp_path / "b").exists()


def test_references_that_are_not_plain_names_are_refused():
    for bad in ("../x/y", "a/b/c", "a", "a/..", "a/b;rm", ""):
        with pytest.raises(HubError):
            hub_clawhub.split_ref(bad)


def test_unpacking_refuses_paths_links_and_a_package_without_skill_md(tmp_path):
    for n, data in enumerate(
        [
            make_zip({"SKILL.md": SKILL, "../escape.txt": "x"}),
            make_zip({"SKILL.md": SKILL, "/abs.txt": "x"}),
            make_zip({"SKILL.md": SKILL}, links={"leak": "/etc/passwd"}),
            make_zip({"README.md": "no skill here"}),
            b"not a zip",
        ]
    ):
        with pytest.raises(HubError):
            unpack(data, tmp_path / f"p{n}")
        assert not (tmp_path / f"p{n}").exists()
    assert not (tmp_path / "escape.txt").exists()


def test_a_package_inside_one_folder_is_lifted_out(tmp_path):
    unpack(
        make_zip({"pkg/SKILL.md": SKILL, "pkg/scripts/a.sh": "x"}),
        tmp_path / "s",
    )
    assert (tmp_path / "s" / "SKILL.md").is_file()
    assert (tmp_path / "s" / "scripts" / "a.sh").is_file()


def test_a_hub_preview_shows_each_skill_and_installs_disabled_with_its_version(
    tmp_path,
):
    dest = tmp_path / "skills"
    importer = SkillImporter(
        lambda: dest,
        hub=ClawHub(Fake()),
        available=lambda: True,
        wsl2_allowed=lambda: False,
    )
    try:
        found = importer.preview_hub(
            "clawhub", ["byungkyu/firecrawl-api", "bad ref"]
        )
        assert found["source"] == "clawhub"
        assert [n["ref"] for n in found["not_fetched"]] == ["bad ref"]
        (skill,) = found["skills"]
        assert (
            skill["id"] == "byungkyu/firecrawl-api"
            and skill["category"] == "byungkyu"
        )
        assert skill["version"] == "clawhub:1.2.9"
        detail = importer.detail(found["preview_id"], skill["id"])
        assert detail["origin"].endswith("/byungkyu/skills/firecrawl-api")
        assert any("README" in d["title"] for d in detail["documents"])
        (done,) = importer.install(found["preview_id"], [{"id": skill["id"]}])
        assert (
            done["status"] == "installed"
            and done["skill"] == "clawhub/firecrawl"
        )
        assert (dest / "clawhub" / "firecrawl" / "SKILL.md").is_file()
    finally:
        importer.close()


def test_a_hub_preview_with_nothing_fetched_or_an_unknown_hub_is_refused(
    tmp_path,
):
    importer = SkillImporter(
        lambda: tmp_path,
        hub=ClawHub(Fake()),
        available=lambda: True,
        wsl2_allowed=lambda: False,
    )
    with pytest.raises(ImportRefused):
        importer.preview_hub("clawhub", ["no-slash"])
    with pytest.raises(ImportRefused, match="unknown hub"):
        importer.preview_hub("evil", ["a/b"])
    with pytest.raises(ImportRefused, match="unknown hub"):
        importer.search_hub("evil", "x", "", True)
    with pytest.raises(ImportRefused, match="between 1 and"):
        importer.preview_hub("clawhub", [])
    importer.close()
