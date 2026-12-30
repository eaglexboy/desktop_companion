"""Finding and loading skills (brain/skills/search.py, selection.py)."""

from __future__ import annotations

import shutil

import pytest

from brain.config import Settings
from brain.skills import context
from brain.skills.search import (
    Entry,
    Hit,
    Index,
    decide,
    parse_tags,
    tokens,
)
from brain.skills.selection import SelectionError, SkillCatalog
from brain.skills.state import SkillStateStore

# --- the index ----------------------------------------------------------------

ENTRIES = [
    Entry("a/pdf-tools", "pdf-tools", "Merge, split and read PDF files."),
    Entry("a/arxiv", "arxiv", "Search arXiv for research papers.", "research"),
    Entry("a/weather", "weather", "Say what the weather will be.", "daily"),
    Entry("a/notes", "notes", "Keep short notes.", "daily", ("memo",)),
]


def test_words_are_lowercased_stemmed_and_stripped_of_filler():
    assert tokens("Merging the PDFs, please!") == ["merg", "pdf"]
    assert tokens("quiero ver el clima") == ["ver", "clima"]
    assert parse_tags("Memo, todo  list") == ("memo", "todo", "list")


def test_a_name_match_beats_a_mention_and_nothing_shared_finds_nothing():
    index = Index(ENTRIES)
    assert [h.skill_id for h in index.search("merge a pdf")][:1] == [
        "a/pdf-tools"
    ]
    assert index.search("quantum chromodynamics") == []
    assert index.search("") == []


def test_tags_and_categories_are_searched_and_narrow_the_search():
    index = Index(ENTRIES)
    assert index.search("memo")[0].skill_id == "a/notes"
    assert [
        h.skill_id for h in index.search("weather notes", category="daily")
    ] == [
        "a/weather",
        "a/notes",
    ]
    assert index.search("pdf", category="daily") == []
    assert index.categories() == ["daily", "research"]


def test_equal_input_gives_the_same_order():
    index = Index(ENTRIES)
    assert index.search("notes weather") == index.search("notes weather")


# --- the rule that decides ------------------------------------------------------


def _decide(*scores: float, margin=1.5):
    hits = [Hit(f"s{i}", s) for i, s in enumerate(scores)]
    return decide(hits, winner_margin=margin)


def test_no_candidate_and_one_candidate():
    assert _decide().kind == "none"
    one = _decide(0.2)
    assert (one.kind, one.skill_id) == ("selected", "s0")


def test_a_clear_leader_among_few_wins_and_a_close_call_goes_to_a_model():
    assert _decide(3.0, 1.0).skill_id == "s0"
    assert _decide(3.0, 2.5, 1.0).kind == "choose"
    assert _decide(1.5, 1.0).skill_id == "s0"  # exactly the margin


def test_the_margin_applies_however_many_candidates_there_are():
    assert _decide(9.0, 1.0, 0.5, 0.2).skill_id == "s0"
    close = _decide(3.0, 2.5, 2.0, 1.0, 0.5)
    assert close.kind == "choose" and len(close.candidates) == 5


# --- the catalog ---------------------------------------------------------------


def _skill(root, name, description, *, category="", tags="", body="Do it."):
    folder = root / "src" / name
    folder.mkdir(parents=True)
    extra = f"metadata:\n  deskmate.tags: {tags}\n" if tags else ""
    (folder / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n{extra}---\n{body}\n"
    )
    if category:
        (folder / ".source").write_text(
            f'trust_tier = "local"\ncategory = "{category}"\n'
        )
    return folder


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


@pytest.fixture
def made(tmp_path):
    settings = Settings.model_validate(
        {
            "storage": {
                "workspace_dir": str(tmp_path / "ws"),
                "deploy_dir": str(tmp_path / "deploy"),
            },
            "llm": {
                "local": {
                    "base_url": "http://127.0.0.1:1/v1",
                    "model": "m",
                    "context_tokens": 8192,
                }
            },
        }
    )
    root = settings.skills_dir
    root.mkdir(parents=True)
    states = SkillStateStore(tmp_path / "state.db")
    clock = Clock()
    catalog = SkillCatalog(
        lambda: settings, states, clock=clock, available=lambda: True
    )
    yield catalog, root, states, settings, clock
    states.close()


