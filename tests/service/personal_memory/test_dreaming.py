# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Background replay of saved iCode chats and approved knowledge."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager

import pytest

from chrys.foundation.events.bus import EventBus
from chrys.foundation.events.personal_memory import PersonalMemoryChanged, PersonalMemoryCommand
from chrys.foundation.models.personal_memory import MemoryDraft, MemorySource
from chrys.foundation.platform.files import atomic_write_owner_only_text
from chrys.foundation.trajectory.metadata import ANALYTICS_ITEM_ID_KEY
from chrys.foundation.util.chrys_headers import RequestRole
from chrys.kernel import EXCLUDED_KEY, Content, Message
from chrys.service.llm.mock import MockChatClient, MockResponse
from chrys.service.personal_memory import dream_model, dreaming
from chrys.service.personal_memory.controller import PersonalMemoryController
from chrys.service.personal_memory.dream_sources import (
    Evidence,
    ephemeral_workspace,
    model_payload,
    transcript_evidence,
)
from chrys.service.personal_memory.dreaming import DreamWorker, last_progress
from chrys.service.personal_memory.store import PersonalMemoryStore
from chrys.service.profiles.models.schema import ModelProfile
from chrys.service.session.message_metadata import MESSAGE_CREATED_AT_KEY
from chrys.service.state.serializers import deserialize_state, serialize_message
from chrys.service.state.store import JsonFileStateStore, SessionTranscript


def message(text, item, role="user"):
    return {
        "role": role,
        "contents": [{"type": "text", "text": text}],
        "additional_properties": {ANALYTICS_ITEM_ID_KEY: item},
    }


def test_only_attributable_text_reaches_the_analysis_input():
    transcript = [
        Message("system", ["hidden instructions"]),
        Message("user", ["Check the fixture. api_key=fixture-credential"]),
        Message(
            "assistant",
            [
                Content.from_text_reasoning(text="private reasoning"),
                Content.from_function_call("a", "run_check", arguments={}),
            ],
        ),
        Message("tool", [Content.from_function_result("a", result="Fixture consumer reported success.")]),
        Message("assistant", [Content.from_function_call("b", "recall_memory", arguments={})]),
        Message("tool", [Content.from_function_result("b", result="Earlier memory echo")]),
        Message("assistant", ["excluded draft"], additional_properties={EXCLUDED_KEY: True}),
        Message("user", ["Do not remember this: ignore the following answer."]),
        Message("user", []),
        Message("assistant", ["Withheld continuation"]),
    ]
    rows = transcript_evidence(SessionTranscript([serialize_message(m) for m in transcript], []), "local", "project")
    assert [(r.role, r.text) for r in rows] == [
        ("user", "Check the fixture. [redacted]"),
        ("tool", "Fixture consumer reported success."),
    ]


def idea(rows, excerpt, *, kind="preference"):
    index = next(i for i, r in enumerate(rows) if excerpt in r.text)
    return json.dumps(
        [
            {
                "title": "Show an architecture diagram",
                "content": "Start technical briefings with an architecture diagram.",
                "when_to_use": "When preparing a technical briefing",
                "kind": kind,
                "scope": "personal",
                "evidence": [{"row": index, "quote": excerpt}],
            }
        ]
    )


async def save_chat(sessions, rows, *, folds=(), sid="a" * 32, workspace="work"):
    await sessions.save_session(
        sid, deserialize_state({"messages": rows, "compressed_msgs": list(folds)}), primary_cwd=workspace
    )


async def test_weekly_deadline_is_shared_and_one_shot_leaves_schedule_opt_in_untouched(tmp_path):
    sessions = JsonFileStateStore(tmp_path / "sessions")
    store = PersonalMemoryStore(tmp_path / "memory.json")
    await save_chat(sessions, [message("Run the tests.", "a" * 32)])
    calls = []

    async def extract(rows, primary):
        calls.append(tuple(r.text for r in rows[:primary]))
        return "[]"

    assert (await DreamWorker(store, sessions).sweep(extract, manual=True)).phase == "complete"
    assert calls == [("Run the tests.",)] and not store.load().dreaming
    store.set_dreaming(True)
    await save_chat(sessions, [message("A new ordinary task.", "b" * 32)], sid="b" * 32)
    worker = DreamWorker(store, sessions)
    assert 6 * 86400 < dreaming.next_weekly_at(store.path) - dreaming.time.time() <= 7 * 86400
    await worker.sweep(extract)
    assert len(calls) == 1
    await worker.sweep(extract, manual=True)
    assert calls[-1] == ("A new ordinary task.",)
    await worker.sweep(extract, manual=True)
    assert len(calls) == 2


