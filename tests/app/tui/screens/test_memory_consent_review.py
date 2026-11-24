# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# ruff: noqa: RUF001 -- Titles and spans are user-visible Chinese, punctuation included.

"""Waiting proposals are reviewable in one modal, and confirming writes them."""

from __future__ import annotations

from pathlib import Path

import pytest
from textual.widgets import Static

from chrys.app.tui.screens.personal_memory.consent_review import ConsentReviewScreen
from chrys.app.tui.screens.personal_memory.indicator import PersonalMemoryIndicator
from chrys.app.tui.screens.personal_memory.screen import PersonalMemoryScreen
from chrys.foundation.events.bus import EventBus
from chrys.foundation.events.personal_memory import PersonalMemoryChanged, PersonalMemoryCommand
from chrys.foundation.models.personal_memory import MemoryDraft, MemorySource
from chrys.kernel import Message
from chrys.service.personal_memory.consent import ConsentQueue
from chrys.service.personal_memory.controller import PersonalMemoryController
from chrys.service.personal_memory.runtime import PersonalMemoryRuntime
from chrys.service.personal_memory.store import PersonalMemoryStore
from tests.support.tui_app_harness import SessionGenerationEngine, make_chrys_app
from tests.support.tui_helpers import click_when_settled, rich_plain
from tests.support.waiting import wait_for

_DRAFT = MemoryDraft("提交前先跑测试", "提交前先跑测试。", "准备提交改动时")


def _queue(store: PersonalMemoryStore, title: str, span: str = "记住这条") -> str:
    draft = MemoryDraft(title, f"{title}：{_DRAFT.content}", _DRAFT.when_to_use)
    return (
        ConsentQueue(store)
        .offer(draft=draft, source=MemorySource(), request=MemorySource(session_id="session", quote=span))
        .id
    )


async def _open(tmp_path: Path, bus: EventBus, pilot) -> ConsentReviewScreen:
    app = pilot.app
    screen = ConsentReviewScreen(bus=bus, session_id="session")
    app.push_screen(screen)
    await wait_for(lambda: screen.is_mounted and bool(screen.query("#consent-empty")), pilot=pilot)
    return screen


async def test_the_modal_lists_each_waiting_proposal(tmp_path: Path) -> None:
    bus = EventBus()
    store = PersonalMemoryStore(tmp_path / "memory.json")
    await bus.subscribe(PersonalMemoryCommand, PersonalMemoryController(bus, store).handle)
    _queue(store, "提交前先跑测试")
    ConsentQueue(store).offer(
        draft=MemoryDraft("评审分两条线", "Check design and behavior", "during review"),
        source=MemorySource(role="assistant", quote="A separate source for this finding"),
        request=MemorySource(session_id="session", quote="Save this finding"),
    )
    app = make_chrys_app(tmp_path / "sessions", engine=SessionGenerationEngine(), event_bus=bus)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await _open(tmp_path, bus, pilot)
        rows = screen.query(".consent-row")
        assert len(rows) == 2
        text = "\n".join(rich_text for rich_text in (str(row.render()) for row in rows))
        assert "提交前先跑测试" in text and "评审分两条线" in text
        assert "A separate source for this finding" in text and "Save this finding" in text


async def test_confirming_saves_every_waiting_proposal(tmp_path: Path) -> None:
    bus = EventBus()
    store = PersonalMemoryStore(tmp_path / "memory.json")
    await bus.subscribe(PersonalMemoryCommand, PersonalMemoryController(bus, store).handle)
    _queue(store, "提交前先跑测试")
    _queue(store, "评审分两条线")
    app = make_chrys_app(tmp_path / "sessions", engine=SessionGenerationEngine(), event_bus=bus)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await _open(tmp_path, bus, pilot)
        await screen.action_confirm_all()
        await wait_for(lambda: ConsentQueue(store).pending("session") == (), pilot=pilot)
        assert [entry.draft.title for entry in store.load().entries] == ["提交前先跑测试", "评审分两条线"]


async def test_dropping_leaves_the_library_untouched(tmp_path: Path) -> None:
    bus = EventBus()
    store = PersonalMemoryStore(tmp_path / "memory.json")
    await bus.subscribe(PersonalMemoryCommand, PersonalMemoryController(bus, store).handle)
    _queue(store, "提交前先跑测试")
    app = make_chrys_app(tmp_path / "sessions", engine=SessionGenerationEngine(), event_bus=bus)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await _open(tmp_path, bus, pilot)
        await screen.action_decline_all()
        await wait_for(lambda: ConsentQueue(store).pending("session") == (), pilot=pilot)
        assert store.load().entries == ()