def _off(states, skill_id):
    states.put(
        skill_id, enabled=False, pinned=False, alias=None, changed_by="t"
    )


def test_a_search_returns_stubs_with_ids(made):
    catalog, root, *_ = made
    _skill(root, "pdf-tools", "Merge and split PDF files. Second sentence.")
    _skill(root, "weather", "Say what the weather will be.")
    found = catalog.find("merge a pdf")
    assert [i for i, _ in found.stubs] == ["src/pdf-tools"]
    assert found.stubs[0][1] == "pdf-tools: Merge and split PDF files."


def test_only_the_standards_length_of_a_long_description_is_searched(made):
    catalog, root, *_ = made
    padding = "Handles documents. " * 100  # well over 1024 characters
    _skill(root, "stuffed", padding + "zebrafish")
    assert catalog.find("documents").stubs
    # keyword stuffing past the limit buys nothing: it is only listed, like every skill, as a last resort
    assert catalog.find("zebrafish", lenient=True).listed_all


def test_a_disabled_skill_is_absent_from_search_and_use(made):
    catalog, root, states, *_ = made
    _skill(root, "pdf-tools", "Merge and split PDF files.")
    assert catalog.find("pdf").stubs
    _off(states, "src/pdf-tools")
    assert catalog.find("pdf").stubs == ()
    with pytest.raises(SelectionError, match="available"):
        catalog.use("src/pdf-tools")
    with pytest.raises(SelectionError):
        catalog.use("pdf-tools")


def test_without_a_sandbox_nothing_is_offered_or_usable(made):
    """docs/ADR_WINDOWS_PORT.md 2.5: until phase 8, no bwrap means no skills,
    whatever their own enabled state."""
    catalog, root, states, settings, clock = made
    _skill(root, "pdf-tools", "Merge and split PDF files.")
    assert catalog.find("pdf").stubs
    assert catalog.enabled()
    assert catalog.hint()
    assert catalog.offer().stubs

    catalog._available = lambda: False
    catalog.invalidate()
    assert catalog.enabled() == []
    assert catalog.hint() == ""
    assert catalog.find("pdf").stubs == ()
    assert catalog.offer().stubs == ()
    with pytest.raises(SelectionError, match="available"):
        catalog.use("src/pdf-tools")


def test_a_skill_installed_from_outside_the_daemon_is_seen_at_once(made):
    catalog, root, *_ = made
    assert catalog.find("pdf").stubs == ()
    _skill(
        root, "pdf-tools", "Merge and split PDF files."
    )  # a new source folder
    assert catalog.find("pdf").stubs  # no restart, no waiting
    _skill(root, "pdf-merge", "Merge PDF files.")  # a new skill in a known one
    assert len(catalog.find("merge pdf").stubs) == 2
    shutil.rmtree(root / "src" / "pdf-merge")
    assert [i for i, _ in catalog.find("merge pdf").stubs] == ["src/pdf-tools"]


def test_enabling_from_outside_the_daemon_is_seen_at_once(made):
    catalog, root, states, *_ = made
    _skill(root, "pdf-tools", "Merge and split PDF files.")
    _off(states, "src/pdf-tools")
    assert catalog.find("pdf").stubs == ()
    states.put(  # what `manage enable` does, from another process
        "src/pdf-tools",
        enabled=True,
        pinned=False,
        alias=None,
        changed_by="cli",
    )
    assert catalog.find("pdf").stubs


def test_the_cost_of_a_search_does_not_grow_with_the_catalog(made):
    catalog, root, _, settings, _ = made
    for n in range(300):
        _skill(root, f"pdf-{n}", f"Handle PDF job number {n} for you.")
    found = catalog.find("pdf", None)
    budget = catalog.catalog_budget()
    assert found.tokens_used <= budget
    assert len(found.stubs) <= settings.skills.search_top_k
    assert (
        sum(context.estimate_tokens(t + "\n") for _, t in found.stubs) <= budget
    )