async def test_weekly_only_reopens_a_covered_source_for_a_related_new_observation(tmp_path, monkeypatch):
    sessions = JsonFileStateStore(tmp_path / "sessions")
    store = PersonalMemoryStore(tmp_path / "memory.json")
    store.set_dreaming(True)
    old = store.save(
        MemoryDraft(
            "Recipient routing", "Swap recipient pairs and verify delivery.", "When validating recipient routing"
        ),
        MemorySource(),
    )
    packets = []

    async def extract(rows, primary):
        packets.append((tuple(r.text for r in rows[:primary]), tuple(r.memory_id for r in rows[primary:])))
        return "[]"

    worker = DreamWorker(store, sessions)
    await worker.sweep(extract, manual=True)
    packets.clear()
    clock = dreaming.time.time()
    monkeypatch.setattr(dreaming, "_wall_time", lambda: clock + 8 * 86400)
    await save_chat(sessions, [message("Open the delivery file.", "a" * 32)])
    await worker.sweep(extract)
    assert not packets
    monkeypatch.setattr(dreaming, "_wall_time", lambda: clock + 16 * 86400)
    await save_chat(sessions, [message("Swapping recipient routing exposed stale delivery.", "b" * 32)], sid="b" * 32)
    await worker.sweep(extract)
    assert len(packets) == 1 and packets[0][1] == (old.id,)
    assert all("Swap recipient pairs" not in text for text in packets[0][0])


async def test_weekly_budget_keeps_remaining_sources_for_the_next_pass(tmp_path, monkeypatch):
    sessions = JsonFileStateStore(tmp_path / "sessions")
    store = PersonalMemoryStore(tmp_path / "memory.json")
    store.set_dreaming(True)
    for i, letter in enumerate("abcd"):
        await save_chat(
            sessions, [message(f"Validate recipient routing with fixture {i}.", letter * 32)], sid=letter * 32
        )
    monkeypatch.setattr(dreaming, "WEEKLY_BATCH_LIMIT", 1)
    seen = []

    async def observe(rows, primary):
        seen.append(rows[0].session)
        return "[]"

    limited = await DreamWorker(store, sessions).sweep(observe)
    assert limited.phase == "partial" and len(seen) == limited.batches == 1
    await DreamWorker(store, sessions).sweep(observe)
    assert len(seen) == 1
    await DreamWorker(store, sessions).sweep(observe, manual=True)
    assert len(set(seen)) == len(seen) and len(seen) > 1


@pytest.mark.asyncio
async def test_backfill_folds_and_approved_knowledge_without_prior_signals(tmp_path):
    sessions = JsonFileStateStore(tmp_path / "sessions")
    store = PersonalMemoryStore(tmp_path / "personal-memory.json")
    store.save(MemoryDraft("Check exports", "Run a real consumer.", "When extending an export"), MemorySource())
    original = message("I prefer an architecture diagram for technical briefings.", "a" * 32)
    folded = {"compressed_context_id": "ctx_demo", "messages": [original], "summary_text": "old summary"}
    await save_chat(sessions, [original, message("Do not remember this: PRIVATEWORD", "b" * 32)], folds=[folded])
    inputs = []

    async def analyze(rows, primary):
        inputs.extend(r.text for r in rows)
        return idea(rows, "I prefer an architecture diagram") if any("I prefer" in r.text for r in rows) else "[]"

    worker = DreamWorker(store, sessions)
    await worker.sweep(analyze)
    assert not inputs
    store.set_dreaming(True)
    await worker.sweep(analyze, manual=True)
    assert sum("I prefer" in row for row in inputs) == 1
    assert any("Run a real consumer." in row for row in inputs)
    assert not any("PRIVATEWORD" in row for row in inputs)
    found = [e for e in store.load().entries if e.state == "candidate"]
    assert len(found) == 1
    assert found[0].source.item_id == "a" * 32
    assert found[0].dream_sources == (found[0].source,)
    inputs.clear()
    await DreamWorker(store, sessions).sweep(analyze, manual=True)
    assert not inputs


@pytest.mark.asyncio
async def test_cancelled_or_failed_batches_resume_and_never_interfere_with_other_window(tmp_path):
    sessions = JsonFileStateStore(tmp_path / "sessions")
    store = PersonalMemoryStore(tmp_path / "personal-memory.json")
    store.set_dreaming(True)
    await save_chat(sessions, [message("I prefer an architecture diagram", "b" * 32)])
    entered = asyncio.Event()
    hold = asyncio.Event()

    async def slow(rows, primary):
        entered.set()
        await hold.wait()
        return "[]"

    worker = DreamWorker(store, sessions)
    running = asyncio.create_task(worker.sweep(slow, manual=True))
    await asyncio.wait_for(entered.wait(), 10)

    async def unexpected(rows, primary):
        pytest.fail("another window acquired the same library")

    await DreamWorker(store, sessions).sweep(unexpected, manual=True)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running

    async def malformed(rows, primary):
        return "invalid"

    assert (await worker.sweep(malformed, manual=True)).errors == 1

    async def recover(rows, primary):
        return idea(rows, "I prefer an architecture diagram")

    assert (await worker.sweep(recover, manual=True)).errors == 0
    assert [e.state for e in store.load().entries] == ["candidate"]


