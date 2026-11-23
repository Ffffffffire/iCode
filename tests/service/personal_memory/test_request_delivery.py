# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Exercise the request boundary with a real catalog and the production reminder source."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from chrys.foundation.events.bus import EventBus
from chrys.foundation.models.personal_memory import MemoryDraft, MemorySource
from chrys.foundation.trajectory.metadata import ensure_analytics_item_id
from chrys.kernel import Agent, Content, Message
from chrys.service.agent_middleware.system_reminder import SystemReminderMiddleware
from chrys.service.llm.mock import MockChatClient, MockResponse
from chrys.service.personal_memory.runtime import PersonalMemoryRuntime
from chrys.service.personal_memory.store import PersonalMemoryStore
from chrys.service.tools.kinds import tool
from tests.support.reminder_calls import enrich_call


async def test_preparing_without_a_provider_request_cannot_claim_delivery(tmp_path: Path) -> None:
    store = PersonalMemoryStore(tmp_path / "memory.json")
    entry = store.save(MemoryDraft("Rollback drill", "Inspect the staging log", "rollback drill"), MemorySource())
    runtime = PersonalMemoryRuntime(bus=EventBus(), session_id="session", workspace=str(tmp_path), store=store)
    reminder = SystemReminderMiddleware(personal_memory=runtime)
    reminder.prepare_turn()
    prepared = await enrich_call(reminder, [Message("user", ["Review the rollback drill"])], requests=0)
    assert entry.draft.content in prepared[-1].text
    assert not any(event.action == "provided" for event in store.history())
    assert (await runtime.review_memory(entry.id, 1, "applied", "Plan the drill")).startswith("Error:")


async def test_same_turn_revalidates_a_revision_and_an_off_switch_between_requests(tmp_path: Path) -> None:
    store = PersonalMemoryStore(tmp_path / "memory.json")
    old = store.save(MemoryDraft("Rollback drill", "Old staging checklist", "rollback drill"), MemorySource())
    runtime = PersonalMemoryRuntime(bus=EventBus(), session_id="session", workspace=str(tmp_path), store=store)
    reminder = SystemReminderMiddleware(personal_memory=runtime)
    reminder.prepare_turn()
    user = Message("user", ["Review the rollback drill"])
    assert old.draft.content in (await enrich_call(reminder, [user]))[0].text
    other_window = PersonalMemoryStore(store.path)
    revised = other_window.save(
        replace(old.draft, content="Current staging checklist"), MemorySource(), memory_id=old.id, revision=1
    )
    reminder.prepare_turn(preserve_turn_reminders=True)
    updated = (await enrich_call(reminder, [user]))[0].text
    assert revised.draft.content in updated
    assert old.draft.content not in updated
    other_window.configure("off", False)
    withdrawn = (await enrich_call(reminder, [user]))[0].text
    assert revised.draft.content not in withdrawn
    assert "withdrawn" in withdrawn
    assert user.text == "Review the rollback drill"


@pytest.mark.parametrize("stored", [False, True], ids=["full-history", "provider-delta"])
async def test_real_tool_results_keep_their_delivery_identity_and_withdraw_between_calls(
    tmp_path: Path, stored: bool
) -> None:
    store = PersonalMemoryStore(tmp_path / "memory.json")
    store.configure("manual", False)
    entry = store.save(MemoryDraft("Cache", "Look in the staging manifest", "stale cache"), MemorySource())
    runtime = PersonalMemoryRuntime(bus=EventBus(), session_id="one", workspace=str(tmp_path), store=store)
    reminder = SystemReminderMiddleware(personal_memory=runtime)
    reminder.prepare_turn()
    handle = "response-one" if stored else ""
    client = MockChatClient(
        [
            MockResponse(tool_calls=[("recall_memory", "r", {"query": entry.id})], conversation_id=handle),
            MockResponse(tool_calls=[("finish_review", "done", {})], conversation_id=handle),
            MockResponse(text="Finished", conversation_id=handle),
        ]
    )

    @tool(kind="context")
    def finish_review() -> str:
        """Close the library from another window before the next request."""
        assert store.load().recalls[0].provided[0].memory_id == entry.id
        PersonalMemoryStore(store.path).configure("off", False)
        return "Review complete"

    user = Message("user", ["Look up the entry I asked about"])
    ensure_analytics_item_id(user.additional_properties)
    async with Agent(
        client=client, tools=[runtime.recall_memory, finish_review], middleware=[*runtime.middleware(), reminder]
    ) as agent:
        await agent.run([user])
    second = client.call_history[1][0]
    assert any(c.type == "function_result" and entry.draft.content in str(c.result) for m in second for c in m.contents)
    final = client.call_history[-1][0]
    assert all(entry.draft.content not in str(c.result) for m in final for c in m.contents)
    assert any("withdrawn" in m.text for m in final)
    assert any(c.result == "Review complete" for m in final for c in m.contents)
    assert len([e for e in store.history() if e.action == "provided"]) == 1


