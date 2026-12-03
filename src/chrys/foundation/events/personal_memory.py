# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Personal memory commands and replies on the frontend/backend event bus."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from chrys.foundation.events.types import Event
from chrys.foundation.models.personal_memory import (
    DreamProgress,
    MemoryActivity,
    MemoryDraft,
    MemoryFeedback,
    MemoryFollowUp,
    MemoryMode,
    MemoryRevision,
    MemorySnapshot,
    MemorySource,
    MemoryState,
)


@dataclass(frozen=True, slots=True, kw_only=True)
class PendingConsent:
    """One immutable proposal as shown to the user and applied on confirmation."""

    id: str
    draft: MemoryDraft
    source: MemorySource
    request: MemorySource
    turn_id: str
    request_workspace: str
    memory_id: str
    revision: int
    created_at: float

    @property
    def reference_ids(self) -> set[str]:
        ids = {relation.memory_id for relation in self.draft.relations}
        if self.memory_id:
            ids.add(self.memory_id)
        return ids


@dataclass(kw_only=True)
class PersonalMemoryTrace(Event):
    """One memory tool outcome, recorded in the trajectory by whoever owns the recorder.

    The recorder accepts outcome metadata and an optional opening message ID.
    """

    kind: Literal["save_committed", "save_rejected", "recall_served", "consent_asked", "consent_resolved"] = (
        "recall_served"
    )
    code: str = ""
    view: str = ""
    entries: int = 0
    characters: int = 0
    outcome: str = ""
    state: MemoryState | Literal[""] = ""
    authorization: str = ""
    turn_id: str = ""
    opening_item_id: str = ""


@dataclass(kw_only=True)
class PersonalMemoryCommand(Event):
    action: Literal[
        "load",
        "save",
        "state",
        "forget",
        "settings",
        "notifications",
        "dreaming",
        "dream_now",
        "feedback",
        "follow_up",
        "history",
        "batch_state",
        "batch_forget",
        "revisions",
        "knowledge",
        "dismiss_review",
        "consent_list",
        "consent_confirm",
        "consent_decline",
    ] = "load"
    memory_id: str = ""
    revision: int = 0
    draft: MemoryDraft | None = None
    state: MemoryState = "active"
    mode: MemoryMode = "auto"
    capture: bool = False
    auto_save: bool | None = None
    buddy_notifications: bool = False
    dreaming: bool = False
    outcome: MemoryFeedback = "not_applicable"
    turn_id: str = ""
    follow_up: MemoryFollowUp | None = None
    references: tuple[tuple[str, int], ...] = ()
    before_sequence: int = 0
    before_revision: int = 0
    consent_id: str = ""
    review_workspace: str = ""


@dataclass(kw_only=True)
class PersonalMemoryChanged(Event):
    dream_progress: DreamProgress | None = None
    request_id: str = ""
    snapshot: MemorySnapshot | None = None
    error: str = ""
    saved_memory_id: str = ""
    saved_changed: bool = True
    attempted_title: str = ""
    error_code: str = ""
    used_bytes: int = 0
    history: tuple[MemoryActivity, ...] | None = None
    revisions: tuple[MemoryRevision, ...] | None = None
    knowledge_markdown: str | None = None
    consents: tuple[PendingConsent, ...] | None = None
    review_workspace: str = ""
    consent_generation: int = 0