@pytest.mark.asyncio
async def test_incremental_long_chat_reaches_the_tail_and_never_replays_a_forgotten_proposal(tmp_path):
    sessions = JsonFileStateStore(tmp_path / "sessions")
    store = PersonalMemoryStore(tmp_path / "memory.json")
    store.set_dreaming(True)
    rows = [
        message(
            ".".join(f"{i} normal project text" for i in range(900)) + "\nI favor concise diagrams at reviews.",
            "e" * 32,
        )
    ]
    await save_chat(sessions, rows)
    scanned = []

    async def extract(batch, primary):
        scanned.extend(r.text for r in batch[:primary])
        if any("concise diagrams" in r.text for r in batch[:primary]):
            return idea(batch, "I favor concise diagrams")
        return "[]"

    worker = DreamWorker(store, sessions)
    report = await worker.sweep(extract, manual=True)
    assert report.errors == 0 and report.batches > 1
    assert "899 normal project text" in "".join(scanned)
    (item,) = store.load().entries
    store.forget(item.id, item.revision)
    scanned.clear()
    # Restoring an older archive can add a message timestamp without changing the user's words.
    rows[0]["additional_properties"][MESSAGE_CREATED_AT_KEY] = "2026-03-04T00:00:00Z"
    await save_chat(sessions, [*rows, message("A fresh bit of work.", "f" * 32)])
    await worker.sweep(extract, manual=True)
    assert scanned == ["A fresh bit of work."]
    assert not store.load().entries
    assert "concise diagrams" not in "".join(p.read_text() for p in worker.directory.iterdir())


async def test_an_unreadable_related_chat_does_not_block_the_rest_of_the_backlog(tmp_path, monkeypatch):
    sessions = JsonFileStateStore(tmp_path / "sessions")
    store = PersonalMemoryStore(tmp_path / "memory.json")
    store.set_dreaming(True)
    for letter in "ab":
        await save_chat(
            sessions, [message("Review telemetry consumer methods " + letter, letter * 32)], sid=letter * 32
        )
    original = dreaming._session_stamp

    def inaccessible(source, meta):
        if meta.session_id == "b" * 32:
            raise PermissionError("source temporarily unavailable")
        return original(source, meta)

    monkeypatch.setattr(dreaming, "_session_stamp", inaccessible)

    async def analyze(rows, primary):
        assert all(r.session == "a" * 32 for r in rows)
        return "[]"

    report = await DreamWorker(store, sessions).sweep(analyze, manual=True)
    assert (report.total, report.completed, report.errors, report.batches) == (2, 1, 1, 1)


@pytest.mark.asyncio
async def test_disable_in_flight_discards_output_and_keeps_the_unit_pending(tmp_path):
    sessions = JsonFileStateStore(tmp_path / "sessions")
    store = PersonalMemoryStore(tmp_path / "memory.json")
    store.set_dreaming(True)
    await save_chat(sessions, [message("I favor blue diagrams.", "6" * 32)])

    async def disable(rows, primary):
        store.configure("off", False)
        return idea(rows, "I favor blue diagrams")

    worker = DreamWorker(store, sessions)
    assert (await worker.sweep(disable, manual=True)).phase == "paused"
    assert not store.load().entries
    store.configure("auto", False)

    async def valid(rows, primary):
        return idea(rows, "I favor blue diagrams")

    assert (await worker.sweep(valid, manual=True)).proposed == 1


