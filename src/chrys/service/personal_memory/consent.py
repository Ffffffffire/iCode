# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""The user's review inbox for proposed writes, shared by chats using the same catalog."""

from __future__ import annotations

import secrets
from time import time

from chrys.foundation.events.personal_memory import PendingConsent
from chrys.foundation.models.personal_memory import MemoryDraft, MemorySource

from .store import MemoryStoreError, PersonalMemoryStore, workspace_key


class ConsentQueue:
    def __init__(self, store: PersonalMemoryStore) -> None:
        self._store = store

    def offer(
        self,
        *,
        draft: MemoryDraft,
        source: MemorySource,
        request: MemorySource,
        turn_id: str = "",
        request_workspace: str = "",
        memory_id: str = "",
        revision: int = 0,
    ) -> PendingConsent:
        if not request.session_id:
            raise MemoryStoreError("A memory proposal needs an active chat.", code="memory_consent_missing")
        item = PendingConsent(
            id=secrets.token_hex(8),
            draft=draft,
            source=source,
            request=request,
            turn_id=turn_id,
            request_workspace=workspace_key(request_workspace),
            memory_id=memory_id,
            revision=revision,
            created_at=time(),
        )
        self._store.add_proposal(item)
        return item

    def review(self, session_id: str, workspace: str = "") -> tuple[int, tuple[PendingConsent, ...]]:
        """A workspace review includes its earlier chats. A chat-only command stays in its own chat."""
        return self._store.pending_proposals(session_id, workspace_key(workspace))

    def pending(self, session_id: str, workspace: str = "") -> tuple[PendingConsent, ...]:
        return self.review(session_id, workspace)[1]

    def answer(
        self, session_id: str, consent_id: str, *, accept: bool, workspace: str = ""
    ) -> tuple[PendingConsent, str]:
        item = next((p for p in self.pending(session_id, workspace) if p.id == consent_id), None)
        if item is None:
            raise MemoryStoreError("No matching memory proposal is waiting here.", code="memory_consent_missing")
        if not accept:
            self._store.decline_proposal(item)
            return item, ""
        saved = self._store.save(
            item.draft,
            item.source,
            memory_id=item.memory_id,
            revision=item.revision,
            request_workspace=item.request_workspace,
            turn_id=item.turn_id,
            authorization="consent",
            confirmed_proposal=item,
        )
        return item, saved.id
