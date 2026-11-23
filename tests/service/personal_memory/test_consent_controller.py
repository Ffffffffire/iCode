# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""The panel lists, confirms and drops proposals that waited for consent."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from chrys.foundation.events.bus import EventBus
from chrys.foundation.events.personal_memory import PersonalMemoryChanged, PersonalMemoryCommand, PersonalMemoryTrace
from chrys.foundation.models.personal_memory import MemoryDraft, MemoryRelation, MemorySource
from chrys.foundation.trajectory.metadata import ANALYTICS_ITEM_ID_KEY
from chrys.kernel import Message
from chrys.service.personal_memory.consent import shared_queue
from chrys.service.personal_memory.controller import PersonalMemoryController
from chrys.service.personal_memory.runtime import PersonalMemoryRuntime
from chrys.service.personal_memory.store import PersonalMemoryStore

_DRAFT = MemoryDraft("提交前先跑测试", "提交前先跑测试", "")


@pytest.fixture(autouse=True)
def _empty_queue():
    shared_queue().clear()
    yield
    shared_queue().clear()


async def _setup(tmp_path) -> tuple[PersonalMemoryController, PersonalMemoryStore, list[PersonalMemoryChanged]]:
    store = PersonalMemoryStore(tmp_path / "memory.json")
    bus = EventBus()
    replies: list[PersonalMemoryChanged] = []

    async def record(event: PersonalMemoryChanged) -> None:
        replies.append(event)

    await bus.subscribe(PersonalMemoryChanged, record)
    return PersonalMemoryController(bus, store), store, replies


def _queue_one() -> str:
    item = shared_queue().offer(draft=_DRAFT, source=MemorySource(), request=MemorySource(session_id="one", quote="s"))
    return item.id


async def _send(controller: PersonalMemoryController, **kwargs) -> None:
    await controller.handle(PersonalMemoryCommand(session_id="one", **kwargs))


async def test_listing_shows_waiting_proposals(tmp_path) -> None:
    controller, _store, replies = await _setup(tmp_path)
    consent_id = _queue_one()
    await _send(controller, action="consent_list")
    assert [(item.id, item.draft.title) for item in replies[-1].consents] == [(consent_id, "提交前先跑测试")]


async def test_confirming_writes_the_entry_and_empties_the_queue(tmp_path) -> None:
    controller, store, replies = await _setup(tmp_path)
    consent_id = _queue_one()
    await _send(controller, action="consent_confirm", consent_id=consent_id)
    assert shared_queue().pending("one") == ()
    assert [entry.draft.title for entry in store.load().entries] == ["提交前先跑测试"]
    assert replies[-1].saved_memory_id


async def test_declining_writes_nothing(tmp_path) -> None:
    controller, store, _replies = await _setup(tmp_path)
    consent_id = _queue_one()
    await _send(controller, action="consent_decline", consent_id=consent_id)
    assert store.load().entries == ()
    assert shared_queue().pending("one") == ()


async def test_answering_twice_reports_the_missing_proposal(tmp_path) -> None:
    controller, _store, replies = await _setup(tmp_path)
    consent_id = _queue_one()
    await _send(controller, action="consent_confirm", consent_id=consent_id)
    await _send(controller, action="consent_confirm", consent_id=consent_id)
    assert replies[-1].error_code == "memory_consent_missing"


async def test_confirming_records_a_consent_trace(tmp_path) -> None:
    controller, _store, _replies = await _setup(tmp_path)
    traces = []

    async def collect(event) -> None:
        traces.append(event)

    await controller._bus.subscribe(PersonalMemoryTrace, collect)
    consent_id = _queue_one()
    await _send(controller, action="consent_confirm", consent_id=consent_id)
    assert [(trace.kind, trace.outcome) for trace in traces] == [
        ("save_committed", "consent"),
        ("consent_resolved", "confirmed"),
    ]


async def test_declining_records_that_it_was_declined(tmp_path) -> None:
    controller, _store, _replies = await _setup(tmp_path)
    traces = []

    async def collect(event) -> None:
        traces.append(event)

    await controller._bus.subscribe(PersonalMemoryTrace, collect)
    consent_id = _queue_one()
    await _send(controller, action="consent_decline", consent_id=consent_id)
    assert [(trace.kind, trace.outcome) for trace in traces] == [("consent_resolved", "declined")]


