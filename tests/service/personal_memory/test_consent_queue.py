# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""A proposal without an explicit request waits for confirmation instead of failing."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from chrys.foundation.events.bus import EventBus
from chrys.foundation.models.personal_memory import MemoryDraft, MemorySource
from chrys.kernel import Message
from chrys.service.personal_memory.consent import ConsentQueue, shared_queue
from chrys.service.personal_memory.runtime import PersonalMemoryRuntime
from chrys.service.personal_memory.store import MemoryStoreError, PersonalMemoryStore

_DRAFT = MemoryDraft("提交前先跑测试", "提交前先跑测试", "")
_REQUEST = MemorySource(session_id="one", quote="the results are in")


@pytest.fixture(autouse=True)
def _empty_queue():
    shared_queue().clear()
    yield
    shared_queue().clear()


def test_a_span_of_the_latest_message_is_queued_not_refused() -> None:
    queue = ConsentQueue()
    item = queue.offer(draft=_DRAFT, source=MemorySource(), request=_REQUEST)
    assert queue.pending("one") == (item,)
    with queue.answer("one", item.id) as reserved:
        assert reserved == item
        with pytest.raises(MemoryStoreError, match="No matching memory"), queue.answer("one", item.id):
            pytest.fail("an in-flight decision cannot be answered twice")
    assert not queue.pending("one")


def test_expired_proposals_disappear_instead_of_surfacing_later() -> None:
    now = [0.0]
    queue = ConsentQueue(ttl_seconds=10, clock=lambda: now[0])
    item = queue.offer(draft=_DRAFT, source=MemorySource(), request=_REQUEST)
    now[0] = 11.0
    assert queue.pending("one") == ()
    with pytest.raises(MemoryStoreError, match="No matching memory"), queue.answer("one", item.id):
        pytest.fail("an expired proposal cannot be answered")


def test_full_queue_preserves_its_displayed_batch_and_other_chats_can_offer() -> None:
    now = [0.0]
    queue = ConsentQueue(limit=2, clock=lambda: now[0])
    first = queue.offer(draft=replace(_DRAFT, title="A"), source=MemorySource(), request=_REQUEST)
    now[0] = 1.0
    second = queue.offer(draft=replace(_DRAFT, title="B"), source=MemorySource(), request=_REQUEST)
    now[0] = 2.0
    with pytest.raises(MemoryStoreError) as full:
        queue.offer(draft=replace(_DRAFT, title="C"), source=MemorySource(), request=_REQUEST)
    assert full.value.code == "memory_consent_full"
    assert queue.pending("one") == (first, second)
    other = queue.offer(draft=_DRAFT, source=MemorySource(), request=replace(_REQUEST, session_id="two"))
    assert queue.pending("two") == (other,)
    with queue.answer("one", first.id):
        pass
    third = queue.offer(draft=replace(_DRAFT, title="C"), source=MemorySource(), request=_REQUEST)
    assert queue.pending("one") == (second, third)


def _runtime(tmp_path) -> tuple[PersonalMemoryRuntime, PersonalMemoryStore]:
    store = PersonalMemoryStore(tmp_path / "memory.json")
    runtime = PersonalMemoryRuntime(bus=EventBus(), session_id="one", workspace=str(tmp_path), store=store)
    return runtime, store


_PROMPT = "The rollback drill notes live in the release checklist, and the staging pass confirmed them."


async def test_a_grounded_span_without_a_save_request_is_queued(tmp_path) -> None:
    runtime, store = _runtime(tmp_path)
    runtime.observe([Message("user", [_PROMPT])])
    await runtime.prepare([Message("user", [_PROMPT])])
    result = await runtime.propose_memory(
        title="Rollback drill",
        content="Verify rollback before release",
        when_to_use="release",
        kind="preference",
        source_quote="the staging pass confirmed them",
        save_now=True,
        intent_quote="the staging pass confirmed them",
    )
    payload = json.loads(result)
    assert payload["state"] == "awaiting-confirmation"
    assert payload["queued"]
    assert store.load().entries == ()
    assert len(shared_queue().pending("one")) == 1


async def test_an_invented_span_is_still_refused(tmp_path) -> None:
    runtime, store = _runtime(tmp_path)
    runtime.observe([Message("user", [_PROMPT])])
    await runtime.prepare([Message("user", [_PROMPT])])
    result = await runtime.propose_memory(
        title="Rollback drill",
        content="Verify rollback before release",
        when_to_use="release",
        kind="preference",
        source_quote="the staging pass confirmed them",
        save_now=True,
        intent_quote="we agreed to store this in memory",
    )
    assert result.startswith("Error:")
    assert store.load().entries == ()
    assert shared_queue().pending("one") == ()
