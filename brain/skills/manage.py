"""Enable, disable and pin installed Agent Skills; see what they cost in context.

    python -m brain.skills.manage list
    python -m brain.skills.manage enable|disable|pin|unpin <skill>
    python -m brain.skills.manage alias <skill> <short-name>
    python -m brain.skills.manage permissions [<skill>]
    python -m brain.skills.manage forget <skill>
    python -m brain.skills.manage forget-program <program>
    python -m brain.skills.manage vet|unvet <skill>
    python -m brain.skills.manage ask-test
    python -m brain.skills.manage read-approval "<a request>"
    python -m brain.skills.manage search "<a request>" [--all]
    python -m brain.skills.manage recall <queries.toml>

`<skill>` is `source/name`, a unique bare name, or an alias. The rules here are
shared by the CLI and `POST /api/skills/state` so they cannot drift apart:

  * Imported skills start disabled; the user enables each one.
  * Enabling needs a confirmation (typed or clicked, never spoken). A `flagged`
    skill needs its name typed. Disabling needs none.
  * Pinning needs the skill to be enabled, and there is a cap on pins.
  * `permissions` lists what skills are always allowed (brain/skills/permissions.py)
    and `forget` takes it back. `ask-test` has the running companion show a
    sample question, which grants nothing.
  * `read-approval` shows what the companion would take a request to approve in
    advance (brain/skills/advance.py). It asks and grants nothing.
  * `search` shows what the companion's skill search finds for a request and
    what it would do about it (brain/skills/search.py); `recall` measures how
    often the right skill is among the top results for a file of queries.
  * Nothing the model says reaches this module (docs/ADR_SKILLS_AND_AGENT_ORCHESTRATION.md,
    invariant 3), and a test keeps it that way.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from brain import auth
from brain.skills import advance, context, needs_linux
from brain.skills.agentskills import (
    MAX_DESCRIPTION_LENGTH,
    AgentSkill,
    discover,
    display_names,
    read_provenance,
    skill_id,
)
from brain.skills.audit import AuditLog
from brain.skills.permissions import (
    ANY_SKILL,
    STEP_PROGRAM,
    VETTED,
    VETTED_TARGET,
    PermissionStore,
    fingerprint,
)
from brain.skills.search import Entry, Index, decide, parse_tags
from brain.skills.state import SkillState, SkillStateStore

CHANGERS = ("cli", "api", "overlay")
_ALIAS_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


class StateChangeError(ValueError):
    """A requested change that is refused; the message says why."""


@dataclass(frozen=True)
class SkillView:
    id: str
    skill: AgentSkill
    display: str
    tier: str
    enabled: bool
    pinned: bool
    alias: str | None
    changed_by: str
    blocked_reason: str = (
        ""  # why it cannot run here right now, e.g. needs Linux
    )

    @property
    def exposure(self) -> str:
        return (
            "stub"
            if self.enabled and self.pinned
            else "discoverable" if self.enabled else "absent"
        )

    @property
    def stub(self) -> str:
        return context.stub(self.alias or self.display, self.skill.description)


def default_enabled(tier: str) -> bool:
    """Imports (clean or flagged) start disabled; only skills the user placed or that ship with us start enabled."""
    return tier in ("local", "bundled")


def build_views(
    root: Path,
    skills: list[AgentSkill],
    states: dict[str, SkillState],
    *,
    wsl2_allowed: Callable[[], bool] = needs_linux.wsl2_allowed,
) -> list[SkillView]:
    names = display_names(root, skills)
    is_windows = sys.platform == "win32"
    allowed = wsl2_allowed()
    views = []
    for k in skills:
        sid = skill_id(root, k)
        tier = str(read_provenance(k.path).get("trust_tier") or "local")
        row = states.get(sid)
        stored_enabled = row.enabled if row else default_enabled(tier)
        decision = needs_linux.decide(
            k, is_windows=is_windows, wsl2_allowed=allowed
        )
        views.append(
            SkillView(
                id=sid,
                skill=k,
                display=names[sid],
                tier=tier,
                enabled=stored_enabled and not decision.blocked,
                pinned=row.pinned if row else False,
                alias=row.alias if row else None,
                changed_by=row.changed_by if row else "default",
                blocked_reason=decision.reason,
            )
        )
    return views


def search_entries(
    views: list[SkillView], *, enabled_only: bool = True
) -> list[Entry]:
    """What search looks at for each skill (brain/skills/search.py). Disabled
    skills are left out unless a measurement asks for all of them."""
    return [
        Entry(
            v.id,
            v.alias or v.display,
            v.skill.description[:MAX_DESCRIPTION_LENGTH],
            str(read_provenance(v.skill.path).get("category") or ""),
            parse_tags(v.skill.metadata.get("deskmate.tags")),
        )
        for v in views
        if v.enabled or not enabled_only
    ]


def resolve(views: list[SkillView], ref: str) -> SkillView:
    """`source/name`, an alias, a display name, or a bare name that is unique."""
    ref = ref.strip()
    for match in (
        [v for v in views if v.id == ref],
        [v for v in views if v.alias == ref],
        [v for v in views if v.display == ref],
        [v for v in views if v.skill.name == ref],
    ):
        if len(match) == 1:
            return match[0]
        if len(match) > 1:
            raise StateChangeError(
                f"{ref!r} is ambiguous; use one of: "
                + ", ".join(sorted(v.id for v in match))
            )
    raise StateChangeError(f"no installed skill {ref!r}")


def change_state(
    store: SkillStateStore,
    views: list[SkillView],
    ref: str,
    *,
    enabled: bool | None = None,
    pinned: bool | None = None,
    alias: str | None = None,
    confirmed: bool = False,
    confirm_text: str = "",
    changed_by: str,
    max_pinned: int,
) -> SkillState:
    if changed_by not in CHANGERS:
        raise StateChangeError(f"unknown source of change {changed_by!r}")
    view = resolve(views, ref)
    new_enabled = view.enabled if enabled is None else enabled
    new_pinned = view.pinned if pinned is None else pinned

    if new_enabled and not view.enabled:
        if view.blocked_reason:
            raise StateChangeError(
                f"{view.id} cannot be enabled: {view.blocked_reason}"
            )
        if not confirmed:
            raise StateChangeError(
                "enabling a skill needs your confirmation (typed or clicked, not spoken)"
            )
        if (
            view.tier == "flagged"
            and confirm_text.strip().lower() != view.skill.name.lower()
        ):
            raise StateChangeError(
                f"{view.id} is flagged (scripts, dangerous tools or scan findings): type its name, "
                f"{view.skill.name!r}, to enable it"
            )
    if pinned and not new_enabled:
        raise StateChangeError("only an enabled skill can be pinned")
    if not new_enabled:
        new_pinned = False  # disabling a skill also un-pins it
    if (
        new_pinned
        and not view.pinned
        and sum(1 for v in views if v.enabled and v.pinned and v.id != view.id)
        >= max_pinned
    ):
        raise StateChangeError(f"at most {max_pinned} skills can be pinned")

    new_alias = view.alias
    if alias is not None:
        if alias == "":
            new_alias = None
        else:
            if not _ALIAS_RE.fullmatch(alias):
                raise StateChangeError(
                    "an alias is lowercase letters, digits and hyphens"
                )
            if any(v.alias == alias and v.id != view.id for v in views):
                raise StateChangeError(f"alias {alias!r} is already used")
            new_alias = alias
    return store.put(
        view.id,
        enabled=new_enabled,
        pinned=new_pinned,
        alias=new_alias,
        changed_by=changed_by,
    )


def set_vetted(
    permissions: PermissionStore,
    views: list[SkillView],
    ref: str,
    *,
    vetted: bool,
    confirm_text: str = "",
) -> SkillView:
    """Marks a flagged skill as reviewed by the user (or takes the mark back,
    and with it every "Always allow" saved for it).
    Marking needs the skill's name typed, and holds for its files as they are
    now. Never reachable by a model."""
    view = resolve(views, ref)
    if not vetted:
        if view.tier == "flagged":
            # what was saved was saved on the strength of the mark
            permissions.revoke(view.id)
        else:
            permissions.revoke(view.id, tool=VETTED)
        return view
    if view.tier != "flagged":
        raise StateChangeError(
            f"{view.id} is not flagged: it is already offered 'Always allow'"
        )
    if confirm_text.strip().lower() != view.skill.name.lower():
        raise StateChangeError(
            f"type the skill's name, {view.skill.name!r}, to say you reviewed it"
        )
    if view.skill.path is None:
        raise StateChangeError(f"{view.id} has no folder to review")
    permissions.add(
        view.id, [(VETTED, VETTED_TARGET)], fingerprint(view.skill.path)
    )
    return view


def _vet(settings: Any, views: list[SkillView], action: str, ref: str) -> int:
    permissions = PermissionStore(settings.personality_db_path)
    try:
        typed = ""
        view = resolve(views, ref)
        if action == "vet" and view.tier == "flagged":
            print(f"{view.id} is FLAGGED: " + _why_flagged(view))
            print(
                f"Its files are in {view.skill.path}. Read them before you vouch for them."
            )
            typed = _ask(
                f"Type the skill's name ({view.skill.name}) to allow 'Always allow' for it, anything else cancels: "
            )
        view = set_vetted(
            permissions, views, ref, vetted=action == "vet", confirm_text=typed
        )
        AuditLog(settings.skill_audit_dir).write(
            "skill.vetted", skill=view.id, vetted=action == "vet", by="cli"
        )
        print(
            f"{view.id}: vetted until its files change"
            if action == "vet"
            else f"{view.id}: no longer vetted; its saved 'Always allow' answers are cleared"
        )
        return 0
    finally:
        permissions.close()


def summarize(
    skills_cfg: Any, context_tokens: int, views: list[SkillView]
) -> dict[str, Any]:
    """The budget meter: what the pinned stubs would cost against what fits.
    Imported skills are inert in V1, so none of this is in a prompt yet."""
    budget = context.budget_tokens(
        context_tokens,
        skills_cfg.catalog_fraction,
        skills_cfg.catalog_token_cap,
    )
    pinned = sorted(
        (v for v in views if v.enabled and v.pinned), key=lambda v: v.id
    )
    plan = context.plan_stubs([(v.id, v.stub) for v in pinned], budget)
    return {
        "context_tokens": context_tokens,
        "budget_tokens": budget,
        "tokens_used": plan.tokens_used,
        "pinned": len(pinned),
        "max_pinned": skills_cfg.max_pinned,
        "dropped": plan.dropped,
        "enabled": sum(1 for v in views if v.enabled),
        "installed": len(views),
        "in_prompt": False,
    }


def view_json(v: SkillView) -> dict[str, Any]:
    prov = read_provenance(v.skill.path)
    keys = (
        "source",
        "origin",
        "commit",
        "category",
        "scripts_in_source",
        "scripts_installed",
        "dangerous_tools",
        "findings",
        "installed_at",
    )
    return {
        "id": v.id,
        "name": v.skill.name,
        "display": v.display,
        "alias": v.alias,
        "description": v.skill.description,
        "track": v.skill.track,
        "has_scripts": v.skill.has_scripts,
        "license": v.skill.license,
        "path": str(v.skill.path),
        "warnings": list(v.skill.warnings),
        "tier": v.tier,
        "enabled": v.enabled,
        "blocked_reason": v.blocked_reason,
        "pinned": v.pinned,
        "exposure": v.exposure,
        "stub_tokens": (
            context.estimate_tokens(v.stub + "\n")
            if v.exposure == "stub"
            else 0
        ),
        "changed_by": v.changed_by,
        "status": "inert",
        "provenance": {k: prov.get(k) for k in keys} if prov else None,
    }


# --- command line ----------------------------------------------------------------


def _ask(prompt: str) -> str:
    try:
        return input(prompt)
    except EOFError:  # no terminal to answer on: that is a "no", never a "yes"
        return ""


def _confirm(view: SkillView) -> tuple[bool, str]:
    if view.tier == "flagged":
        print(f"{view.id} is FLAGGED: " + _why_flagged(view))
        typed = _ask(
            f"Type the skill's name ({view.skill.name}) to enable it, anything else cancels: "
        )
        return typed.strip().lower() == view.skill.name.lower(), typed
    typed = _ask(
        f"Enable {view.id} ({view.skill.description[:80]})? Type 'yes' to confirm: "
    )
    return typed.strip().lower() == "yes", typed


def _why_flagged(view: SkillView) -> str:
    prov = read_provenance(view.skill.path)
    bits = list(prov.get("dangerous_tools") or []) + list(
        prov.get("findings") or []
    )
    if prov.get("scripts_in_source"):
        bits.append("has scripts/")
    return ", ".join(bits) or "see .source"


def _installed_id(settings: Any, ref: str) -> str:
    """The id for `ref`; an uninstalled skill is named by its id as it stands."""
    skills, _rejected = discover(settings.skills_dir)
    try:
        return resolve(build_views(settings.skills_dir, skills, {}), ref).id
    except StateChangeError:
        return ref


def _forget_program(settings: Any, name: str) -> int:
    """Takes back "Always allow" for a program on task steps."""
    store = PermissionStore(settings.personality_db_path)
    try:
        removed = store.revoke(ANY_SKILL, tool=STEP_PROGRAM, target=name)
    finally:
        store.close()
    AuditLog(settings.skill_audit_dir).write(
        "permission.revoked",
        skill=ANY_SKILL,
        program=name,
        removed=removed,
        by="cli",
    )
    print(
        f"{name}: its steps are asked about again"
        if removed
        else f"{name} was not always allowed"
    )
    return 0


def _permissions(settings: Any, action: str, ref: str | None) -> int:
    store = PermissionStore(settings.personality_db_path)
    try:
        skill = _installed_id(settings, ref) if ref else None
        if action == "forget":
            assert skill is not None
            removed = store.revoke(skill)
            AuditLog(settings.skill_audit_dir).write(
                "permission.revoked", skill=skill, removed=removed, by="cli"
            )
            print(f"{skill}: forgot {removed} permission(s)")
            return 0
        found = store.list(skill)
        for p in found:
            print(f"{p.skill_id}  {p.tool_name}  {p.target}")
        if not found:
            print("no skill is always allowed anything")
        return 0
    finally:
        store.close()


def _ask_test(settings: Any) -> int:
    token = auth.TokenSource(auth.token_path(settings)).current()
    url = f"http://127.0.0.1:{settings.server.port}/api/skills/permissions/test"
    print("Asking: answer on the companion (Ctrl+C stops waiting here)...")
    try:
        reply = httpx.post(
            url,
            headers=auth.bearer_headers(token),
            timeout=httpx.Timeout(10.0, read=None),
        )
        reply.raise_for_status()
    except httpx.HTTPError as exc:
        print(f"could not ask the companion: {exc}", file=sys.stderr)
        return 1
    answer = reply.json()
    print(f"answer: {answer['decision']} ({answer['how']})")
    return 0


def _read_approval(request: str) -> int:
    read = advance.read_request(request)
    found = [
        *(f"read {p}" for p in read.read_paths),
        *(f"read and change {p}" for p in read.write_paths),
        *(["use the internet"] if read.network else []),
        *(["reach your local network"] if read.local_network else []),
    ]
    print("\n".join(found) or "no approval read: the task would ask as usual")
    return 0


def _search(
    settings: Any, views: list[SkillView], query: str, *, all_skills: bool
) -> int:
    cfg = settings.skills
    index = Index(search_entries(views, enabled_only=not all_skills))
    hits = index.search(query, limit=cfg.search_top_k)
    decision = decide(
        hits,
        winner_margin=cfg.winner_margin,
    )
    by_id = {v.id: v for v in views}
    for h in hits:
        print(f"{h.score:8.3f}  {h.skill_id}  {by_id[h.skill_id].stub}")
    verdict = {
        "none": "no candidate",
        "selected": f"selected {decision.skill_id}",
        "choose": "a model would choose between these",
    }[decision.kind]
    print(f"\n{verdict}")
    return 0


def _recall(settings: Any, views: list[SkillView], path: str) -> int:
    """recall@k over every installed skill (enabled or not) for the queries in
    a TOML file of `[[query]]` tables with `text` and `expect` (a skill id, or a list when several fit).
    """
    import tomllib

    queries = tomllib.loads(Path(path).read_text(encoding="utf-8")).get(
        "query", []
    )
    if not queries:
        print("no [[query]] tables in that file", file=sys.stderr)
        return 1
    index = Index(search_entries(views, enabled_only=False))
    k = settings.skills.search_top_k
    found = 0
    for q in queries:
        ids = [h.skill_id for h in index.search(q["text"], limit=k)]
        wanted = q["expect"]
        wanted = [wanted] if isinstance(wanted, str) else list(wanted)
        ok = any(w in ids for w in wanted)
        found += ok
        print(
            f"{'hit ' if ok else 'MISS'}  {' | '.join(wanted)}  <-  {q['text']}"
        )
    print(
        f"\nrecall@{k}: {found}/{len(queries)} = {found / len(queries):.3f} "
        f"over {len(index)} skills"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m brain.skills.manage",
        description=(__doc__ or "").split("\n\n")[0],
    )
    ap.add_argument(
        "action",
        choices=[
            "list",
            "enable",
            "disable",
            "pin",
            "unpin",
            "alias",
            "permissions",
            "forget",
            "forget-program",
            "vet",
            "unvet",
            "ask-test",
            "read-approval",
            "search",
            "recall",
        ],
    )
    ap.add_argument("skill", nargs="?")
    ap.add_argument(
        "alias_name", nargs="?", help="for `alias`; an empty string clears it"
    )
    ap.add_argument(
        "--all",
        action="store_true",
        help="for `search`: include skills that are not enabled",
    )
    args = ap.parse_args(argv)
    if args.action == "read-approval":
        if not args.skill:
            ap.error("a request, in quotes, is required")
        return _read_approval(args.skill)

    from brain.config import load_service_environment, load_settings

    load_service_environment()
    settings = load_settings()
    if args.action == "ask-test":
        return _ask_test(settings)
    if args.action == "forget-program":
        if not args.skill:
            ap.error("a program's name is required")
        return _forget_program(settings, args.skill)
    if args.action in ("permissions", "forget"):
        if args.action == "forget" and not args.skill:
            ap.error("a skill is required")
        return _permissions(settings, args.action, args.skill)
    skills, _rejected = discover(settings.skills_dir)
    store = SkillStateStore(settings.personality_db_path)
    views = build_views(settings.skills_dir, skills, store.all())
    try:
        if args.action in ("search", "recall"):
            if not args.skill:
                ap.error(
                    "a query (search) or a queries file (recall) is required"
                )
            if args.action == "recall":
                return _recall(settings, views, args.skill)
            return _search(settings, views, args.skill, all_skills=args.all)
        if args.action == "list":
            meter = summarize(
                settings.skills, settings.llm.smallest_context_tokens(), views
            )
            for v in sorted(views, key=lambda x: x.id):
                print(
                    f"{'on ' if v.enabled else 'off'} {'pin' if v.pinned else '   '} {v.tier:9} {v.id}"
                    + (f"  (alias {v.alias})" if v.alias else "")
                    + (f"  [{v.blocked_reason}]" if v.blocked_reason else "")
                )
            print(
                f"\n{meter['enabled']}/{meter['installed']} enabled, {meter['pinned']}/{meter['max_pinned']} pinned, "
                f"stubs {meter['tokens_used']}/{meter['budget_tokens']} tokens (context {meter['context_tokens']}); imported skills are inert for now"
            )
            return 0
        if not args.skill:
            ap.error("a skill is required")
        if args.action in ("vet", "unvet"):
            return _vet(settings, views, args.action, args.skill)
        kwargs: dict[str, Any] = {}
        if args.action == "enable":
            view = resolve(views, args.skill)
            if not view.enabled:
                ok, typed = _confirm(view)
                if not ok:
                    print("cancelled")
                    return 1
                kwargs = {"confirmed": True, "confirm_text": typed}
            kwargs["enabled"] = True
        elif args.action == "disable":
            kwargs["enabled"] = False
        elif args.action in ("pin", "unpin"):
            kwargs["pinned"] = args.action == "pin"
        else:
            if args.alias_name is None:
                ap.error("alias needs a name (or '' to clear)")
            kwargs["alias"] = args.alias_name
        state = change_state(
            store,
            views,
            args.skill,
            changed_by="cli",
            max_pinned=settings.skills.max_pinned,
            **kwargs,
        )
        AuditLog(settings.skill_audit_dir).write(
            "skill.state",
            skill=state.skill_id,
            enabled=state.enabled,
            pinned=state.pinned,
            alias=state.alias,
            by="cli",
        )
        print(
            f"{state.skill_id}: enabled={state.enabled} pinned={state.pinned}"
            + (f" alias={state.alias}" if state.alias else "")
        )
        return 0
    except StateChangeError as exc:
        AuditLog(settings.skill_audit_dir).write(
            "skill.state_refused", skill=args.skill, by="cli", reason=str(exc)
        )
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