async def test_tool_proposal_is_visible_to_its_chat_and_preserves_correction_on_consent(tmp_path) -> None:
    controller, store, replies = await _setup(tmp_path)
    traces = []

    async def collect(event: PersonalMemoryTrace) -> None:
        traces.append(event)

    await controller._bus.subscribe(PersonalMemoryTrace, collect)
    runtime = PersonalMemoryRuntime(bus=controller._bus, session_id="one", workspace=str(tmp_path), store=store)
    original = store.save(
        MemoryDraft("Release check", "Review release flags", "release", workspace=str(tmp_path)), MemorySource()
    )
    phrase = "Review the staging flags as well"
    opening_id = "a" * 32
    runtime.observe([Message("user", [phrase], additional_properties={ANALYTICS_ITEM_ID_KEY: opening_id})])
    await runtime.recall_memory(original.id, for_update=True)
    result = json.loads(
        await runtime.propose_memory(
            title="Expanded release check",
            content=phrase,
            when_to_use="during staging",
            kind="preference",
            source_quote=phrase,
            intent_quote=phrase,
            save_now=True,
            replaces_id=original.id,
            replaces_revision=original.revision,
        )
    )
    consent_id = result["queued"]
    assert [(t.kind, t.session_id) for t in traces if t.kind == "consent_asked"] == [("consent_asked", "one")]
    assert replies[-1].session_id == "one" and replies[-1].consents
    await _send(controller, action="consent_list")
    assert replies[-1].consents
    for other_session in ("two", ""):
        await controller.handle(
            PersonalMemoryCommand(action="consent_confirm", session_id=other_session, consent_id=consent_id)
        )
        assert replies[-1].error_code == "memory_consent_missing"
    await _send(controller, action="consent_confirm", consent_id=consent_id)
    assert not replies[-1].error, replies[-1].error
    (updated,) = store.load().entries
    assert (updated.id, updated.revision, updated.draft.workspace) == (
        original.id,
        original.revision + 1,
        original.draft.workspace,
    )
    assert updated.draft.content == phrase
    assert updated.source.quote == phrase
    assert traces[-1].opening_item_id == opening_id
    assert traces[-1].turn_id == next(t.turn_id for t in traces if t.kind == "consent_asked")


async def test_failed_save_leaves_the_proposal_available_for_retry(tmp_path, monkeypatch) -> None:
    controller, store, replies = await _setup(tmp_path)
    consent_id = _queue_one()

    def unavailable(*_args, **_kwargs):
        raise OSError("disk unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(store, "save", unavailable)
        await _send(controller, action="consent_confirm", consent_id=consent_id)
        assert replies[-1].error_code == "memory_unavailable"
    await _send(controller, action="consent_confirm", consent_id=consent_id)
    assert replies[-1].saved_memory_id
    assert len(store.load().entries) == 1


async def test_reentrant_commands_trace_only_their_own_chat_and_decision(tmp_path) -> None:
    controller, _store, _replies = await _setup(tmp_path)
    first = _queue_one()
    second = shared_queue().offer(
        draft=_DRAFT, source=MemorySource(), request=MemorySource(session_id="two", quote="s")
    )
    confirm = PersonalMemoryCommand(action="consent_confirm", session_id="one", consent_id=first)
    traces = []

    async def answer_second(event: PersonalMemoryChanged) -> None:
        if event.request_id == confirm.event_id:
            await controller.handle(
                PersonalMemoryCommand(action="consent_decline", session_id="two", consent_id=second.id)
            )

    async def collect(event: PersonalMemoryTrace) -> None:
        traces.append((event.session_id, event.kind, event.outcome))

    await controller._bus.subscribe(PersonalMemoryChanged, answer_second)
    await controller._bus.subscribe(PersonalMemoryTrace, collect)
    await controller.handle(confirm)
    assert traces == [
        ("two", "consent_resolved", "declined"),
        ("one", "save_committed", "consent"),
        ("one", "consent_resolved", "confirmed"),
    ]


async def test_changed_target_keeps_newer_revision_and_does_not_become_a_new_entry(tmp_path) -> None:
    controller, store, replies = await _setup(tmp_path)
    entry = store.save(_DRAFT, MemorySource())
    proposal = shared_queue().offer(
        draft=replace(_DRAFT, title="Updated", content="Confirm staging before publishing"),
        source=MemorySource(),
        request=MemorySource(session_id="one", quote="staging"),
        memory_id=entry.id,
        revision=entry.revision,
        request_workspace=str(tmp_path),
    )
    newer = store.save(
        replace(_DRAFT, content="Independently edited"), MemorySource(), memory_id=entry.id, revision=entry.revision
    )
    await _send(controller, action="consent_confirm", consent_id=proposal.id)
    assert replies[-1].error
    assert store.load().entries == (newer,)
    assert shared_queue().pending("one") == (proposal,)


@pytest.mark.parametrize("batch", [False, True])
async def test_forget_withdraws_pending_corrections_and_their_sources_across_chats(tmp_path, batch: bool) -> None:
    controller, store, replies = await _setup(tmp_path)
    base = store.save(_DRAFT, MemorySource())
    method = MemoryDraft(
        "Release method",
        "Use the verified staging procedure",
        "deployment",
        relations=(MemoryRelation(base.id, base.revision, "derived_from", "verified check"),),
    )
    derived = store.save(method, MemorySource())
    request = MemorySource(session_id="two", quote="review")
    queue = shared_queue()

    def correct(memory_id: str):
        return queue.offer(draft=_DRAFT, source=MemorySource(), request=request, memory_id=memory_id, revision=1)

    correct(base.id)
    correct(derived.id)
    queue.offer(draft=method, source=MemorySource(), request=request)
    unrelated = queue.offer(draft=_DRAFT, source=MemorySource(), request=request)
    if batch:
        await _send(controller, action="batch_forget", references=((base.id, base.revision),))
    else:
        await _send(controller, action="forget", memory_id=base.id, revision=base.revision)
    assert not replies[-1].error
    assert not store.load().entries
    assert queue.pending("two") == (unrelated,)
    # An inspection that raced the forget can still enqueue the stale draft afterwards.
    correct(derived.id)
    await controller.handle(PersonalMemoryCommand(action="consent_list", session_id="two"))
    assert replies[-1].consents == (unrelated,)