def test_a_tiny_budget_drops_whole_stubs_and_reports_them(made):
    catalog, root, _, settings, _ = made
    for n in range(4):
        _skill(root, f"pdf-{n}", "Handle PDF files for you in many ways.")
    settings.skills.catalog_token_cap = 50
    settings.llm.local.context_tokens = 512  # 3% of 512 is 15 tokens
    found = catalog.find("pdf")
    assert found.dropped and found.tokens_used <= found.budget
    assert all(t.endswith(".") for _, t in found.stubs)  # none cut mid-sentence


def test_the_hint_names_the_skills_and_is_empty_without_any(made):
    catalog, root, states, settings, *_ = made
    assert catalog.hint() == ""
    _skill(root, "arxiv", "Search research papers.", category="research")
    catalog.invalidate()
    hint = catalog.hint()
    assert "start_task" in hint and ": arxiv." in hint
    assert "Search research papers" not in hint  # the author's text stays out
    settings.skills.max_hint_categories = 0
    assert "arxiv" not in catalog.hint() and "start_task" in catalog.hint()


def test_use_loads_the_body_and_refuses_one_too_large(made):
    catalog, root, *_ = made
    _skill(root, "big", "A big one.", body="word " * 4000)
    _skill(root, "small", "A small one.", body="Step one.")
    assert catalog.use("small").body.strip() == "Step one."
    with pytest.raises(SelectionError, match="too large"):
        catalog.use("big")
    with pytest.raises(SelectionError, match="no installed skill"):
        catalog.use("nothing")


def test_references_come_only_from_inside_the_skill(made, tmp_path):
    catalog, root, *_ = made
    folder = _skill(root, "pdf-tools", "Merge PDFs.")
    (folder / "references").mkdir()
    (folder / "references" / "api.md").write_text("details")
    (tmp_path / "secret.txt").write_text("secret")
    try:
        (folder / "references" / "link.md").symlink_to(tmp_path / "secret.txt")
    except OSError as exc:
        pytest.skip(f"cannot create a symlink here without extra rights: {exc}")
    (folder / "scripts").mkdir()
    (folder / "scripts" / "run.py").write_text("print(1)")
    assert catalog.reference("pdf-tools", "references/api.md") == "details"
    for bad in (
        "../secret.txt",
        "/etc/passwd",
        "references/link.md",
        "scripts/run.py",
        "SKILL.md",
        "references/none.md",
    ):
        with pytest.raises(SelectionError):
            catalog.reference("pdf-tools", bad)


# --- choosing ---------------------------------------------------------------------


async def test_one_match_needs_no_model(made):
    catalog, root, *_ = made
    _skill(root, "pdf-tools", "Merge and split PDF files.")
    _skill(root, "weather", "Say the forecast.")

    async def never(prompt, max_tokens):
        raise AssertionError("no model needed")

    picked = await catalog.select("please merge this pdf", never)
    assert (picked.kind, picked.skill_id, picked.how) == (
        "selected",
        "src/pdf-tools",
        "only match",
    )
    assert (await catalog.select("quantum physics")).kind == "none"


async def _crowd(made):
    catalog, root, *_ = made
    for n in range(5):
        _skill(root, f"pdf-{n}", "Handle PDF files for you.")
    return catalog


async def test_a_crowd_goes_to_the_routing_model_whose_answer_must_be_a_candidate(
    made,
):
    catalog = await _crowd(made)
    asked = []

    async def chat(prompt, max_tokens):
        asked.append(prompt)
        return 'Sure: {"skill": "src/pdf-3"}'

    picked = await catalog.select("handle a pdf", chat)
    assert (picked.skill_id, picked.how) == ("src/pdf-3", "routing model")
    assert "src/pdf-3: pdf-3:" in asked[0]


