# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Project stored memory tool results into a model request and identify the revisions it actually carries."""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping, Sequence
from copy import copy
from datetime import UTC, datetime

from chrys.foundation.models.personal_memory import MemorySnapshot
from chrys.foundation.models.turns import opens_turn
from chrys.foundation.tool_kinds import KIND_CONTEXT, TOOL_CALL_KIND_METADATA_KEY
from chrys.foundation.tool_result_metadata import TOOL_RESULT_METADATA_KEY, memory_review_deferred
from chrys.kernel import Content, Message
from chrys.kernel.compaction import EXCLUDED_KEY
from chrys.kernel.exchanges import (
    EmptyIdPolicy,
    LiveAccessor,
    NoneIdPolicy,
    PairingPolicy,
    iter_exchanges,
    pair_results,
)
from chrys.service.tools.names import PERSONAL_MEMORY_TOOL_NAMES

from .store import PersonalMemoryStore

FUNCTION_RESULTS = PairingPolicy(
    call_types=frozenset({"function_call"}),
    result_types=frozenset({"function_result"}),
    include_informational_calls=False,
    none_id=NoneIdPolicy.IGNORE,
    empty_id=EmptyIdPolicy.POSITIONAL,
    malformed_id="treat_as_none",
)


MEMORY_RESULT_VIEW = "personal_memory_view"
_WITHDRAWN_ACTION = (
    "Action NOT EXECUTED. The earlier memory advice was withdrawn. Reconsider the action under current instructions."
)


def tool_view(name: str | None, arguments: object) -> str:
    if name != "recall_memory":
        return "write"
    return "inspection" if isinstance(arguments, Mapping) and arguments.get("for_update") else "recall"


def _results(messages: Sequence[Message]) -> Iterator[tuple[tuple[int, int], Content, str]]:
    # Stored conversations can send just the result, with its call already at the provider.
    marked: set[tuple[int, int]] = set()
    legacy_calls = False
    for i, message in enumerate(messages):
        if message.additional_properties.get(EXCLUDED_KEY):
            continue
        for j, content in enumerate(message.contents):
            if content.type == "function_call" and content.name in PERSONAL_MEMORY_TOOL_NAMES:
                legacy_calls = True
            if content.type != "function_result":
                continue
            metadata = content.additional_properties.get(TOOL_RESULT_METADATA_KEY)
            if not isinstance(metadata, Mapping):
                continue
            view = "action" if memory_review_deferred(metadata) else metadata.get(MEMORY_RESULT_VIEW)
            if view in ("action", "inspection", "recall", "write"):
                marked.add((i, j))
                yield (i, j), content, view
    if not legacy_calls:
        return
    accessor = LiveAccessor()
    for exchange in iter_exchanges(messages, accessor):
        pairing = pair_results(messages, exchange, accessor, FUNCTION_RESULTS)
        for assignments in (*pairing.truthy_assignments.values(), *pairing.falsy_assignments.values()):
            for call_pos, result_pos in assignments:
                if result_pos is None or (result_pos.message_index, result_pos.content_index) in marked:
                    continue
                message = messages[result_pos.message_index]
                if message.additional_properties.get(EXCLUDED_KEY):
                    continue
                result = message.contents[result_pos.content_index]
                call = messages[call_pos.message_index].contents[call_pos.content_index]
                if call.name not in PERSONAL_MEMORY_TOOL_NAMES or call.additional_properties.get(
                    TOOL_CALL_KIND_METADATA_KEY
                ) not in (None, KIND_CONTEXT):
                    continue
                yield (
                    (result_pos.message_index, result_pos.content_index),
                    result,
                    tool_view(call.name, call.parse_arguments()),
                )


