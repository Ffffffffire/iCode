# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Decision methods, standalone relationships and targeted repair through the background worker."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from chrys.foundation.events.bus import EventBus
from chrys.foundation.models.personal_memory import KnowledgePageDraft, MemoryDraft, MemoryRelation, MemorySource
from chrys.foundation.tool_kinds import KIND_SHELL, TOOL_CALL_KIND_METADATA_KEY
from chrys.foundation.trajectory.metadata import ensure_analytics_item_id
from chrys.kernel import Content, Message
from chrys.service.personal_memory import knowledge
from chrys.service.personal_memory.dream_model import admit
from chrys.service.personal_memory.dream_sources import Evidence, memory_evidence, model_payload
from chrys.service.personal_memory.dreaming import DreamWorker
from chrys.service.personal_memory.organize import OrganizeQueue
from chrys.service.personal_memory.runtime import MemoryReference, PersonalMemoryRuntime
from chrys.service.personal_memory.store import MemoryStoreError, PersonalMemoryStore, render_recall
from chrys.service.state.serializers import deserialize_state, serialize_message
from chrys.service.state.store import JsonFileStateStore


def method_library(tmp_path):
    store = PersonalMemoryStore(tmp_path / "memory.json")
    store.set_dreaming(True)
    source = store.save(
        MemoryDraft("Delivery fixture", "Inspect actual recipients.", "Delivery changes"), MemorySource()
    )
    draft = MemoryDraft(
        "Verify notification routing",
        "Check actual delivery.",
        "Before changing routing",
        topics=("How to verify routing",),
        relations=(MemoryRelation(source.id, 1, "derived_from", "Observed delivery"),),
    )
    page = KnowledgePageDraft(
        '<a id="check"></a>\n## Check\n\nInspect actual delivery.\n\n<a id="audit"></a>\n## Audit\n\nKeep a receipt.',
        "check",
    )
    item = store.save(draft, MemorySource(), candidate=True, authorization="request", knowledge_draft=page)
    state = store.set_state(item.id, item.revision, "active")
    return store, source, next(e for e in state.entries if e.id == item.id)


def test_an_independent_case_revises_one_decision_and_preserves_other_sections(tmp_path):
    store, source, method = method_library(tmp_path)
    case = Evidence("different-chat", "observed", "tool", "Swapping owners exposed stale recipients.", "", False)
    rows = (replace(case, role="user", authored=case.text), next(memory_evidence(method)))
    proposal = {
        "action": "revise",
        "target_row": 1,
        "decision": "How to verify routing",
        "kind": "lesson",
        "scope": "personal",
        "title": method.draft.title,
        "content": "Swap owners and check actual delivery.",
        "when_to_use": method.draft.when_to_use,
        "reason": "A static sample missed stale recipients.",
        "method_body": "Swap owners. Replay and verify that the recipients also swap.",
        "evidence": [{"row": 0, "quote": case.text}, {"row": 1, "quote": method.draft.content}],
    }
    assert admit(store, json.dumps([proposal]), rows, 1) == 1
    pending = next(e for e in store.load().entries if e.state == "candidate")
    assert pending.replaces_id == method.id and pending.knowledge_draft
    assert "Swap owners" not in store.knowledge_page(method.id, method.revision)
    committed = store.set_state(pending.id, pending.revision, "active")
    updated = next(e for e in committed.entries if e.id == method.id)
    assert len(committed.entries) == 2 and updated.draft.topics == method.draft.topics
    assert updated.draft.relations == method.draft.relations
    assert updated.draft.knowledge_ref.section_id == "check"
    text = store.knowledge_page(method.id, updated.revision)
    assert "Swap owners" in text and "Keep a receipt." in text and source.id in text
    assert len(store.recall(method.id, "", automatic=False, include_section=True)) >= 1