@pytest.mark.parametrize(
    "reply",
    [
        '{"skill": "src/not-installed"}',
        '{"skill": null}',
        '{"skill": ["src/pdf-1"]}',
        "I think pdf-1",
        "",
    ],
)
async def test_a_bad_or_unsure_routing_model_leaves_the_choice_to_the_main_model(
    made, reply
):
    catalog = await _crowd(made)

    async def chat(prompt, max_tokens):
        return reply

    picked = await catalog.select("handle a pdf", chat)
    assert picked.kind == "choose" and len(picked.candidates) == 5


async def test_a_failing_routing_model_is_not_fatal_and_none_is_allowed(made):
    catalog = await _crowd(made)

    async def chat(prompt, max_tokens):
        raise TimeoutError

    assert (await catalog.select("handle a pdf", chat)).kind == "choose"
    assert (await catalog.select("handle a pdf")).kind == "choose"


# --- the command line -----------------------------------------------------------


def test_search_and_recall_report_on_installed_skills(made, tmp_path, capsys):
    from brain.skills import manage
    from brain.skills.agentskills import discover

    _, root, states, settings, _ = made
    _skill(root, "pdf-tools", "Merge and split PDF files.")
    _skill(root, "weather", "Say what the weather will be.")
    _off(states, "src/weather")
    views = manage.build_views(
        root,
        discover(root)[0],
        states.all(),
        wsl2_allowed=lambda: settings.skills.wsl2_allowed,
    )

    assert manage._search(settings, views, "merge a pdf", all_skills=False) == 0
    out = capsys.readouterr().out
    assert "src/pdf-tools" in out and "selected src/pdf-tools" in out
    manage._search(settings, views, "weather", all_skills=False)
    assert "no candidate" in capsys.readouterr().out
    manage._search(settings, views, "weather", all_skills=True)
    assert "src/weather" in capsys.readouterr().out

    queries = tmp_path / "q.toml"
    queries.write_text(
        '[[query]]\ntext = "merge a pdf"\nexpect = "src/pdf-tools"\n'
        '[[query]]\ntext = "forecast tomorrow"\nexpect = "src/weather"\n'
    )
    assert manage._recall(settings, views, str(queries)) == 0
    out = capsys.readouterr().out
    assert "hit   src/pdf-tools" in out and "MISS  src/weather" in out
    assert "recall@5: 1/2 = 0.500 over 2 skills" in out


def test_a_guessed_category_that_holds_nothing_does_not_hide_a_match(made):
    catalog, root, *_ = made
    _skill(root, "pdf-tools", "Merge and split PDF files.")
    found = catalog.find("merge a pdf", category="web", lenient=True)
    assert [i for i, _ in found.stubs] == ["src/pdf-tools"]
    assert not found.listed_all


def test_words_that_match_nothing_list_the_few_installed_skills(made):
    catalog, root, *_ = made
    _skill(root, "firecrawl", "Scrape and crawl sites.")
    found = catalog.find("fetch a web page over http", lenient=True)
    assert found.listed_all
    assert [i for i, _ in found.stubs] == ["src/firecrawl"]


def test_a_disabled_skill_is_not_listed_as_a_last_resort(made):
    catalog, root, states, *_ = made
    _skill(root, "firecrawl", "Scrape and crawl sites.")
    _off(states, "src/firecrawl")
    assert catalog.find("fetch a web page", lenient=True).stubs == ()


def test_many_installed_skills_are_not_all_listed_for_a_miss(made):
    catalog, root, *_ = made
    for n in range(8):
        _skill(root, f"tool{n}", f"Does thing number {n}.")
    found = catalog.find("zebrafish", lenient=True)
    assert found.stubs == () and not found.listed_all


def test_the_plain_search_never_lists_skills_that_did_not_match(made):
    catalog, root, *_ = made
    _skill(root, "firecrawl", "Scrape and crawl sites.")
    found = catalog.find("fetch a web page")
    assert found.stubs == () and not found.listed_all