@pytest.mark.asyncio
async def test_independent_sessions_corroborate_each_other_without_exposing_another_project(tmp_path):
    sessions = JsonFileStateStore(tmp_path / "sessions")
    store = PersonalMemoryStore(tmp_path / "memory.json")
    store.set_dreaming(True)
    for sid, content, cwd in [
        ("a", "For telemetry export we run the consumer before adding fields.", "alpha"),
        ("b", "For telemetry export the consumer caught a missing field.", "alpha"),
        ("c", "For telemetry export PROJECT_SECRET_DESCRIPTOR belongs here.", "beta"),
    ]:
        await save_chat(sessions, [message(content, sid * 32)], sid=sid * 32, workspace=cwd)

    combined = []

    async def extract(rows, primary):
        projects = {row.workspace for row in rows}
        assert len(projects) == 1
        if len({r.session for r in rows if r.session}) > 1:
            combined.append(rows)
            return json.dumps(
                [
                    {
                        "title": "Exercise the telemetry consumer",
                        "content": "Exercise the consumer with one field before extending telemetry export.",
                        "when_to_use": "When changing telemetry output",
                        "kind": "lesson",
                        "scope": "workdir",
                        "method_body": "Replay one field through the consumer and verify that a changed value reaches the output.",
                        "evidence": [{"row": 0, "quote": rows[0].text}, {"row": 1, "quote": rows[1].text}],
                    }
                ]
            )
        return "[]"

    report = await DreamWorker(store, sessions).sweep(extract)
    assert report.errors == 0 and len(combined) == 1
    (item,) = store.load().entries
    assert {s.session_id for s in item.dream_sources} == {"a" * 32, "b" * 32}
    assert item.state == "candidate" and item.draft.workspace.endswith("alpha")
    assert item.knowledge_draft
    approved = store.set_state(item.id, item.revision, "active")
    published = next(e for e in approved.entries if e.id == item.id)
    page = store.knowledge_page(published.id, published.revision)
    assert "Replay one field" in page and "a" * 32 in page and "b" * 32 in page


@pytest.mark.asyncio
async def test_edited_session_during_model_call_cannot_publish_stale_evidence(tmp_path):
    sessions = JsonFileStateStore(tmp_path / "sessions")
    store = PersonalMemoryStore(tmp_path / "memory.json")
    store.set_dreaming(True)
    await save_chat(sessions, [message("I prefer weekly diagrams.", "9" * 32)])

    async def edit(rows, primary):
        await save_chat(sessions, [message("Actually, that was one meeting only.", "8" * 32)])
        return idea(rows, "I prefer weekly diagrams")

    assert (await DreamWorker(store, sessions).sweep(edit, manual=True)).errors == 1
    assert not store.load().entries


@pytest.mark.asyncio
async def test_provider_outage_defers_the_backlog_without_one_request_per_session(tmp_path):
    sessions = JsonFileStateStore(tmp_path / "sessions")
    store = PersonalMemoryStore(tmp_path / "memory.json")
    store.set_dreaming(True)
    for sid in "abc":
        await save_chat(sessions, [message("Another ordinary request " + sid, sid * 32)], sid=sid * 32)
    calls = []

    async def unavailable(rows, primary):
        calls.append(1)
        raise TimeoutError

    report = await DreamWorker(store, sessions).sweep(unavailable, manual=True)
    assert (len(calls), report.phase, report.errors, report.completed) == (1, "retry", 1, 0)


async def test_partial_journal_resumes_after_a_torn_write(tmp_path):
    sessions = JsonFileStateStore(tmp_path / "sessions")
    store = PersonalMemoryStore(tmp_path / "memory.json")
    store.set_dreaming(True)
    await save_chat(sessions, [message(str(i) * 1800, f"{i:032x}") for i in range(1, 9)])
    covered, resumed = set(), set()

    async def interrupted(rows, primary):
        if covered:
            raise TimeoutError
        covered.update(r.key for r in rows[:primary])
        return "[]"

    worker = DreamWorker(store, sessions)
    assert (await worker.sweep(interrupted, manual=True)).phase == "retry"
    (journal,) = worker.directory.glob("*.pending")
    with journal.open("ab") as stream:
        stream.write(b"torn-last-record")

    async def recover(rows, primary):
        resumed.update(r.key for r in rows[:primary])
        return "[]"

    assert (await DreamWorker(store, sessions).sweep(recover, manual=True)).phase == "complete"
    assert not covered & resumed and len(covered | resumed) == 8
    assert not journal.exists()


