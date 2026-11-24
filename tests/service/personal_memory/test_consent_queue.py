# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""A proposal without an explicit request waits for confirmation instead of failing."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from time import time

import pytest

from chrys.foundation.events.bus import EventBus
from chrys.foundation.models.personal_memory import MemoryDraft, MemorySource
from chrys.kernel import Message
from chrys.service.personal_memory.consent import ConsentQueue
from chrys.service.personal_memory.runtime import PersonalMemoryRuntime
from chrys.service.personal_memory.store import MemoryStoreError, PersonalMemoryStore

_DRAFT = MemoryDraft("提交前先跑测试", "提交前先跑测试", "")
_REQUEST = MemorySource(session_id="one", quote="the results are in")


def test_older_proposal_survives_restart_and_can_be_reviewed_in_a_new_project_chat(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "memory.json"
    queue = ConsentQueue(PersonalMemoryStore(path))
    eight_days_ago = time() - 8 * 24 * 60 * 60
    with monkeypatch.context() as clock:
        clock.setattr("chrys.service.personal_memory.consent.time", lambda: eight_days_ago)
        item = queue.offer(draft=_DRAFT, source=_REQUEST, request=_REQUEST, request_workspace=str(tmp_path))
    reopened = PersonalMemoryStore(path)
    inbox = ConsentQueue(reopened)
    assert inbox.pending("new", str(tmp_path)) == (item,)
    assert not inbox.pending("new") and not inbox.pending("new", str(tmp_path / "other"))
    assert not reopened.load().entries
    _, saved_id = inbox.answer("new", item.id, accept=True, workspace=str(tmp_path))
    assert [(e.id, e.source) for e in reopened.load().entries] == [(saved_id, _REQUEST)]
    assert not queue.pending("one")


def test_two_reviewers_can_commit_each_proposal_only_once(tmp_path: Path) -> None:
    path = tmp_path / "memory.json"
    queue = ConsentQueue(PersonalMemoryStore(path))
    item = queue.offer(draft=_DRAFT, source=_REQUEST, request=_REQUEST)

    def confirm() -> str:
        try:
            ConsentQueue(PersonalMemoryStore(path)).answer("one", item.id, accept=True)
        except MemoryStoreError as error:
            return error.code
        return "saved"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(confirm) for _ in range(2)]
    assert sorted(f.result() for f in results) == ["memory_consent_missing", "saved"]
    assert len(PersonalMemoryStore(path).load().entries) == 1


def test_full_queue_preserves_its_displayed_batch_and_other_chats_can_offer(tmp_path: Path) -> None:
    queue = ConsentQueue(PersonalMemoryStore(tmp_path / "memory.json"))
    batch = tuple(
        queue.offer(draft=replace(_DRAFT, title=str(n)), source=MemorySource(), request=_REQUEST) for n in range(20)
    )
    with pytest.raises(MemoryStoreError) as full:
        queue.offer(draft=replace(_DRAFT, title="C"), source=MemorySource(), request=_REQUEST)
    assert full.value.code == "memory_consent_full"
    assert queue.pending("one") == batch
    other = queue.offer(draft=_DRAFT, source=MemorySource(), request=replace(_REQUEST, session_id="two"))
    assert queue.pending("two") == (other,)
    queue.answer("one", batch[0].id, accept=False)
    third = queue.offer(draft=replace(_DRAFT, title="C"), source=MemorySource(), request=_REQUEST)
    assert queue.pending("one") == (*batch[1:], third)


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
    assert len(ConsentQueue(store).pending("one")) == 1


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
    assert ConsentQueue(store).pending("one") == ()
