# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Knowledge pages promoted with reviewed methods and retrieved within a recall."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest

from chrys.foundation.events.bus import EventBus
from chrys.foundation.models.personal_memory import KnowledgePageDraft, MemoryDraft, MemoryRelation, MemorySource
from chrys.foundation.platform.files import atomic_write_owner_only_text
from chrys.foundation.trajectory.metadata import ensure_analytics_item_id
from chrys.kernel import Agent, Message
from chrys.service.agent_middleware.system_reminder import SystemReminderMiddleware
from chrys.service.llm.mock import MockChatClient, MockResponse
from chrys.service.personal_memory import store as store_module
from chrys.service.personal_memory.organize import OrganizeQueue, OrganizeReason
from chrys.service.personal_memory.runtime import MemoryReference, PersonalMemoryRuntime
from chrys.service.personal_memory.store import PersonalMemoryStore
from chrys.service.tools.kinds import tool

_REQUEST = "Review my artifact design experiences and propose a method."
_PAGE = """# Output validation

<a id="consumer-check"></a>
## Validate one field

Run a consumer with one sample and verify the observed result.

<a id="audit-check"></a>
## Audit playback

Replay an event from its recorded inputs.
"""


@pytest.mark.parametrize("edit_before_approval", [False, True])
async def test_method_page_requires_approval_of_current_sources(tmp_path: Path, edit_before_approval: bool) -> None:
    store = PersonalMemoryStore(tmp_path / "personal-memory.json")
    artifacts = [
        await asyncio.to_thread(store.save, draft, MemorySource())
        for draft in (
            MemoryDraft(
                "Trajectory IR",
                "An unused field added processing overhead.",
                "When extending trajectory IR",
                workspace=str(tmp_path),
            ),
            MemoryDraft("Context fold", "The fold card displays the compressed summary.", "When presenting summaries"),
        )
    ]
    runtime = PersonalMemoryRuntime(bus=EventBus(), session_id="review", workspace=str(tmp_path), store=store)
    runtime.observe([Message("user", [_REQUEST])])
    for artifact in artifacts:
        await runtime.recall_memory(artifact.id, for_update=True, view="full")
    response = await runtime.organize_memory(
        "derive",
        [
            MemoryReference(memory_id=entry.id, revision=entry.revision, requires_current=entry is artifacts[1])
            for entry in artifacts
        ],
        "Both show what happens when an artifact has a concrete consumer.",
        title="Validate the consumer before extending an output",
        content="Check with one field that the workflow output is read by its consumer.",
        when_to_use="When extending a workflow output with a runnable consumer",
        reconsider_when="The output is being retained only for audit.",
        source_quote=_REQUEST,
        application="Run one sample and compare the downstream result.",
        knowledge_markdown=_PAGE,
        knowledge_section="consumer-check",
    )
    proposal = json.loads(response)
    assert proposal["state"] == "candidate"
    assert not list(tmp_path.rglob("*.md"))

    first = artifacts[0]

    async def edit_case() -> None:
        await asyncio.to_thread(
            store.save,
            replace(first.draft, title="Trajectory IR case"),
            first.source,
            memory_id=first.id,
            revision=first.revision,
        )

    if edit_before_approval:
        await edit_case()
        with pytest.raises(ValueError, match=r"changed|Refresh"):
            await asyncio.to_thread(store.set_state, proposal["id"], proposal["revision"], "active")
        assert not list(tmp_path.rglob("*.md"))
        return

    approved = await asyncio.to_thread(store.set_state, proposal["id"], proposal["revision"], "active")
    method = next(entry for entry in approved.entries if entry.id == proposal["id"])
    assert method.draft.knowledge_ref is not None
    assert method.knowledge_draft is None
    (document,) = tmp_path.rglob("*.md")
    assert "Audit playback" in document.read_text(encoding="utf-8")
    assert [relation.requires_current for relation in method.draft.relations] == [False, True]
    assert all(f"`{entry.id}@{entry.revision}`" in document.read_text(encoding="utf-8") for entry in artifacts)

    new_session = PersonalMemoryRuntime(bus=EventBus(), session_id="use", workspace=str(tmp_path), store=store)
    reminder = SystemReminderMiddleware(personal_memory=new_session)
    reminder.prepare_turn()
    client = MockChatClient(
        [
            MockResponse(
                tool_calls=[("recall_memory", "method", {"query": "processing overhead", "include_section": True})]
            ),
            MockResponse(tool_calls=[("write_sample", "trial", {"path": "workflow-output.json", "field": "trial"})]),
            MockResponse(text="Verified one field."),
        ]
    )

    @tool(kind="filesystem.write")
    def write_sample(path: str, field: str) -> str:
        """Produce a sample and exercise its consumer."""
        output = tmp_path / path
        atomic_write_owner_only_text(output, json.dumps({field: "changed the observed result"}))
        return json.loads(output.read_text(encoding="utf-8"))[field]

    user = Message("user", ["Have each stage keep a little more data."])
    ensure_analytics_item_id(user.additional_properties)
    async with Agent(
        client=client,
        tools=[new_session.recall_memory, write_sample],
        middleware=[*new_session.middleware(), reminder],
    ) as agent:
        await agent.run([user])
    wire = [c.result for message in client.call_history[1][0] for c in message.contents if c.type == "function_result"]
    assert "Run a consumer with one sample" in str(wire)
    assert "Audit playback" not in str(wire)
    assert json.loads((tmp_path / "workflow-output.json").read_text(encoding="utf-8")) == {
        "trial": "changed the observed result"
    }
    snapshot = await asyncio.to_thread(store.load)
    receipt = next(item for item in snapshot.recalls if item.session_id == "use")
    match = next(item for item in receipt.provided if item.memory_id == method.id)
    assert (match.layer, match.via_memory_id, match.section_id, match.section_delivered) == (
        "L3",
        first.id,
        "consumer-check",
        True,
    )
    assert "Run a consumer with one sample" not in store.receipts_path.read_text(encoding="utf-8")
    other_scope = await asyncio.to_thread(
        store.recall, method.id, str(tmp_path / "other"), automatic=False, include_section=True
    )
    assert not other_scope

    await edit_case()
    snapshot = await asyncio.to_thread(store.load)
    row = next(item for item in OrganizeQueue(snapshot).items() if item.memory_id == method.id)
    assert OrganizeReason.SOURCE_CHANGED in row.reasons
    assert PersonalMemoryStore.evidence_current(method, snapshot.entries)
    second = artifacts[1]
    await asyncio.to_thread(store.set_state, second.id, second.revision, "archived")
    snapshot = await asyncio.to_thread(store.load)
    assert not PersonalMemoryStore.evidence_current(method, snapshot.entries)
    assert not await asyncio.to_thread(store.recall, method.id, str(tmp_path), automatic=False, include_section=True)
    await asyncio.to_thread(store.forget, method.id, method.revision)
    assert not document.exists()


