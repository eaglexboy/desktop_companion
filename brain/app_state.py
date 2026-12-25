"""The daemon's shared state and how it is built from the settings."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path

from brain.agents.manager import TaskManager
from brain.appearance.preview import PreviewStore
from brain.auth import TokenSource
from brain.capacity import InferenceCapacityGovernor
from brain.config import (
    Settings,
)
from brain.evolution import AvatarEvolution
from brain.idle.runner import IdleCompanion
from brain.idle.store import IdleStore
from brain.ipc.server import OverlayHub
from brain.language import TurnLanguage
from brain.llm_pool import LLMPool
from brain.personality.manager import PersonalityManager
from brain.personality.state import PersonalityStore
from brain.presence.desktop_bridge import DesktopPresenceBridge
from brain.presence.placement import (
    Placement,
    ScreenInfo,
    WindowState,
)
from brain.router import Router
from brain.skills.approval import ApprovalDesk
from brain.skills.permissions import PermissionStore
from brain.skills.registry import SkillRegistry
from brain.skills.runtime import SkillRuntime
from brain.skills.selection import SkillCatalog
from brain.skills.state import SkillStateStore
from brain.voice.lipsync import RhubarbLipSync
from brain.voice.stt import StreamingSTT
from brain.voice.tts import TTSPool
from brain.voice.voice_select import SeedVoiceSelector

logger = logging.getLogger("deskmate.main")


@dataclass
class AppState:
    settings: Settings
    store: PersonalityStore
    router: Router
    evolution: AvatarEvolution
    local_pool: LLMPool
    tts_pool: TTSPool
    streaming_stt: StreamingSTT
    lipsync: RhubarbLipSync
    voice_selector: SeedVoiceSelector
    hub: OverlayHub
    desktop_bridge: DesktopPresenceBridge | None
    skills: SkillRegistry
    skill_state: SkillStateStore
    language: TurnLanguage
    personalities: PersonalityManager
    tokens: TokenSource  # the access token every client must present (brain/auth.py)
    permissions: (
        PermissionStore  # "always allow" answers (brain/skills/permissions.py)
    )
    approvals: ApprovalDesk  # questions waiting for the user's click
    capacity: InferenceCapacityGovernor  # when a background task may use the model (brain/capacity.py)
    skill_catalog: (
        SkillCatalog  # finding and loading skills (brain/skills/selection.py)
    )
    skill_runtime: (
        SkillRuntime  # where a skill's commands run (brain/skills/runtime.py)
    )
    tasks: TaskManager  # agents working on tasks (brain/agents/)
    interaction_active: bool = False
    idle: IdleCompanion | None = None  # what it does on its own (brain/idle/)
    idle_store: IdleStore | None = None
    last_activity: float = field(default_factory=time.monotonic)
    # Last window/screen telemetry from the sensing adapter, kept so a
    # (re)connecting overlay can be placed immediately instead of waiting
    # for the next window change.
    last_presence: tuple[WindowState | None, list[ScreenInfo]] | None = None
    last_placement: Placement | None = None
    background_tasks: list[asyncio.Task] = field(default_factory=list)
    # a finished task's file the companion offered to open, and when (monotonic)
    file_offer: tuple[str, float] | None = None
    # (text, created_at) of a return greeting that found no overlay connected;
    # delivered when one connects, unless it has gone stale.
    pending_greeting: tuple[str, float] | None = None
    # Jobs a skill queued to run once the current reply has been delivered:
    # (kind, requested name, resolved file or None).
    after_reply: list[tuple[str, str, Path | None]] = field(
        default_factory=list
    )
    # Throwaway builds for the Build page's Preview button (never published).
    # (language, notice kind) pairs already announced this run.
    language_notices: set[tuple[str, str]] = field(default_factory=set)
    previews: PreviewStore = field(default_factory=PreviewStore)

    def note_activity(self) -> None:
        """The user did something with the companion: what it was doing on its
        own stops, and the quiet time starts again."""
        self.last_activity = time.monotonic()
        if self.idle is not None:
            self.idle.stop_for_user()

    @property
    def auth_token(self) -> str:
        return self.tokens.current()