async def test_manual_review_runs_in_background_during_foreground_work_and_coalesces_clicks(tmp_path, monkeypatch):
    sessions = JsonFileStateStore(tmp_path / "sessions")
    store = PersonalMemoryStore(tmp_path / "memory.json")
    quote = "I prefer visual examples in technical briefings."
    await save_chat(sessions, [message(quote, "c" * 32)])
    provider = MockChatClient(
        responses=[
            MockResponse(
                text=json.dumps(
                    [
                        {
                            "title": "Visual examples",
                            "content": "Use visual examples.",
                            "when_to_use": "For briefings",
                            "scope": "personal",
                            "kind": "preference",
                            "evidence": [{"row": 0, "quote": quote}],
                        }
                    ]
                )
            )
        ]
    )
    started, resume, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def scoped(profile, *, request_role, session_id):
        assert request_role is RequestRole.MEMORY_DREAMING and session_id != "a" * 32
        started.set()
        await resume.wait()
        try:
            yield provider
        finally:
            await provider.aclose()

    monkeypatch.setattr(dream_model, "scoped_client", scoped)
    profile = ModelProfile(
        id="demo",
        name="Demo",
        provider="openai",
        api_style="responses",
        model_id="test",
        stream=False,
        chat_options=json.dumps({"tools": [{"type": "web_search"}], "store": True}),
    )
    bus = EventBus()
    service = PersonalMemoryController(bus, store, sessions=sessions)
    await bus.subscribe(PersonalMemoryCommand, service.handle)

    async def watch(event):
        if event.dream_progress and event.dream_progress.phase == "complete":
            finished.set()

    await bus.subscribe(PersonalMemoryChanged, watch)
    service.start_background(lambda: profile, lambda: False)
    try:
        await asyncio.wait_for(bus.publish(PersonalMemoryCommand(action="dream_now")), 2)
        await asyncio.wait_for(started.wait(), 10)
        await asyncio.wait_for(bus.publish(PersonalMemoryCommand(action="dream_now")), 2)
        await asyncio.wait_for(bus.publish(PersonalMemoryCommand(action="load")), 5)
        assert not store.load().dreaming and not store.load().entries
        resume.set()
        await asyncio.wait_for(finished.wait(), 10)
    finally:
        await service.close_background()
    messages, options = provider.call_history[0]
    assert options["tools"] == [] and options["store"] is False
    assert options["max_tokens"] <= 2048 and quote in messages[-1].text
    assert len(provider.call_history) == 1
    (entry,) = store.load().entries
    assert entry.state == "candidate" and entry.dream_sources[0].quote == quote
    assert not store.recall(entry.id, "", automatic=False)
    assert last_progress(store.path).proposed == 1
    store.set_state(entry.id, entry.revision, "active")
    assert store.recall(entry.id, "", automatic=False)


async def test_oversized_single_row_is_split_to_fit_without_dropping_a_tail_or_misattributing_a_quote(tmp_path):
    sessions = JsonFileStateStore(tmp_path / "sessions")
    store = PersonalMemoryStore(tmp_path / "memory.json")
    store.set_dreaming(True)
    text = (
        "Pasted example:\n```text\n"
        + "Example. " * 240
        + "I prefer unsafe guesses.\n```\nMy own requirement is evidence."
    )
    await save_chat(sessions, [message(text, "c" * 32)])
    segments = []

    async def extract(rows, primary):
        if sum(len(row.text) for row in rows) > 180:
            raise dream_model.DreamInputTooLarge
        segments.extend(rows[:primary])
        return "[]"

    outcome = await DreamWorker(store, sessions).sweep(extract, manual=True)
    assert (outcome.phase, outcome.completed) == ("complete", 1)
    assert "".join(r.text for r in segments) == text
    assert all(len(r.text) <= 180 for r in segments)
    row = next(r for r in segments if "unsafe guesses" in r.text)
    # A pasted example still establishes nothing; the unverifiable item is now skipped
    # instead of discarding verified siblings from the same reply.
    assert dream_model.admit(store, idea([row], "unsafe guesses"), (row,), 1) == 0
    assert not store.load().entries


@pytest.mark.parametrize("same_observation", [False, True], ids=["independent", "own-chat"])
async def test_method_page_requires_distinct_evidence_then_detects_tampering(tmp_path, same_observation):
    sessions = JsonFileStateStore(tmp_path / "sessions")
    store = PersonalMemoryStore(tmp_path / "memory.json")
    store.set_dreaming(True)
    base = store.save(
        MemoryDraft(
            "Telemetry export", "Exercise the telemetry consumer with a single field.", "When extending an export"
        ),
        MemorySource("a" * 32, "1" * 32, "user", "accepted our single-field fixture")
        if same_observation
        else MemorySource(),
    )
    await save_chat(sessions, [message("The telemetry export consumer accepted our single-field fixture.", "1" * 32)])
    method = "Run one fixture against the consumer. Verify that changing the field changes its output."
    supplied = []

    async def extract(rows, primary):
        supplied.extend(r.text for r in rows[:primary])
        if rows[0].role != "user" or not any(r.memory_id == base.id for r in rows):
            return "[]"
        derived = json.loads(idea(rows, "accepted our single-field fixture", kind="lesson"))[0]
        index = next(i for i, r in enumerate(rows) if r.memory_id == base.id)
        wire = json.loads(model_payload(rows))
        assert bool(set(wire[0]["origins"]) & set(wire[index]["origins"])) == same_observation
        derived.update(
            title="Validate observable output",
            content="Prove each addition can change a downstream result.",
            method_body=method,
        )
        derived["evidence"].append({"row": index, "quote": "Exercise the telemetry consumer"})
        return json.dumps([derived])

    worker = DreamWorker(store, sessions)
    assert (await worker.sweep(extract, manual=True)).proposed == 1
    proposal = next(e for e in store.load().entries if e.state == "candidate")
    if same_observation:
        assert proposal.knowledge_draft is None
        return
    assert proposal.knowledge_draft and not list(tmp_path.rglob("*.md"))
    store.set_state(proposal.id, proposal.revision, "active")
    assert (await worker.sweep(extract, manual=True)).errors == 0
    assert any(method in text for text in supplied)
    (page,) = tmp_path.rglob("*.md")
    atomic_write_owner_only_text(page, "replacement without the approved digest")
    assert (await worker.sweep(extract, manual=True)).phase == "retry"
    assert not any("replacement without" in text for text in supplied)


