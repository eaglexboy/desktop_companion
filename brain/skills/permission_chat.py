"""The two things the user can say about permissions that the companion handles
itself, without a model: taking permissions back, and answering an open question
out loud (which is not accepted, and is said so).

A typed answer to a question is taken before it gets here (`ApprovalDesk
.answer_typed`, from the overlay's input bar only).
"""

from __future__ import annotations

import logging

from brain.app_state import AppState
from brain.skills import revoke
from brain.skills.agentskills import discover, skill_id
from brain.skills.approval import read_answer
from brain.skills.audit import AuditLog

logger = logging.getLogger("deskmate.skills")

Reply = tuple[str, dict[str, object]]  # a message key and its values


def reply_to(state: AppState, text: str, *, spoken: bool) -> Reply | None:
    """The companion's own answer to a message about permissions, having done
    what it asked; None if the message is for the conversation."""
    if spoken and state.approvals.pending() and read_answer(text):
        return "permission.type_or_click", {}
    request = revoke.parse(text)
    if request is None:
        return None
    store = state.permissions
    if request.name is None:
        removed = revoke.revoke(store, [None], request.narrow)
        _record(state, "*", removed)
        if not removed:
            return "permission.nothing_saved_any", {}
        return "permission.forgot_all", {"count": removed}
    root = state.settings.skills_dir
    installed, _rejected = discover(root)
    known = dict.fromkeys(
        [p.skill_id for p in store.list()]
        + [skill_id(root, k) for k in installed]
    )
    aliases = {
        i: row.alias for i, row in state.skill_state.all().items() if row.alias
    }
    found = revoke.matching(request.name, known, aliases)
    if not found:
        if not request.certain:  # perhaps not about a skill at all
            return None
        return "permission.nothing_saved", {"skill": request.name}
    removed = 0
    for each in found:
        count = revoke.revoke(store, [each], request.narrow)
        _record(state, each, count)
        removed += count
    skills = ", ".join(found)
    if not removed:
        return "permission.nothing_saved", {"skill": skills}
    return "permission.forgot", {"skill": skills, "count": removed}


def _record(state: AppState, skill: str, removed: int) -> None:
    # Taken back first: a log that cannot be written must not keep a permission.
    try:
        AuditLog(state.settings.skill_audit_dir).write(
            "permission.revoked", skill=skill, removed=removed, by="chat"
        )
    except Exception:
        logger.exception("could not record a revoked permission")