async def test_the_modal_shows_an_empty_notice_when_nothing_waits(tmp_path: Path) -> None:
    bus = EventBus()
    app = make_chrys_app(tmp_path / "sessions", engine=SessionGenerationEngine(), event_bus=bus)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await _open(tmp_path, bus, pilot)
        empty = screen.query_one("#consent-empty", Static)
        assert empty.display is True
        assert not screen.query(".consent-row")


@pytest.mark.parametrize("accept", [True, False])
async def test_answer_only_covers_proposals_displayed_when_opened(tmp_path: Path, accept: bool) -> None:
    bus = EventBus()
    store = PersonalMemoryStore(tmp_path / "memory.json")
    await bus.subscribe(PersonalMemoryCommand, PersonalMemoryController(bus, store).handle)
    _queue(store, "Displayed")
    app = make_chrys_app(tmp_path / "sessions", engine=SessionGenerationEngine(), event_bus=bus)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await _open(tmp_path, bus, pilot)
        await wait_for(lambda: bool(screen.query(".consent-row")), pilot=pilot)
        _queue(store, "Arrived afterwards")
        if accept:
            await screen.action_confirm_all()
        else:
            await screen.action_decline_all()
        assert [p.draft.title for p in ConsentQueue(store).pending("session")] == ["Arrived afterwards"]
        assert [e.draft.title for e in store.load().entries] == (["Displayed"] if accept else [])


async def test_tool_offered_memory_reaches_the_footer_and_slash_review(tmp_path: Path) -> None:
    bus = EventBus()
    store = PersonalMemoryStore(tmp_path / "memory.json")
    await bus.subscribe(PersonalMemoryCommand, PersonalMemoryController(bus, store).handle)
    app = make_chrys_app(tmp_path / "sessions", engine=SessionGenerationEngine(), event_bus=bus)
    runtime = PersonalMemoryRuntime(bus=bus, session_id="session", workspace=str(tmp_path), store=store)
    phrase = "Staging verifies the rollback flags"
    async with app.run_test(size=(100, 40)) as pilot:
        main = app._main_screen
        main.chat_session_id = "session"
        indicator = main.query_one(PersonalMemoryIndicator)
        await wait_for(lambda: indicator.session_id == "session", pilot=pilot)
        main.chat_workspace_cwd = str(tmp_path)
        runtime.observe([Message("user", [phrase])])
        await runtime.propose_memory(
            title="Staging rollback",
            content=phrase,
            when_to_use="during release",
            kind="preference",
            source_quote=phrase,
            intent_quote=phrase,
            save_now=True,
            project_only=True,
        )
        await wait_for(lambda: "Review 1" in rich_plain(indicator.content), pilot=pilot)
        assert main._suggestions.dispatch_slash_command("/memory pending")
        await wait_for(
            lambda: (
                isinstance(app.screen, ConsentReviewScreen)
                and app.screen.is_mounted
                and bool(app.screen.query(".consent-row"))
            ),
            pilot=pilot,
        )
        row = rich_plain(app.screen.query_one(".consent-row", Static).render())
        assert phrase in row and "This project only" in row
        await pilot.press("y")
        await wait_for(lambda: not indicator.consent_ids("session"), pilot=pilot)
        assert [entry.draft.content for entry in store.load().entries] == [phrase]