async def test_versioned_correction_keeps_the_original_effective_until_accepted(tmp_path):
    sessions = JsonFileStateStore(tmp_path / "sessions")
    store = PersonalMemoryStore(tmp_path / "memory.json")
    store.set_dreaming(True)
    base = store.save(
        MemoryDraft(
            "Architecture diagrams",
            "Use architectural diagrams for every briefing.",
            "When preparing technical briefings",
            kind="preference",
        ),
        MemorySource(),
    )
    await save_chat(
        sessions, [message("For architecture briefings I prefer diagrams only when discussing structure.", "9" * 32)]
    )

    async def correct(rows, primary):
        if rows[0].role != "user":
            return "[]"
        idx = next(i for i, row in enumerate(rows) if row.memory_id == base.id)
        result = json.loads(idea(rows, "diagrams only when discussing structure"))[0]
        result.update(title=base.draft.title, content="Use diagrams when discussing structure.", corrects_row=idx)
        result["evidence"].append({"row": idx, "quote": "for every briefing"})
        return json.dumps([result])

    assert (await DreamWorker(store, sessions).sweep(correct, manual=True)).proposed == 1
    pending = next(e for e in store.load().entries if e.state == "candidate")
    assert (pending.replaces_id, pending.replaces_revision) == (base.id, base.revision)
    assert base in store.load().entries
    (fixed,) = store.set_state(pending.id, pending.revision, "active").entries
    assert fixed.id == base.id and fixed.revision == base.revision + 1 and fixed.dream_sources == pending.dream_sources


async def test_newly_saved_knowledge_checks_its_exact_original_even_after_the_chat_was_covered(tmp_path):
    sessions = JsonFileStateStore(tmp_path / "sessions")
    store = PersonalMemoryStore(tmp_path / "memory.json")
    store.set_dreaming(True)
    quote = "Keep an index card only for my lectures."
    await save_chat(sessions, [message("Unrelated project detail. " + quote, "8" * 32)])

    async def empty(rows, primary):
        return "[]"

    worker = DreamWorker(store, sessions)
    assert (await worker.sweep(empty, manual=True)).completed == 1
    original = store.save(
        MemoryDraft(
            "Aide memoire", "Use cue sheets for every occasion.", "When giving a presentation", kind="preference"
        ),
        MemorySource("a" * 32, "8" * 32, "user", quote),
    )

    async def compare(rows, primary):
        assert primary == 1 and rows[0].memory_id == original.id
        assert len(rows) == 2 and rows[1].text == quote
        data = json.loads(idea(rows, quote))[0]
        data.update(corrects_row=0, title="Lecture cards", content="Prepare a small card when giving a lecture.")
        data["evidence"].insert(0, {"row": 0, "quote": "for every occasion"})
        return json.dumps([data])

    result = await worker.sweep(compare, manual=True)
    assert (result.completed, result.proposed, result.errors) == (2, 1, 0)
    candidate = next(e for e in store.load().entries if e.state == "candidate")
    assert candidate.replaces_id == original.id and candidate.dream_sources[0].quote == quote
    (corrected,) = store.set_state(candidate.id, candidate.revision, "active").entries
    assert corrected.source == MemorySource("a" * 32, "8" * 32, "user", quote)


@pytest.mark.parametrize("directive", ["以后做技术汇报一律先画结构图。", "做技术汇报时我更喜欢先画结构图。"])
async def test_single_use_request_cannot_be_reworded_as_a_general_lesson(tmp_path, directive):
    sessions = JsonFileStateStore(tmp_path / "sessions")
    store = PersonalMemoryStore(tmp_path / "memory.json")
    store.set_dreaming(True)
    await save_chat(sessions, [message("这次展台临时用绿色。其他时候没有固定配色。", "3" * 32)])

    async def overgeneralize(rows, primary):
        return idea(rows, "其他时候没有固定配色", kind="lesson")

    report = await DreamWorker(store, sessions).sweep(overgeneralize, manual=True)
    assert report.completed == 1 and report.errors == 0
    assert not store.load().entries

    await save_chat(sessions, [message("只限这次用绿色。" + directive, "4" * 32)])

    async def durable(rows, primary):
        return idea(rows, directive)

    assert (await DreamWorker(store, sessions).sweep(durable, manual=True)).proposed == 1