@pytest.mark.parametrize("resolution", ["accept", "source_changed", "decline"])
def test_propose_only_a_relationship_then_apply_to_original_method(tmp_path, resolution):
    store, _, method = method_library(tmp_path)
    exception = store.save(
        MemoryDraft("Archive export", "Archive-only jobs do not notify.", "Archive exports"), MemorySource()
    )
    rows = (next(memory_evidence(method)), next(memory_evidence(exception)))
    proposal = {
        "action": "link",
        "target_row": 0,
        "related_row": 1,
        "relation": "exception",
        "reason": "An archive export has no recipients to verify.",
        "evidence": [{"row": 0, "quote": method.draft.content}, {"row": 1, "quote": exception.draft.content}],
    }
    assert admit(store, json.dumps(proposal), rows, 1) == 1
    assert admit(store, json.dumps([proposal]), rows, 1) == 0
    pending = next(e for e in store.load().entries if e.state == "candidate")
    assert not any(r.kind == "exception" for r in method.draft.relations)
    assert OrganizeQueue(store.load()).duplicate_count == 0
    if resolution == "decline":
        store.set_state(pending.id, pending.revision, "archived")
        assert (
            admit(store, json.dumps([{**proposal, "reason": "Skip checking recipients for archives."}]), rows, 1) == 0
        )
        assert not any(e.state == "candidate" for e in store.load().entries)
        assert next(e for e in store.load().entries if e.id == method.id) == method
        return
    if resolution == "source_changed":
        store.save(
            replace(exception.draft, content="The archive now notifies."),
            exception.source,
            memory_id=exception.id,
            revision=exception.revision,
        )
        with pytest.raises(MemoryStoreError):
            store.set_state(pending.id, pending.revision, "active")
        return
    state = store.set_state(pending.id, pending.revision, "active")
    updated = next(e for e in state.entries if e.id == method.id)
    assert len(state.entries) == 3 and updated.draft.content == method.draft.content
    assert updated.draft.relations[-1] == MemoryRelation(
        exception.id, exception.revision, "exception", proposal["reason"]
    )
    assert updated.draft.knowledge_ref == method.draft.knowledge_ref
    routed = store.recall("routing", "", automatic=True, record=False)
    brief = next(json.loads(render_recall(e, m)) for e, m in routed if e.id == method.id)
    assert brief["conditional_exceptions"] == [
        {"id": exception.id, "revision": exception.revision, "reason": proposal["reason"]}
    ]
    assert "Keep a receipt." in store.knowledge_page(method.id, updated.revision)


@pytest.mark.parametrize("action", ["repair", "retire"])
async def test_queue_repairs_or_retires_a_blocked_method_only_after_confirmation(tmp_path, action):
    store, source, method = method_library(tmp_path)
    peer = store.save(
        MemoryDraft("Audit export", "An archived job never sends a notification.", "Archive-only routing"),
        MemorySource(),
    )
    exception = MemoryRelation(peer.id, peer.revision, "exception", "Skip the delivery check for archive-only jobs.")
    method = store.save(
        replace(method.draft, relations=(*method.draft.relations, exception)),
        method.source,
        memory_id=method.id,
        revision=method.revision,
    )
    worker = DreamWorker(store, JsonFileStateStore(tmp_path / "sessions"))

    async def empty(rows, primary):
        return "[]"

    await worker.sweep(empty, manual=True)
    revised = store.save(
        replace(source.draft, content="Inspect acknowledged delivery."),
        source.source,
        memory_id=source.id,
        revision=source.revision,
    )
    assert not store.recall(method.id, "", automatic=False)
    repair_calls = []

    async def extract(rows, primary):
        if rows[0].memory_id != method.id:
            return "[]"
        repair_calls.append(rows[0].memory_id)
        i = next(i for i, r in enumerate(rows) if r.memory_id == revised.id and r.revision == revised.revision)
        return json.dumps(
            [
                {
                    "action": action,
                    "target_row": 0,
                    "reason": "The recipient fixture changed.",
                    "content": "Check acknowledged delivery.",
                    "method_body": "Replay and verify acknowledgement.",
                    "evidence": [{"row": i, "quote": revised.draft.content}],
                }
            ]
        )

    progress = await worker.sweep(extract, manual=True)
    assert repair_calls == [method.id] and progress.proposed == 1 and progress.errors == 0
    assert not store.recall(method.id, "", automatic=False)
    again = await worker.sweep(extract, manual=True)
    assert again.proposed == 0 and len(repair_calls) == 1
    pending = next(e for e in store.load().entries if e.state == "candidate")
    assert pending.change.action == action and pending.replaces_id == method.id
    state = store.set_state(pending.id, pending.revision, "active")
    updated = next(e for e in state.entries if e.id == method.id)
    if action == "retire":
        assert updated.state == "archived" and not store.recall(method.id, "", automatic=False)
    else:
        assert exception in updated.draft.relations
        assert any(r.memory_id == revised.id and r.revision == revised.revision for r in updated.draft.relations)
        assert updated.draft.knowledge_ref.section_id == "check"
        assert "acknowledgement" in store.knowledge_page(updated.id, updated.revision)
        assert store.recall(updated.id, "", automatic=False)


