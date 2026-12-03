# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Bus-facing personal memory operations; filesystem work stays off the UI loop."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from contextlib import suppress
from functools import partial
from typing import TYPE_CHECKING

from chrys.foundation.events.bus import EventBus
from chrys.foundation.events.personal_memory import (
    PersonalMemoryChanged,
    PersonalMemoryCommand,
    PersonalMemoryTrace,
)
from chrys.foundation.models.personal_memory import DreamProgress, MemorySnapshot, MemorySource
from chrys.service.profiles.models.schema import is_model_profile_selectable

from .consent import ConsentQueue
from .dream_model import analyze
from .dreaming import DreamWorker, last_progress, next_weekly_at
from .store import MemoryStoreError, PersonalMemoryStore

if TYPE_CHECKING:
    from chrys.service.profiles.models.schema import ModelProfile
    from chrys.service.state.store import StateStore

_log = logging.getLogger(__name__)


class PersonalMemoryController:
    def __init__(
        self, bus: EventBus, store: PersonalMemoryStore | None = None, *, sessions: StateStore | None = None
    ) -> None:
        self._bus = bus
        self._store = store if store is not None else PersonalMemoryStore()
        self._inbox = ConsentQueue(self._store)
        self._dream = DreamWorker(self._store, sessions) if sessions is not None else None
        self._wake = asyncio.Event()
        self._supervisor: asyncio.Task[None] | None = None
        self._sweep: asyncio.Task[DreamProgress] | None = None
        self._requested = False
        self._running_manual = False
        self._profile: Callable[[], ModelProfile | None] = lambda: None

    def start_background(self, profile: Callable[[], ModelProfile | None], idle: Callable[[], bool]) -> None:
        if self._dream is not None and self._supervisor is None:
            self._profile = profile
            self._supervisor = asyncio.create_task(
                self._run_background(self._dream, profile, idle), name="personal-memory-dreaming"
            )

    async def close_background(self) -> None:
        if self._supervisor is not None:
            self._supervisor.cancel()
            with suppress(asyncio.CancelledError):
                await self._supervisor
            self._supervisor = None

    async def _run_background(
        self, worker: DreamWorker, profile: Callable[[], ModelProfile | None], idle: Callable[[], bool]
    ) -> None:
        while True:
            self._wake.clear()
            # Other windows can change the setting. This refresh only reads local state.
            delay = 3600.0
            try:
                config = await asyncio.to_thread(self._store.load)
                manual = self._requested
                self._requested = False
                due = 0.0
                if config.dreaming and not manual and config.mode != "off":
                    due = await asyncio.to_thread(next_weekly_at, self._store.path) - time.time()
                if due > 0:
                    delay = min(delay, due)
                elif config.mode != "off" and (manual or config.dreaming):
                    model = profile()
                    if model is None or not is_model_profile_selectable(model) or (not manual and not idle()):
                        delay = 300
                    else:
                        previous_count = 0

                        async def notify(status: DreamProgress) -> None:
                            nonlocal previous_count
                            snapshot = None
                            if status.proposed != previous_count:
                                previous_count = status.proposed
                                snapshot = await asyncio.to_thread(self._store.load)
                            await self._bus.publish(
                                PersonalMemoryChanged(
                                    dream_progress=status, snapshot=snapshot, used_bytes=self._store.used_bytes
                                )
                            )

                        self._running_manual = manual
                        self._sweep = asyncio.create_task(
                            worker.sweep(
                                partial(analyze, model),
                                manual=manual,
                                available=lambda requested=manual, selected=model: (
                                    requested or (idle() and profile() == selected)
                                ),
                                notify=notify,
                            )
                        )
                        try:
                            await self._sweep
                        finally:
                            self._sweep = None
                            self._running_manual = False
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if task is None or task.cancelling():
                    raise
            except Exception as error:
                _log.warning("Background memory review will retry (%s)", type(error).__name__)
                worker.progress = DreamProgress("retry", errors=1)
                await self._bus.publish(PersonalMemoryChanged(dream_progress=worker.progress))
                delay = 3600
            with suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=delay)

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
        if event.action == "dream_now" and reply.snapshot is not None:
            profile = self._profile()
            if reply.snapshot.mode == "off":
                reply.error, reply.error_code = "Personal memory is off.", "memory_disabled"
            elif self._dream is None or profile is None or not is_model_profile_selectable(profile):
                reply.error, reply.error_code = "Select a model before starting Dreaming.", "dream_model_missing"
            elif self._sweep is None:
                self._requested = True
                self._wake.set()
        if self._dream is not None and reply.snapshot is not None:
            if self._sweep is not None:
                reply.dream_progress = self._dream.progress
            elif self._requested:
                reply.dream_progress = DreamProgress("scanning")
            else:
                reply.dream_progress = await asyncio.to_thread(last_progress, self._store.path)
            if event.action in ("settings", "dreaming"):
                if reply.snapshot.mode == "off":
                    self._requested = False
                if self._sweep is not None and (
                    reply.snapshot.mode == "off" or (not self._running_manual and not reply.snapshot.dreaming)
                ):
                    self._sweep.cancel()
                self._wake.set()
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
        knowledge_markdown = None
        saved_memory_id = ""
        previous = self._store.load() if event.action == "save" else None
        if event.action == "history":
            snapshot, history = self._store.history_page(before=event.before_sequence)
        elif event.action == "revisions":
            revisions = self._store.revisions(
                event.memory_id, before_revision=event.before_revision, expected_revision=event.revision
            )
            snapshot = self._store.load()
        elif event.action == "knowledge":
            knowledge_markdown = self._store.knowledge_page(event.memory_id, event.revision)
            snapshot = self._store.load()
        elif event.action in {"consent_confirm", "consent_decline"}:
            accept = event.action == "consent_confirm"
            item, saved_memory_id = self._inbox.answer(
                event.session_id or "", event.consent_id, accept=accept, workspace=event.review_workspace
            )
            snapshot = self._store.load()
            if accept:
                saved = next((entry for entry in snapshot.entries if entry.id == saved_memory_id), None)
                traces.append(
                    PersonalMemoryTrace(
                        kind="save_committed",
                        outcome="consent",
                        state=saved.state if saved else "",
                        authorization="consent",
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
        else:
            snapshot, saved_memory_id = self._apply(event)
            if event.action == "save" and event.session_id and saved_memory_id and previous is not None:
                saved = next((entry for entry in snapshot.entries if entry.id == saved_memory_id), None)
                if saved is not None:
                    traces.append(
                        PersonalMemoryTrace(
                            kind="save_committed",
                            session_id=event.session_id,
                            entries=1,
                            outcome="unchanged" if saved in previous.entries else "new",
                            state=saved.state,
                            authorization="manual",
                        )
                    )
        return PersonalMemoryChanged(
            request_id=event.event_id,
            snapshot=snapshot,
            session_id=event.session_id,
            saved_memory_id=saved_memory_id,
            saved_changed=previous is None or previous.entries != snapshot.entries,
            used_bytes=self._store.used_bytes,
            history=history,
            revisions=revisions,
            knowledge_markdown=knowledge_markdown,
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
        elif event.action == "dreaming":
            return self._store.set_dreaming(event.dreaming), ""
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