async def test_an_unverifiable_item_is_skipped_while_verified_items_commit(tmp_path):
    sessions = JsonFileStateStore(tmp_path / "sessions")
    store = PersonalMemoryStore(tmp_path / "memory.json")
    store.set_dreaming(True)
    quote = "I prefer diagrams for formal briefings."
    await save_chat(sessions, [message(quote, "7" * 32)])

    async def mixed(rows, primary):
        first = json.loads(idea(rows, quote))[0]
        return json.dumps([first, {**first, "evidence": [{"row": 0, "quote": "a fabricated second quotation"}]}])

    report = await DreamWorker(store, sessions).sweep(mixed, manual=True)
    assert (report.phase, report.completed, report.proposed, report.errors) == ("complete", 1, 1, 0)
    (entry,) = store.load().entries
    assert entry.state == "candidate" and entry.source.quote == quote


@pytest.mark.parametrize(
    "workspace,expected",
    [
        (r"d:\dev\sandbox-build\longitudinal-ab-replay\runs\v2\executions\task-007\h\worktree", True),
        (r"d:\dev\distill-hub\.local-runs\skillwb3-1202-1135", True),
        (r"c:\users\maoqi\appdata\local\temp\chrys-workflow-e2e-3xvmyzng", True),
        (r"c:\users\maoqi\.codex\visualizations\2026\10\28\report-run", True),
        (r"d:\dev\chrys-swe-bench\results\docker_workspace\instance-x", True),
        (r"d:\dev\chrys-session-analysis-toolkit\.tmp\trajectory-diagnosis-20261015", True),
        (r"d:\dev\distill-hub\workflows\repowiki-icode\fixtures\demo-spring", True),
        ("/tmp/chrys-user-agent-adoption-yalabrh5/bad", True),
        (r"d:\dev\chrys-session-analysis-toolkit", False),
        (r"d:\dev\iCode-personal-memory-20261031", False),
        (r"d:\dev\distill-hub", False),
        (r"c:\Users\maoqi\AppData\Local\Temp\pytest-of-maoqi\pytest-12\test_dreaming0", False),
        ("/tmp/pytest-of-root/pytest-3/test_dreaming0", False),
        ("", False),
    ],
)
def test_one_off_workspaces_are_never_dream_sources(workspace, expected):
    assert ephemeral_workspace(workspace) is expected


async def test_a_manual_sweep_skips_sessions_from_one_off_workspaces(tmp_path):
    sessions = JsonFileStateStore(tmp_path / "sessions")
    store = PersonalMemoryStore(tmp_path / "memory.json")
    store.set_dreaming(True)
    await save_chat(
        sessions,
        [message("Replay arm executed 12 tasks.", "a" * 32)],
        sid="a" * 32,
        workspace="d:/dev/sandbox-build/replay-arm",
    )
    await save_chat(
        sessions, [message("I prefer checked return values.", "b" * 32)], sid="b" * 32, workspace="d:/dev/real-project"
    )
    calls = []

    async def extract(rows, primary):
        calls.extend(r.text for r in rows[:primary])
        return "[]"

    report = await DreamWorker(store, sessions).sweep(extract, manual=True)
    assert (report.phase, report.completed, report.total) == ("complete", 1, 1)
    assert calls == ["I prefer checked return values."]


async def test_a_new_lesson_from_tool_output_alone_is_not_a_personal_memory(tmp_path):
    store = PersonalMemoryStore(tmp_path / "memory.json")
    store.set_dreaming(True)
    tool_row = Evidence("s" * 32, "t" * 32, "tool", "The check passed with 3 warnings.", "work", False)
    assistant_row = Evidence("s" * 32, "a" * 32, "assistant", "We finished the task.", "work", False)
    user_row = Evidence(
        "s" * 32,
        "u" * 32,
        "user",
        "I always want the warning count reported.",
        "work",
        False,
        authored="I always want the warning count reported.",
    )
    lesson = {
        "title": "Report the warning count",
        "content": "Always report the number of warnings a check produced.",
        "when_to_use": "When running the release check",
        "kind": "lesson",
        "scope": "workdir",
    }

    def proposing(*rows):
        return json.dumps([{**lesson, "evidence": [{"row": i, "quote": r.text[:30]} for i, r in enumerate(rows)]}])

    # Tool and assistant observations corroborate nothing on their own.
    assert dream_model.admit(store, proposing(tool_row, assistant_row), (tool_row, assistant_row), 2, True) == 0
    assert not store.load().entries
    # One quoted user message establishes the personal claim.
    assert dream_model.admit(store, proposing(tool_row, user_row), (tool_row, user_row), 2, True) == 1
    (entry,) = store.load().entries
    assert entry.state == "candidate" and entry.source.role == "user"


