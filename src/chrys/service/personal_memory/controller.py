# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Bus-facing personal memory operations; filesystem work stays off the UI loop."""

from __future__ import annotations

import asyncio

from chrys.foundation.events.bus import EventBus
from chrys.foundation.events.personal_memory import (
    PersonalMemoryChanged,
    PersonalMemoryCommand,
    PersonalMemoryTrace,
)
from chrys.foundation.models.personal_memory import MemorySnapshot, MemorySource

from .consent import ConsentQueue
from .store import MemoryStoreError, PersonalMemoryStore


class PersonalMemoryController:
    def __init__(self, bus: EventBus, store: PersonalMemoryStore | None = None) -> None:
        self._bus = bus
        self._store = store if store is not None else PersonalMemoryStore()
        self._inbox = ConsentQueue(self._store)

    async def handle(self, event: PersonalMemoryCommand) -> None:
        traces: list[PersonalMemoryTrace] = []
        try:
            reply = await asyncio.to_thread(self._reply, event, traces)
        except MemoryStoreError as error:
            reply = PersonalMemoryChanged(
                request_id=event.event_id, error=str(error), error_code=error.code, session_id=event.session_id
            )
        except OSError:
            reply = PersonalMemoryChanged(
                request_id=event.event_id,
                error="Personal memory could not be saved. Check local file access.",
                error_code="memory_unavailable",
                session_id=event.session_id,
            )
        await self._bus.publish(reply)
        for trace in traces:
            await self._bus.publish(trace)

    def _reply(self, event: PersonalMemoryCommand, traces: list[PersonalMemoryTrace]) -> PersonalMemoryChanged:
        reply = PersonalMemoryChanged(request_id=event.event_id, session_id=event.session_id)
        if event.action != "consent_list":
            try:
                reply = self._apply_command(event, traces)
            except MemoryStoreError as error:
                if error.code != "memory_consent_missing":
                    raise
                # Another reviewer may already have answered. Return the current count with the error.
                reply.error, reply.error_code = str(error), error.code
        if event.review_workspace or event.action in {
            "consent_list",
            "consent_confirm",
            "consent_decline",
            "forget",
            "batch_forget",
        }:
            reply.review_workspace = event.review_workspace
            reply.consent_generation, reply.consents = self._inbox.review(
                event.session_id or "", event.review_workspace
            )
        return reply

    def _apply_command(self, event: PersonalMemoryCommand, traces: list[PersonalMemoryTrace]) -> PersonalMemoryChanged:
        history = None
        revisions = None
        saved_memory_id = ""
        previous = self._store.load() if event.action == "save" else None
        if event.action == "history":
            snapshot, history = self._store.history_page(before=event.before_sequence)
        elif event.action == "revisions":
            revisions = self._store.revisions(
                event.memory_id, before_revision=event.before_revision, expected_revision=event.revision
            )
            snapshot = self._store.load()
        elif event.action in {"consent_confirm", "consent_decline"}:
            accept = event.action == "consent_confirm"
            item, saved_memory_id = self._inbox.answer(
                event.session_id or "", event.consent_id, accept=accept, workspace=event.review_workspace
            )
            if accept:
                traces.append(
                    PersonalMemoryTrace(
                        kind="save_committed",
                        outcome="consent",
                        entries=1,
                        session_id=event.session_id,
                        turn_id=item.turn_id,
                        opening_item_id=item.request.item_id,
                    )
                )
            traces.append(
                PersonalMemoryTrace(
                    kind="consent_resolved",
                    outcome="confirmed" if accept else "declined",
                    session_id=event.session_id,
                    turn_id=item.turn_id,
                    opening_item_id=item.request.item_id,
                )
            )
            snapshot = self._store.load()
        else:
            snapshot, saved_memory_id = self._apply(event)
        return PersonalMemoryChanged(
            request_id=event.event_id,
            snapshot=snapshot,
            session_id=event.session_id,
            saved_memory_id=saved_memory_id,
            saved_changed=previous is None or previous.entries != snapshot.entries,
            used_bytes=self._store.used_bytes,
            history=history,
            revisions=revisions,
        )

    def _apply(self, event: PersonalMemoryCommand) -> tuple[MemorySnapshot, str]:
        saved_memory_id = ""
        if event.action == "load":
            return self._store.maintain(notify=False), ""
        if event.action == "save":
            if event.draft is None:
                raise MemoryStoreError("Memory content is required.")
            saved = self._store.save(
                event.draft,
                MemorySource(session_id=event.session_id or "", role="user"),
                memory_id=event.memory_id,
                revision=event.revision,
            )
            saved_memory_id = saved.id
        elif event.action == "state":
            return self._store.set_state(
                event.memory_id, event.revision, event.state, session_id=event.session_id or ""
            ), ""
        elif event.action in {"forget", "batch_forget"}:
            references = ((event.memory_id, event.revision),) if event.action == "forget" else event.references
            return self._store.forget_many(references), ""
        elif event.action == "batch_state":
            return self._store.set_states(event.references, event.state, session_id=event.session_id or ""), ""
        elif event.action == "settings":
            return self._store.configure(event.mode, event.capture, auto_save=event.auto_save), ""
        elif event.action == "notifications":
            return self._store.set_buddy_notifications(event.buddy_notifications), ""
        elif event.action == "dismiss_review":
            return self._store.dismiss_review(), ""
        elif event.action == "feedback":
            return self._store.feedback(
                event.memory_id,
                event.revision,
                event.outcome,
                session_id=event.session_id or "",
                turn_id=event.turn_id,
                source=MemorySource(session_id=event.session_id or "", role="user"),
            ), ""
        elif event.action == "follow_up":
            if event.follow_up is None:
                raise MemoryStoreError("Follow-up details are required.")
            updated = self._store.update_follow_up(
                event.memory_id,
                event.revision,
                event.follow_up,
                MemorySource(session_id=event.session_id or "", role="user"),
            )
            saved_memory_id = updated.id
        return self._store.load(), saved_memory_id