def _versions(
    result: Content, kind: str, sections: set[tuple[str, int]] | None = None
) -> Iterator[tuple[str, int] | None]:
    """Yield the revision of a complete row, or None when a clipped row cannot be checked."""
    if not isinstance(result.result, str) or result.exception is not None:
        return
    for line in result.result.split("\n"):
        if not line.startswith("{"):
            continue
        try:
            record = json.loads(line)
        except ValueError, RecursionError:
            yield None
            continue
        if not isinstance(record, dict):
            continue
        rows = record.get("memories", ()) if kind == "inspection" else (record,)
        if not isinstance(rows, (tuple, list)):
            continue
        for row in rows:
            if isinstance(row, dict) and isinstance(row.get("id"), str) and type(row.get("revision")) is int:
                version = (row["id"], row["revision"])
                if sections is not None and kind == "recall" and isinstance(row.get("knowledge_section"), str):
                    sections.add(version)
                yield version


def _action_refs(result: Content) -> set[tuple[str, int]]:
    metadata = result.additional_properties.get(TOOL_RESULT_METADATA_KEY)
    refs = metadata.get("memory_refs") if isinstance(metadata, Mapping) else None
    if not isinstance(refs, (list, tuple)):
        return set()
    return {
        (row["id"], row["revision"])
        for row in refs
        if isinstance(row, dict) and isinstance(row.get("id"), str) and type(row.get("revision")) is int
    }


def request_evidence(
    messages: Sequence[Message], opening_text: str, opening_refs: set[tuple[str, int]]
) -> tuple[set[tuple[str, int]], set[tuple[str, int]], set[tuple[str, int]]]:
    """Identify the revisions supplied and any deferred actions whose withdrawal notice is on the wire."""
    versions: set[tuple[str, int]] = set()
    withdrawals: set[tuple[str, int]] = set()
    sections: set[tuple[str, int]] = set()
    if opening_refs and any(
        content.type == "text" and content.text == opening_text
        for message in messages
        if message.role == "user" and not message.additional_properties.get(EXCLUDED_KEY)
        for content in message.contents
    ):
        versions.update(opening_refs)
    start = next((i for i in range(len(messages) - 1, -1, -1) if opens_turn(messages[i])), 0)
    for _, result, kind in _results(messages[start:]):
        if kind == "action" and result.result == _WITHDRAWN_ACTION:
            withdrawals.update(_action_refs(result))
        elif kind in ("action", "recall"):
            versions.update(version for version in _versions(result, kind, sections) if version is not None)
    return versions, withdrawals, sections


def withdraw_tool_results(
    messages: list[Message], state: MemorySnapshot | None, workspace: str, excluded: tuple[str, ...]
) -> None:
    """Hide superseded advice on the request copy. Keep call/result pairs and the user's transcript intact."""
    last_user = next((i for i in range(len(messages) - 1, -1, -1) if opens_turn(messages[i])), 0)
    entries = None
    now = datetime.now(UTC)
    changed: set[int] = set()
    for (index, content_index), result, kind in _results(messages):
        withdraw = (
            state is None or state.mode == "off" or index < last_user or (kind == "action" and state.mode != "auto")
        )
        if not withdraw and state is not None:
            versions = set(_versions(result, kind))
            # The kernel may clip a whole JSON row when bounding a tool result.
            if kind == "action" and not _action_refs(result).issubset(versions):
                withdraw = True
            for version in versions:
                if withdraw:
                    break
                if version is None:
                    withdraw = True
                    break
                memory_id, revision = version
                if entries is None:
                    entries = {entry.id: entry for entry in state.entries}
                entry = entries.get(memory_id)
                withdraw = entry is None or entry.revision != revision or entry.draft.workspace not in ("", workspace)
                if not withdraw and entry is not None and kind in ("action", "recall"):
                    withdraw = memory_id in excluded or not PersonalMemoryStore.advice_current(
                        entry, entries, automatic=kind == "action", now=now
                    )
                if withdraw:
                    break
        if not withdraw:
            continue
        notice = (
            _WITHDRAWN_ACTION if kind == "action" else "The previous memory tool result is withdrawn for this request."
        )
        if index not in changed:
            view = copy(messages[index])
            view.contents = list(view.contents)
            messages[index] = view
            changed.add(index)
        replacement = copy(result)
        replacement.result = notice
        replacement.items = [Content.from_text(notice)]
        messages[index].contents[content_index] = replacement