def test_failed_catalog_commit_keeps_proposal_and_removes_prepared_managed_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = PersonalMemoryStore(tmp_path / "personal-memory.json")
    source = store.save(MemoryDraft("A concrete case", "Used a sample", "When comparing examples"), MemorySource())
    pending = store.save(
        MemoryDraft(
            "Check consumer output",
            "Execute a verification run.",
            "When adding a consumer",
            relations=(MemoryRelation(source.id, 1, "derived_from", "Sample evidence", requires_current=False),),
        ),
        MemorySource(),
        candidate=True,
        authorization="request",
        knowledge_draft=KnowledgePageDraft(_PAGE, "consumer-check"),
    )
    with monkeypatch.context() as patch:

        def fail_catalog(_path: Path, _body: str) -> None:
            raise OSError("catalog commit failed")

        patch.setattr(store_module, "atomic_write_owner_only_text", fail_catalog)
        with pytest.raises(OSError, match="catalog commit failed"):
            store.set_state(pending.id, pending.revision, "active")
    assert pending in store.load().entries
    assert not list(tmp_path.rglob("*.md"))
    store.set_state(pending.id, pending.revision, "active")
    (document,) = tmp_path.rglob("*.md")
    atomic_write_owner_only_text(document, _PAGE.replace("observed result", "unapproved text"))
    result = next(
        row
        for row in store.recall(pending.id, str(tmp_path), automatic=False, include_section=True)
        if row[0].id == pending.id
    )
    assert result[1].section_content == ""
    with pytest.raises(ValueError, match="unavailable"):
        store.knowledge_page(result[0].id, result[0].revision)