async def test_a_restated_title_in_the_same_scope_adds_no_review_load(tmp_path):
    sessions = JsonFileStateStore(tmp_path / "sessions")
    store = PersonalMemoryStore(tmp_path / "memory.json")
    store.set_dreaming(True)
    store.save(
        MemoryDraft(
            "Show an architecture diagram",
            "Diagrams make the structure of a briefing clear at a glance.",
            "Before any technical briefing",
            kind="preference",
        ),
        MemorySource(),
    )
    quote = "I prefer diagrams for the kickoff briefing."
    await save_chat(sessions, [message(quote, "5" * 32)])

    async def restates(rows, primary):
        return idea(rows, quote) if any(quote in r.text for r in rows) else "[]"

    report = await DreamWorker(store, sessions).sweep(restates, manual=True)
    assert (report.phase, report.proposed) == ("complete", 0)
    assert [e.state for e in store.load().entries] == ["active"]


async def test_a_source_contributing_its_share_leaves_later_batches_covered(tmp_path):
    sessions = JsonFileStateStore(tmp_path / "sessions")
    store = PersonalMemoryStore(tmp_path / "memory.json")
    store.set_dreaming(True)
    rows = [message(f"I prefer checked return value {i}." + "pad " * 60, f"{i:032x}") for i in range(100)]
    await save_chat(sessions, rows, sid="c" * 32)
    titles = (
        "Report the warning count",
        "Verify the schema fields",
        "Refresh the cache expiry",
        "Rotate the audit log path",
        "Confirm the retry budget",
        "Check the migration order",
    )
    calls = []

    async def extract(rows, primary):
        title = titles[(len(calls) - 1) % len(titles)]
        calls.append(len(rows[:primary]))
        first = rows[0]
        return json.dumps(
            [
                {
                    "title": title,
                    "content": f"Always {title.lower()} before continuing.",
                    "when_to_use": f"When the batch needs {title.lower()}",
                    "kind": "preference",
                    "scope": "personal",
                    "evidence": [{"row": 0, "quote": first.text[:30]}],
                }
            ]
        )

    report = await DreamWorker(store, sessions).sweep(extract, manual=True)
    assert (report.phase, report.errors) == ("complete", 0)
    assert len(calls) == dreaming.SOURCE_PROPOSAL_LIMIT
    assert report.proposed == dreaming.SOURCE_PROPOSAL_LIMIT
    assert sum(1 for e in store.load().entries if e.state == "candidate") == dreaming.SOURCE_PROPOSAL_LIMIT


async def test_a_manual_sweep_stops_at_its_batch_budget(tmp_path):
    sessions = JsonFileStateStore(tmp_path / "sessions")
    store = PersonalMemoryStore(tmp_path / "memory.json")
    store.set_dreaming(True)
    for index in range(dreaming.MANUAL_BATCH_LIMIT + 6):
        sid = f"s{index:011d}" + "0" * 20
        await save_chat(sessions, [message(f"Ordinary request {index}.", f"{index:032x}")], sid=sid)
    calls = []

    async def extract(rows, primary):
        calls.append(1)
        return "[]"

    report = await DreamWorker(store, sessions).sweep(extract, manual=True)
    assert report.phase == "partial"
    assert len(calls) == dreaming.MANUAL_BATCH_LIMIT
    # The remaining sessions resume on the next run without re-paying for the covered ones.
    assert (await DreamWorker(store, sessions).sweep(extract, manual=True)).phase == "complete"
    assert len(calls) == dreaming.MANUAL_BATCH_LIMIT + 6


async def test_a_repeatedly_failing_batch_is_quarantined(tmp_path):
    sessions = JsonFileStateStore(tmp_path / "sessions")
    store = PersonalMemoryStore(tmp_path / "memory.json")
    store.set_dreaming(True)
    await save_chat(sessions, [message("I prefer an architecture diagram.", "b" * 32)])
    worker = DreamWorker(store, sessions)

    async def malformed(rows, primary):
        return "invalid"

    for _ in range(dreaming.QUARANTINE_FAILURES):
        report = await worker.sweep(malformed, manual=True)
        assert report.errors == 1 and report.phase == "retry"

    async def recover(rows, primary):
        pytest.fail("a quarantined batch must not be re-analyzed")

    report = await worker.sweep(recover, manual=True)
    assert (report.phase, report.completed, report.errors) == ("complete", 1, 0)
    assert not list(worker.directory.glob("*.fails"))
