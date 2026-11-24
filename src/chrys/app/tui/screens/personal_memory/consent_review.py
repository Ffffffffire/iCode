# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Review proposals that wait for consent, without leaving the conversation.

The footer badge and ``/memory pending`` open this modal. Each row shows what
would be written and which words it came from, so confirming is an informed
click rather than a blind yes.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import HorizontalGroup, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Static

from chrys.app.tui.behaviors.insert_clipboard import INSERT_CLIPBOARD_BINDINGS, InsertClipboardScreenMixin
from chrys.app.tui.binding_display import CLOSE_BINDING, localized_binding
from chrys.app.tui.i18n import render_str, widget_localizer
from chrys.app.tui.util.source_text import sanitize_source_text
from chrys.foundation.events.personal_memory import PendingConsent, PersonalMemoryChanged, PersonalMemoryCommand

from . import messages as m

if TYPE_CHECKING:
    from chrys.foundation.events.bus import EventBus
    from chrys.foundation.i18n import MessageRef


class ConsentReviewScreen(InsertClipboardScreenMixin, ModalScreen[bool | None]):
    """Review the displayed proposals. A true result opens the candidate library."""

    DEFAULT_CSS = """
    ConsentReviewScreen { align: center middle; }
    ConsentReviewScreen > Vertical {
        width: 90; max-width: 90%; height: auto; max-height: 80%;
        border: round $tui-border-accent; background: $surface; padding: 1 2;
    }
    ConsentReviewScreen #consent-title { text-style: bold; }
    ConsentReviewScreen #consent-list { height: auto; max-height: 18; }
    ConsentReviewScreen .consent-row { padding: 0 0 1 0; }
    ConsentReviewScreen #consent-actions { height: auto; padding-top: 1; }
    ConsentReviewScreen .row-actions { height: auto; }
    ConsentReviewScreen #consent-empty { color: $text-muted; }
    """

    BINDINGS: ClassVar[list[Binding | tuple[str, str] | tuple[str, str, str]]] = [
        localized_binding("escape", "close", CLOSE_BINDING),
        localized_binding("y", "confirm_all", m.CONSENT_CONFIRM_BINDING),
        localized_binding("n", "decline_all", m.CONSENT_DROP_BINDING),
        *INSERT_CLIPBOARD_BINDINGS,
    ]

    def __init__(self, *, bus: EventBus, session_id: str, workspace: str = "", candidate_count: int = 0) -> None:
        super().__init__()
        self._bus = bus
        self._session_id = session_id
        self._workspace = workspace
        self._candidate_count = candidate_count
        self._shown: tuple[PendingConsent, ...] = ()

    def _text(self, message: MessageRef) -> str:
        return render_str(widget_localizer(self), message)

    async def on_mount(self) -> None:
        request = PersonalMemoryCommand(
            session_id=self._session_id, action="consent_list", review_workspace=self._workspace
        )

        async def receive(event: PersonalMemoryChanged) -> None:
            if event.request_id == request.event_id and event.session_id == self._session_id:
                self._shown = event.consents or ()

        await self._bus.subscribe(PersonalMemoryChanged, receive)
        try:
            await self._bus.publish(request)
        finally:
            await self._bus.unsubscribe(PersonalMemoryChanged, receive)
        if self._shown:
            await self.recompose()
        elif self._candidate_count:
            self.dismiss(True)

    def compose(self) -> ComposeResult:
        waiting = self._shown
        with Vertical(id="consent-frame") as frame:
            frame.border_title = Text(self._text(m.CONSENT_REVIEW_TITLE.bind()))
            yield Static(self._text(m.CONSENT_REVIEW_COUNT.bind(count=len(waiting))), id="consent-title")
            with VerticalScroll(id="consent-list"):
                empty = Static(self._text(m.CONSENT_EMPTY.bind()), id="consent-empty")
                empty.display = not waiting
                yield empty
                for index, item in enumerate(waiting, start=1):
                    yield self._row(item, index)
                    if len(waiting) > 1:
                        with HorizontalGroup(classes="row-actions"):
                            yield Button(Text(self._text(m.SAVE.bind())), id=f"save-{item.id}", compact=True)
                            yield Button(
                                Text(self._text(m.CONSENT_DISCARD.bind())), id=f"discard-{item.id}", compact=True
                            )
            with HorizontalGroup(id="consent-actions"):
                if waiting:
                    yield Button(Text(self._text(m.CONSENT_SAVE_ALL.bind())), id="consent-confirm", variant="primary")
                    yield Button(Text(self._text(m.CONSENT_DROP_ALL.bind())), id="consent-decline")
            if self._candidate_count:
                yield Button(
                    Text(self._text(m.CONSENT_CANDIDATES.bind(pending=self._candidate_count))),
                    id="consent-candidates",
                    compact=True,
                )

    def _row(self, item: PendingConsent, index: int) -> Static:
        draft = item.draft
        body = Text()
        body.append(f"{index}. ", style="bold")
        body.append(sanitize_source_text(draft.title), style="bold")
        scope = m.PROJECT if draft.workspace else m.PERSONAL
        body.append(" · " + self._text(scope.bind()), style="dim")
        if item.request.session_id != self._session_id:
            body.append(
                " · " + self._text(m.CONSENT_ORIGIN.bind(session=sanitize_source_text(item.request.session_id))),
                style="dim",
            )
        if item.memory_id:
            body.append("\n" + self._text(m.REPLACEMENT.bind(title=f"{item.memory_id} v{item.revision}")), style="dim")
        body.append("\n")
        body.append(sanitize_source_text(draft.content))
        if item.request.quote:
            body.append("\n")
            body.append(self._text(m.CONSENT_SPAN.bind(span=sanitize_source_text(item.request.quote))), style="dim")
        if item.source.quote and item.source.quote != item.request.quote:
            body.append("\n" + self._text(m.SOURCE.bind()) + " · ", style="dim")
            body.append(sanitize_source_text(item.source.quote), style="dim")
        row = Static(body, classes="consent-row")
        row.tooltip = Text(sanitize_source_text(draft.when_to_use or draft.title))
        return row

    async def action_close(self) -> None:
        self.dismiss(None)

    async def action_confirm_all(self) -> None:
        await self._answer(accept=True)

    async def action_decline_all(self) -> None:
        await self._answer(accept=False)

    async def _answer(self, *, accept: bool, consent_id: str = "") -> None:
        commands = [
            PersonalMemoryCommand(
                session_id=self._session_id,
                action="consent_confirm" if accept else "consent_decline",
                consent_id=item.id,
                review_workspace=self._workspace,
            )
            for item in self._shown
            if not consent_id or item.id == consent_id
        ]
        targets = {command.event_id: command.consent_id for command in commands}
        resolved: set[str] = set()

        async def receive(event: PersonalMemoryChanged) -> None:
            if event.request_id in targets and (not event.error or event.error_code == "memory_consent_missing"):
                resolved.add(targets[event.request_id])

        await self._bus.subscribe(PersonalMemoryChanged, receive)
        try:
            for command in commands:
                await self._bus.publish(command)
        finally:
            await self._bus.unsubscribe(PersonalMemoryChanged, receive)
        self._shown = tuple(item for item in self._shown if item.id not in resolved)
        if self._shown:
            await self.recompose()
        else:
            self.dismiss(None)

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "consent-confirm":
            await self.action_confirm_all()
        elif event.button.id == "consent-decline":
            await self.action_decline_all()
        elif event.button.id == "consent-candidates":
            self.dismiss(True)
        elif event.button.id:
            action, _, consent_id = event.button.id.partition("-")
            if action in ("save", "discard"):
                await self._answer(accept=action == "save", consent_id=consent_id)