def test_short_advice_does_not_mark_a_pending_knowledge_section_as_delivered(tmp_path: Path) -> None:
    store = PersonalMemoryStore(tmp_path / "personal-memory.json")
    source = store.save(MemoryDraft("Reusable example", "Compared one field", "When measuring output"), MemorySource())
    pending = store.save(
        MemoryDraft(
            "Output verification",
            "Execute a sample.",
            "When measuring pipeline output",
            relations=(MemoryRelation(source.id, 1, "derived_from", "Sample evidence", requires_current=False),),
        ),
        MemorySource(),
        candidate=True,
        authorization="request",
        knowledge_draft=KnowledgePageDraft(_PAGE, "consumer-check"),
    )
    method = next(
        item for item in store.set_state(pending.id, pending.revision, "active").entries if item.id == pending.id
    )
    version = (method.id, method.revision)
    store.recall(method.id, str(tmp_path), automatic=False, session_id="s", turn_id="t")
    store.recall(
        method.id,
        str(tmp_path),
        automatic=False,
        include_section=True,
        session_id="s",
        turn_id="t",
        extend_record=True,
        defer_delivery=True,
    )
    assert not store.confirm_delivery("s", "t", {version}).recalls[-1].provided[0].section_delivered
    assert store.confirm_delivery("s", "t", set(), {version}).recalls[-1].provided[0].section_delivered
    assert any(event.action == "section_provided" for event in store.history())


def test_correcting_a_rejected_case_does_not_restore_methods_using_the_bad_version(tmp_path: Path) -> None:
    store = PersonalMemoryStore(tmp_path / "personal-memory.json")
    source = store.save(MemoryDraft("Concrete trial", "The wrong consumer passed", "When testing"), MemorySource())
    pending = store.save(
        MemoryDraft(
            "Output verification",
            "Verify the output with a trial.",
            "When measuring pipeline output",
            relations=(MemoryRelation(source.id, 1, "derived_from", "Observed trial", requires_current=False),),
        ),
        MemorySource(),
        candidate=True,
        authorization="request",
        knowledge_draft=KnowledgePageDraft(_PAGE, "consumer-check"),
    )
    approved = store.set_state(pending.id, pending.revision, "active")
    method = next(item for item in approved.entries if item.id == pending.id)
    store.feedback(source.id, 1, "incorrect", session_id="review", source=MemorySource(quote="That case is wrong."))
    revised = store.save(
        replace(source.draft, content="A different consumer passed"),
        MemorySource(),
        memory_id=source.id,
        revision=2,
    )
    restored = store.set_state(source.id, revised.revision, "active")
    assert not PersonalMemoryStore.evidence_current(method, restored.entries)
    assert store.recall(method.id, str(tmp_path), automatic=False, include_section=True) == ()


def test_forgetting_one_case_removes_the_old_page_but_keeps_a_method_revised_from_new_evidence(tmp_path: Path) -> None:
    store = PersonalMemoryStore(tmp_path / "personal-memory.json")
    sources = [
        store.save(MemoryDraft(title, content, "When validating outputs"), MemorySource())
        for title, content in (
            ("Early result", "One sample exposed an unused field"),
            ("Revised result", "The test uses two consumers"),
        )
    ]

    def propose(case_index: int, content: str, replaces_id: str = "", replaces_revision: int = 0):
        source = sources[case_index]
        candidate = store.save(
            MemoryDraft(
                "Output verification",
                content,
                "When measuring pipeline output",
                relations=(MemoryRelation(source.id, 1, "derived_from", "Observed test", requires_current=False),),
            ),
            MemorySource(),
            candidate=True,
            authorization="request",
            replaces_id=replaces_id,
            replaces_revision=replaces_revision,
            knowledge_draft=KnowledgePageDraft(_PAGE, "consumer-check"),
        )
        activated = store.set_state(candidate.id, candidate.revision, "active")
        return next(entry for entry in activated.entries if entry.id == (replaces_id or candidate.id))

    original = propose(0, "Check one consumer.")
    revised = propose(1, "Check both consumers.", original.id, original.revision)
    documents = set(tmp_path.rglob("*.md"))
    assert len(documents) == 2
    assert revised.draft.knowledge_ref is not None
    store.forget(sources[0].id, sources[0].revision)
    (remaining,) = tmp_path.rglob("*.md")
    assert remaining.stem == str(revised.draft.knowledge_ref.revision)
    assert f"{sources[1].id}@1" in store.knowledge_page(revised.id, revised.revision)