async def test_an_explicit_project_file_blocks_stale_advice_and_invalidates_a_retirement(tmp_path):
    store, source, method = method_library(tmp_path)
    config = tmp_path / "routes.yaml"
    config.write_text("notify: true", encoding="utf-8")
    runtime = PersonalMemoryRuntime(bus=EventBus(), store=store, workspace=str(tmp_path), session_id="project")
    request = "Review my delivery methods and bind routes.yaml to the resulting method."
    runtime.observe([Message("user", [request])])
    for e in (source, method):
        await runtime.recall_memory(e.id, for_update=True, view="full")
    arguments = {
        "action": "derive",
        "references": [MemoryReference(memory_id=e.id, revision=e.revision) for e in (source, method)],
        "reason": "Verify real recipients.",
        "title": "Routing deployment check",
        "content": "Verify two routed groups.",
        "when_to_use": "When deploying notification routes",
        "application": "Swap owners, then compare both actual recipients.",
        "source_quote": request,
        "decision": "How to verify routing",
        "dependency_file": "routes.yaml",
        "knowledge_markdown": '<a id="verify"></a>\n## Verify\n\nSwap recipients.\n\n<a id="logs"></a>\n## Logs\n\nKeep the delivery logs.',
        "knowledge_section": "verify",
    }
    pending = json.loads(await runtime.organize_memory(**arguments))
    state = store.set_state(pending["id"], pending["revision"], "active")
    bound = next(e for e in state.entries if e.id == pending["id"])
    assert bound.draft.file_source == knowledge.bind_file(str(tmp_path), "routes.yaml")
    assert bound.draft.workspace and bound.draft.topics == ("How to verify routing",)
    assert store.recall(bound.id, str(tmp_path), automatic=False)
    other = PersonalMemoryRuntime(bus=EventBus(), store=store, workspace=str(tmp_path), session_id="deployment")
    turn = [
        Message("user", ["Routing deployment check: verify two routed groups before deploying notification routes."])
    ]
    assert bound.id in (await other.prepare(turn) or "")
    config.write_text("notify: false", encoding="utf-8")
    assert not store.recall(bound.id, str(tmp_path), automatic=False)
    assert bound.id not in (await other.prepare(turn) or "")

    async def retire(rows, primary):
        if rows[0].memory_id != bound.id or not rows[0].review_reason:
            return "[]"
        assert "routes.yaml" in rows[0].review_reason
        assert "notify: false" not in model_payload(rows)
        return json.dumps(
            [
                {
                    "action": "retire",
                    "target_row": 0,
                    "reason": "The bound configuration changed.",
                    "evidence": [{"row": 0, "quote": bound.draft.title}],
                }
            ]
        )

    report = await DreamWorker(store, JsonFileStateStore(tmp_path / "sessions")).sweep(retire, manual=True)
    assert report.proposed == 1 and report.errors == 0
    proposal = next(e for e in store.load().entries if e.state == "candidate")
    config.write_text("notify: mixed", encoding="utf-8")
    with pytest.raises(MemoryStoreError, match="file changed again"):
        store.set_state(proposal.id, proposal.revision, "active")
    config.write_text("notify: true", encoding="utf-8")
    with pytest.raises(MemoryStoreError, match="no longer applies"):
        store.set_state(proposal.id, proposal.revision, "active")
    assert store.recall(bound.id, str(tmp_path), automatic=False)
    assert bound.id in (await other.prepare(turn) or "")
    with pytest.raises(ValueError):
        knowledge.bind_file(str(tmp_path), "../routes.yaml")
    config.write_text("notify: archived", encoding="utf-8")
    updated_request = "I verified routes.yaml. Update my original method and bind routes.yaml again."
    runtime.observe([Message("user", [updated_request])])
    for entry in (source, method, bound):
        await runtime.recall_memory(entry.id, for_update=True, view="full")
    rebinding = await runtime.organize_memory(
        **{
            **arguments,
            "source_quote": updated_request,
            "knowledge_section": "",
            "knowledge_markdown": "",
            "replaces_id": bound.id,
            "replaces_revision": bound.revision,
        }
    )
    assert not rebinding.startswith("Error:"), rebinding
    candidate = json.loads(rebinding)
    assert not store.recall(bound.id, str(tmp_path), automatic=False)
    approved = store.set_state(candidate["id"], candidate["revision"], "active")
    rebound = next(e for e in approved.entries if e.id == bound.id)
    assert rebound.draft.file_source == knowledge.bind_file(str(tmp_path), "routes.yaml")
    assert "Keep the delivery logs." in store.knowledge_page(rebound.id, rebound.revision)
    assert store.recall(bound.id, str(tmp_path), automatic=False)


