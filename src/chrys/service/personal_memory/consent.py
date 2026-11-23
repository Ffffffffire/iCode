# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Pending consent for saves the assistant proposed without an explicit request.

A proposal whose span is a real, unpasted, short excerpt of the user's latest
message is not refused: it waits here until the user confirms it. The queue is
process-local and time-bounded, so a missed confirmation expires instead of
surfacing days later.
"""

from __future__ import annotations

import secrets
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from threading import Lock

from chrys.foundation.events.personal_memory import PendingConsent
from chrys.foundation.models.personal_memory import MemoryDraft, MemorySource

from .store import MemoryStoreError

TTL_SECONDS = 24 * 60 * 60
MAX_PENDING = 20


class ConsentQueue:
    """Time-bounded, size-bounded store of proposals awaiting confirmation."""

    def __init__(
        self,
        *,
        ttl_seconds: float = TTL_SECONDS,
        limit: int = MAX_PENDING,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = ttl_seconds
        self._limit = limit
        self._clock = clock
        self._items: dict[str, PendingConsent] = {}
        self._answering: set[str] = set()
        self._lock = Lock()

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
        """Queue one proposal in its chat, preserving in-flight confirmations."""

        if not request.session_id:
            raise MemoryStoreError("A memory proposal needs an active chat.", code="memory_consent_missing")
        with self._lock:
            if len(self._pending(request.session_id)) >= self._limit:
                raise MemoryStoreError(
                    "Review the waiting proposals in /memory pending before offering another memory.",
                    code="memory_consent_full",
                )
            item = PendingConsent(
                id=secrets.token_hex(8),
                draft=draft,
                source=source,
                request=request,
                turn_id=turn_id,
                request_workspace=request_workspace,
                memory_id=memory_id,
                revision=revision,
                created_at=self._clock(),
            )
            self._items[item.id] = item
            return item

    def pending(self, session_id: str) -> tuple[PendingConsent, ...]:
        """Return only the proposals for this chat, oldest first."""

        with self._lock:
            return self._pending(session_id)

    def _pending(self, session_id: str) -> tuple[PendingConsent, ...]:
        self._sweep()
        return tuple(item for item in self._items.values() if item.request.session_id == session_id)

    @contextmanager
    def answer(self, session_id: str, consent_id: str) -> Generator[PendingConsent]:
        """Reserve the displayed proposal until its decision commits. Failed writes remain reviewable."""

        with self._lock:
            self._sweep()
            item = self._items.get(consent_id)
            if item is None or item.request.session_id != session_id or consent_id in self._answering:
                raise MemoryStoreError(
                    "No matching memory proposal is waiting in this chat.", code="memory_consent_missing"
                )
            self._answering.add(consent_id)
        answered = False
        try:
            yield item
            answered = True
        finally:
            with self._lock:
                self._answering.discard(consent_id)
                if answered:
                    self._items.pop(consent_id, None)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()

    def discard_referencing(self, removed_ids: set[str]) -> None:
        """A forgotten target or source also withdraws its pending proposals in every chat."""
        if removed_ids:
            with self._lock:
                for key, item in tuple(self._items.items()):
                    if not removed_ids.isdisjoint(item.reference_ids):
                        del self._items[key]

    def _sweep(self) -> None:
        cutoff = self._clock() - self._ttl
        expired = [key for key, item in self._items.items() if item.created_at <= cutoff and key not in self._answering]
        for key in expired:
            self._items.pop(key, None)


_SHARED = ConsentQueue()


def shared_queue() -> ConsentQueue:
    """The process-local proposals shared by the tool and its command handler."""

    return _SHARED