async def test_reopening_workspace_shows_pending_count_and_allows_individual_review(
    tmp_path: Path, monkeypatch
) -> None:
    path = tmp_path / "memory.json"
    earlier = PersonalMemoryStore(path)
    earlier.configure("auto", True)
    earlier.save(_DRAFT, MemorySource(), candidate=True)
    queue = ConsentQueue(earlier)

    def offer(title: str, workspace: Path):
        return queue.offer(
            draft=MemoryDraft(title, title, "during release"),
            request=MemorySource(session_id="earlier", quote=title),
            source=MemorySource(session_id="earlier", quote=title),
            request_workspace=str(workspace),
        )

    first = offer("Inspect the release manifest", tmp_path)
    second = offer("Check staging capacity", tmp_path)
    offer("Other workspace only", tmp_path / "other")
    bus = EventBus()
    await bus.subscribe(PersonalMemoryCommand, PersonalMemoryController(bus, PersonalMemoryStore(path)).handle)
    app = make_chrys_app(tmp_path / "sessions", engine=SessionGenerationEngine(), event_bus=bus)
    notices = []
    monkeypatch.setattr(PersonalMemoryIndicator, "notify", lambda _widget, message, **_kwargs: notices.append(message))
    async with app.run_test(size=(100, 40)) as pilot:
        main = app._main_screen
        main.chat_session_id = "new-chat"
        main.chat_workspace_cwd = str(tmp_path)
        indicator = main.query_one(PersonalMemoryIndicator)
        await wait_for(lambda: "Review 3" in rich_plain(indicator.content), pilot=pilot)
        assert any("/memory pending" in notice for notice in notices)
        await bus.publish(
            PersonalMemoryChanged(
                session_id="new-chat", review_workspace=indicator.review_workspace, consents=(), consent_generation=0
            )
        )
        await pilot.pause()
        assert "Review 3" in rich_plain(indicator.content)
        await click_when_settled(pilot, indicator)
        await wait_for(
            lambda: (
                isinstance(app.screen, ConsentReviewScreen)
                and app.screen.is_mounted
                and len(app.screen.query(".consent-row")) == 2
            ),
            pilot=pilot,
        )
        screen = app.screen
        rows = " ".join(rich_plain(row.render()) for row in screen.query(".consent-row"))
        assert "From chat earlier" in rows and "Other workspace only" not in rows
        await click_when_settled(pilot, screen.query_one(f"#discard-{first.id}"))
        await wait_for(lambda: len(screen.query(".consent-row")) == 1, pilot=pilot)
        assert queue.pending("new-chat", str(tmp_path)) == (second,)
        await click_when_settled(pilot, screen.query_one("#consent-candidates"))
        await wait_for(
            lambda: (
                isinstance(app.screen, PersonalMemoryScreen)
                and app.screen.is_mounted
                and app.screen.current_view == "candidate"
            ),
            pilot=pilot,
        )
        await pilot.press("escape")
        await wait_for(lambda: "Review 2" in rich_plain(indicator.content), pilot=pilot)
        main.chat_workspace_cwd = str(tmp_path / "other")
        await wait_for(lambda: "Other workspace only" in rich_plain(indicator.tooltip), pilot=pilot)
        assert second.draft.title not in rich_plain(indicator.tooltip)
        main.chat_workspace_cwd = str(tmp_path / "no-proposals")
        await wait_for(lambda: "Review 1" in rich_plain(indicator.content), pilot=pilot)
        assert main._suggestions.dispatch_slash_command("/memory pending")
        await wait_for(
            lambda: (
                isinstance(app.screen, PersonalMemoryScreen)
                and app.screen.is_mounted
                and app.screen.current_view == "candidate"
            ),
            pilot=pilot,
        )


async def test_quick_add_announces_the_store_result_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bus = EventBus()
    store = PersonalMemoryStore(tmp_path / "memory.json")
    await bus.subscribe(PersonalMemoryCommand, PersonalMemoryController(bus, store).handle)
    app = make_chrys_app(tmp_path / "sessions", engine=SessionGenerationEngine(), event_bus=bus)
    notices = []

    def record(message: str, *, severity="information", **_kwargs) -> None:
        notices.append(severity)

    def unavailable(*_args, **_kwargs):
        raise OSError("disk unavailable")

    async with app.run_test(size=(100, 40)) as pilot:
        main = app._main_screen
        main.chat_session_id = "session"
        indicator = main.query_one(PersonalMemoryIndicator)
        await wait_for(lambda: indicator.session_id == "session", pilot=pilot)
        monkeypatch.setattr(main, "notify", record)
        monkeypatch.setattr(indicator, "notify", record)
        with monkeypatch.context() as patch:
            patch.setattr(store, "save", unavailable)
            assert main._suggestions.dispatch_slash_command("/memory add Deterministic release checks")
            await wait_for(lambda: "warning" in notices, pilot=pilot)
        assert notices == ["warning"]
        assert not store.load().entries
        assert main._suggestions.dispatch_slash_command("/memory add Deterministic release checks")
        await wait_for(lambda: "information" in notices, pilot=pilot)
        assert notices == ["warning", "information"]
        assert len(store.load().entries) == 1