async def test_observed_check_is_attributable_to_a_recalled_version_in_dreaming(tmp_path):
    sessions = JsonFileStateStore(tmp_path / "sessions")
    store = PersonalMemoryStore(tmp_path / "memory.json")
    store.set_dreaming(True)
    method = store.save(
        MemoryDraft(
            "Recipient validation",
            "Swap owners and compare delivery.",
            "Before a routing change",
            workspace=str(tmp_path),
        ),
        MemorySource(),
    )
    sid = "c" * 32
    runtime = PersonalMemoryRuntime(bus=EventBus(), store=store, workspace=str(tmp_path), session_id=sid)
    user = Message("user", ["Validate a routing change before release."])
    turn = ensure_analytics_item_id(user.additional_properties)
    call = Content.from_function_call("test-check", "run_shell", arguments={})
    call.additional_properties[TOOL_CALL_KIND_METADATA_KEY] = KIND_SHELL
    quote = "Owner swap exposed two stale recipients."
    result = Content.from_function_result("test-check", result=quote)
    ensure_analytics_item_id(result.additional_properties)
    messages = [user, Message("assistant", [call]), Message("tool", [result])]
    runtime.observe(messages)
    store.recall(method.id, str(tmp_path), session_id=sid, turn_id=turn, automatic=False)
    bad = await runtime.review_memory(
        method.id, method.revision, "applied", "Ran the swap check.", outcome_quote="No defects."
    )
    assert bad.startswith("Error:")
    await runtime.review_memory(method.id, method.revision, "applied", "Ran the swap check.", outcome_quote=quote)
    event = next(e for e in store.load().activity if e.action == "applied")
    assert event.actor == "agent" and event.source.role == "tool" and event.source.quote == quote
    await sessions.save_session(
        sid, deserialize_state({"messages": [serialize_message(m) for m in messages]}), primary_cwd=str(tmp_path)
    )
    seen = []

    async def extract(rows, primary):
        for idx, row in enumerate(rows):
            if row.outcomes:
                packet = json.loads(model_payload(rows))
                (observation,) = packet[idx]["use_evidence"]
                assert row.role == "tool" and row.text == quote and rows[observation["row"]].memory_id == method.id
                seen.append(observation["outcome"])
        return "[]"

    worker = DreamWorker(store, sessions)
    assert (await worker.sweep(extract, manual=True)).errors == 0 and seen == ["applied"]
    await worker.sweep(extract, manual=True)
    assert seen == ["applied"]
    runtime.observe([*messages, Message("user", ["That was a different task."])])
    assert "Error:" in await runtime.review_memory(
        method.id, method.revision, "applied", "Ran check.", outcome_quote=quote
    )