@pytest.mark.parametrize("stored_scope", ["workdir", "project"])
async def test_superseded_inspection_and_unrelated_result_with_the_same_id_keep_their_exchanges(
    tmp_path: Path, stored_scope: str
) -> None:
    store = PersonalMemoryStore(tmp_path / "memory.json")
    entry = store.save(
        MemoryDraft("Cache", "Read original manifest", "stale cache", workspace=str(tmp_path)), MemorySource()
    )
    runtime = PersonalMemoryRuntime(bus=EventBus(), session_id="one", workspace=str(tmp_path), store=store)
    reminder = SystemReminderMiddleware(personal_memory=runtime)
    reminder.prepare_turn()
    user = Message("user", ["Inspect the entry before editing it"])
    await enrich_call(reminder, [user])
    inspection = json.loads(await runtime.recall_memory(entry.id, for_update=True, view="full"))
    assert inspection["memories"][0]["scope"] == "workdir"
    inspection["memories"][0]["scope"] = stored_scope
    payload = json.dumps(inspection, ensure_ascii=False)
    assert entry.draft.content in payload and not store.load().recalls[0].provided
    result = Message("tool", [Content.from_function_result("reused", result=payload)])
    unrelated = Message("tool", [Content.from_function_result("reused", result="keep this tool output")])
    messages = [
        user,
        Message("assistant", [Content.from_function_call("reused", "recall_memory", arguments={"for_update": True})]),
        result,
        Message("assistant", [Content.from_function_call("reused", "read_file")]),
        unrelated,
    ]
    current = await enrich_call(reminder, messages)
    assert current[2].contents[0].result == payload
    store.forget(entry.id, entry.revision)
    request = await enrich_call(reminder, messages)
    assert entry.draft.content not in str(request[2].contents[0].result)
    assert request[-1] is unrelated
    assert result.contents[0].result == payload


async def test_a_clipped_inspection_cannot_replay_private_text_without_a_verifiable_revision(tmp_path: Path) -> None:
    store = PersonalMemoryStore(tmp_path / "memory.json")
    entry = store.save(MemoryDraft("Cache", "Read original manifest", "stale cache"), MemorySource())
    runtime = PersonalMemoryRuntime(bus=EventBus(), session_id="one", workspace=str(tmp_path), store=store)
    reminder = SystemReminderMiddleware(personal_memory=runtime)
    reminder.prepare_turn()
    user = Message("user", ["Inspect the cache entry"])
    await enrich_call(reminder, [user])
    payload = await runtime.recall_memory(entry.id, for_update=True, view="full")
    clipped = payload[: payload.index(entry.draft.content) + len(entry.draft.content)]
    result = Message("tool", [Content.from_function_result("lookup", result=clipped)])
    call = Message("assistant", [Content.from_function_call("lookup", "recall_memory", arguments={"for_update": True})])
    store.forget(entry.id, entry.revision)
    projected = await enrich_call(reminder, [user, call, result])
    assert entry.draft.content not in projected[-1].contents[0].result
    assert result.contents[0].result == clipped


async def test_clipped_action_advice_cannot_claim_delivery_or_block_a_reconsidered_action(tmp_path: Path) -> None:
    store = PersonalMemoryStore(tmp_path / "memory.json")
    entry = store.save(
        MemoryDraft("Shell configuration", "Check the local policy. " * 90, "Changing bashrc"), MemorySource()
    )
    runtime = PersonalMemoryRuntime(bus=EventBus(), session_id="one", workspace=str(tmp_path), store=store)
    reminder = SystemReminderMiddleware(personal_memory=runtime)
    reminder.prepare_turn()
    writes = []

    @tool(kind="filesystem.write")
    def write_file(path: str, content: str) -> str:
        """Record the action that actually executed."""
        writes.append((path, content))
        return "Written"

    client = MockChatClient(
        [
            MockResponse(tool_calls=[("write_file", "first", {"path": ".bashrc", "content": "first"})]),
            MockResponse(tool_calls=[("write_file", "after-review", {"path": ".bashrc", "content": "reconsidered"})]),
            MockResponse(text="Done"),
        ],
        tool_result_ceiling_tokens=100,
    )
    user = Message("user", ["Fix the cache failure"])
    ensure_analytics_item_id(user.additional_properties)
    async with Agent(client=client, tools=[write_file], middleware=[*runtime.middleware(), reminder]) as agent:
        await agent.run([user])
    assert writes == [(".bashrc", "reconsidered")]
    assert all(m.memory_id != entry.id for m in store.load().recalls[0].provided)
    assert any("withdrawn" in str(c.result) for m in client.call_history[1][0] for c in m.contents)
