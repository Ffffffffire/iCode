# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Bounded, attributable evidence from iCode's chat replay and approved memory."""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, replace
from typing import Any

from chrys.foundation.models.history_markers import HistoryMarkerKind
from chrys.foundation.models.personal_memory import MemoryDraft, MemorySource, PersonalMemory
from chrys.foundation.trajectory.metadata import read_analytics_item_id
from chrys.kernel import EXCLUDED_KEY
from chrys.kernel.exchanges import DictAccessor, iter_exchanges, pair_results
from chrys.service.session.message_metadata import (
    MESSAGE_CREATED_AT_KEY,
    is_compaction_tool_summary,
    try_normalize_created_at,
)
from chrys.service.state.folds import message_properties
from chrys.service.state.store import ChatSessionMeta, SessionTranscript, normalize_transcript_message
from chrys.service.tools.names import PERSONAL_MEMORY_TOOL_NAMES

from .request import FUNCTION_RESULTS
from .retrieval import decision_terms
from .store import workspace_key
from .write_intent import declines_memory, restricts_to_project, unquoted_text

PIECE_CHARS = 2000
BATCH_CHARS = 7000
METHOD_REVIEW_VERSION = "decision-methods-v1"
# A workspace under one of these never reopens as a real working directory: replay
# arms and experiment scratch folders, vendored fixture trees, throwaway tool
# visualizations, container workspaces and platform temp roots. Evidence from them
# cannot support a workdir memory, so the dreamer never draws on them.
_EPHEMERAL_WORKSPACE = re.compile(
    r"[\\/](?:sandbox-build[^\\/]*|\.local-runs|worktree|docker_workspace|fixtures|visualizations|\.tmp|\.repowiki)[\\/]"
    r"|[\\/](?:temp|tmp)[\\/]chrys-[^\\/]*"
    r"|[\\/]\.codex[\\/]tmp[\\/]",
    re.IGNORECASE,
)
_SECRET = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
    r"|(?:\b(?:api[_-]?key|access[_-]?token|password|authorization)\s*[:=]\s*[\"']?(?:Bearer\s+)?[^\s\"',;}]+)"
    r"|\b(?:sk-[a-zA-Z0-9_-]{16,}|gh[pousr]_[a-zA-Z0-9_]{20,}|Bearer\s+[a-zA-Z0-9._~+/-]{12,})",
    re.IGNORECASE | re.DOTALL,
)


def ephemeral_workspace(workspace: str) -> bool:
    """True when a workspace is a one-off scratch directory that will not reopen."""
    return bool(workspace) and bool(_EPHEMERAL_WORKSPACE.search(workspace))


def digest(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode("utf-8")).hexdigest()


def redact_evidence(text: str) -> str:
    return _SECRET.sub("[redacted]", text)


@dataclass(frozen=True, slots=True)
class Evidence:
    session: str
    item: str
    role: str
    text: str
    workspace: str
    project_only: bool = False
    memory_id: str = ""
    revision: int = 0
    authored: str = ""
    offset: int = 0
    recorded_at: str = ""
    title: str = ""
    source_for: str = ""
    supporting_origins: frozenset[str] = frozenset()
    topics: tuple[str, ...] = ()
    section_id: str = ""
    section_body: str = ""
    review_reason: str = ""
    review_versions: tuple[tuple[str, int], ...] = ()
    review_stamp: str = ""
    observed_file: str = ""
    outcomes: tuple[tuple[str, str], ...] = ()
    memory_draft: MemoryDraft | None = None

    @property
    def origin_ids(self) -> frozenset[str]:
        return self.supporting_origins.union((self.session or self.memory_id,))

    @property
    def key(self) -> str:
        return digest(
            self.workspace,
            self.role,
            self.item,
            str(self.revision),
            str(self.offset),
            self.text,
            str(self.project_only),
            self.authored,
            *((METHOD_REVIEW_VERSION,) if self.memory_id else ()),
            *((self.review_stamp,) if self.review_stamp else ()),
            *(part for attribution in self.outcomes for part in attribution),
        )

    def slice(self, start: int, stop: int) -> Evidence:
        return replace(self, text=self.text[start:stop], authored=self.authored[start:stop], offset=self.offset + start)


def _pieces(row: Evidence) -> Iterator[Evidence]:
    text = redact_evidence(row.text).strip()
    # Mask pasted examples on the complete message so a chunk boundary inside a quote cannot change its author.
    row = replace(row, text=text, authored=unquoted_text(text) if row.role == "user" else "")
    for offset in range(0, len(text), PIECE_CHARS):
        yield row.slice(offset, offset + PIECE_CHARS)


def memory_evidence(entry: PersonalMemory, page: str = "") -> Iterator[Evidence]:
    draft = entry.draft
    body = "\n".join(filter(None, (draft.title, draft.content, draft.when_to_use, draft.reconsider_when, page)))
    origins = {
        s.session_id or s.item_id for s in (entry.source, *entry.dream_sources) if s.session_id or s.role == "memory"
    }
    origins.update(r.memory_id for r in draft.relations if r.kind in ("derived_from", "merged_from"))
    yield from _pieces(
        Evidence(
            "",
            entry.id,
            "memory",
            body,
            draft.workspace,
            bool(draft.workspace),
            entry.id,
            entry.revision,
            recorded_at=entry.updated_at,
            supporting_origins=frozenset(filter(None, origins)),
            topics=draft.topics,
            memory_draft=draft,
            section_id=draft.knowledge_ref.section_id if draft.knowledge_ref else "",
        )
    )


def _visible_results(messages: list[dict[str, Any]]) -> dict[tuple[int, int], str]:
    """Identify real, paired tool observations; memory tools merely repeat earlier evidence."""
    result = {}
    accessor = DictAccessor()
    for exchange in iter_exchanges(messages, accessor):
        pairing = pair_results(messages, exchange, accessor, FUNCTION_RESULTS)
        for assignments in (*pairing.truthy_assignments.values(), *pairing.falsy_assignments.values()):
            for call_ref, result_ref in assignments:
                if result_ref is None:
                    continue
                parent = messages[call_ref.message_index]
                name = parent["contents"][call_ref.content_index].get("name", "")
                if name and name not in PERSONAL_MEMORY_TOOL_NAMES and not message_properties(parent).get(EXCLUDED_KEY):
                    result[(result_ref.message_index, result_ref.content_index)] = name
    return result


def transcript_evidence(
    transcript: SessionTranscript, session: str, workspace: str, *, title: str = ""
) -> list[Evidence]:
    chunks = [
        [normalize_transcript_message(m) for m in fold.raw_block.get("messages", []) if isinstance(m, dict)]
        for fold in transcript.folds
        if fold.raw_block is not None
    ]
    chunks.append(transcript.messages)
    seen: set[str] = set()
    output = []
    withheld = False
    limited = False
    for messages in chunks:
        tools = _visible_results(messages)
        for index, msg in enumerate(messages):
            props = message_properties(msg)
            if (
                props.get(EXCLUDED_KEY)
                or props.get(HistoryMarkerKind.KEY)
                or props.get(HistoryMarkerKind.CONTINUATION_KEY)
                or is_compaction_tool_summary(msg)
            ):
                continue
            role = msg.get("role")
            if role not in ("user", "assistant", "tool"):
                continue
            contents = msg.get("contents", [])
            if role == "user":
                original = "\n".join(
                    c["text"]
                    for c in contents
                    if isinstance(c, dict) and c.get("type") == "text" and isinstance(c.get("text"), str)
                )
                if original.strip():
                    withheld = declines_memory(original)
                    limited = restricts_to_project(original)
            if withheld:
                continue
            for pos, content in enumerate(contents):
                if not isinstance(content, dict):
                    continue
                if (index, pos) in tools:
                    text = content.get("result")
                    source_role = "tool"
                elif role != "tool" and content.get("type") == "text":
                    text = content.get("text")
                    source_role = role
                else:
                    continue
                if not isinstance(text, str) or not text.strip():
                    continue
                identity = read_analytics_item_id(content.get("additional_properties")) or read_analytics_item_id(props)
                identity = identity or "legacy-" + digest(session, source_role, text)
                row = Evidence(
                    session,
                    identity,
                    source_role,
                    text,
                    workspace,
                    limited,
                    recorded_at=try_normalize_created_at(props.get(MESSAGE_CREATED_AT_KEY)) or "",
                    title=title,
                )
                for piece in _pieces(row):
                    if piece.key not in seen:
                        seen.add(piece.key)
                        output.append(piece)
    return output


def batches(rows: Iterable[Evidence], limit: int = BATCH_CHARS) -> Iterator[tuple[Evidence, ...]]:
    batch: list[Evidence] = []
    size = 0
    for row in rows:
        if batch and (size + len(row.text) > limit or len(batch) >= 12):
            yield tuple(batch)
            batch, size = [], 0
        batch.append(row)
        size += len(row.text)
    if batch:
        yield tuple(batch)


def model_payload(rows: Sequence[Evidence]) -> str:
    origins: dict[str, int] = {}
    payload: list[dict[str, object]] = []
    for i, row in enumerate(rows):
        origin_ids = [origins.setdefault(key, len(origins)) for key in sorted(row.origin_ids)]
        payload.append(
            {
                "row": i,
                "origins": origin_ids,
                "source": row.role,
                "recorded_at": row.recorded_at or None,
                "workspace": row.workspace or None,
                "text": row.text,
            }
        )
        if row.title:
            payload[-1]["session_title"] = row.title
        if row.source_for:
            payload[-1]["original_for_rows"] = [
                k for k, candidate in enumerate(rows) if candidate.memory_id == row.source_for
            ]
        if row.memory_id:
            payload[-1]["memory_scope"] = "workdir" if row.workspace else "personal"
        if row.topics:
            payload[-1]["decision_topics"] = [redact_evidence(topic) for topic in row.topics]
        if row.section_id:
            payload[-1]["method_section"] = row.section_id
        if row.section_body:
            payload[-1]["current_section"] = row.section_body
        if row.review_reason:
            payload[-1]["needs_repair"] = redact_evidence(row.review_reason)
        if row.outcomes:
            observed = dict(row.outcomes)
            related = [
                {"row": k, "outcome": observed[m.memory_id]} for k, m in enumerate(rows) if m.memory_id in observed
            ]
            if related:
                payload[-1]["use_evidence"] = related
    return json.dumps(payload, ensure_ascii=False)


class RelatedChats:
    """Use the session browser's prompt excerpts for routing, then quote an original occurrence."""

    def __init__(self, sessions: list[ChatSessionMeta]) -> None:
        self.metas = {meta.session_id: meta for meta in sessions}
        self.postings: dict[tuple[str, str], list[str]] = defaultdict(list)
        for meta in sessions:
            scope = workspace_key(meta.primary_cwd)
            for term in decision_terms(meta.display_title + "\n" + meta.user_prompt_search_text, automatic=False):
                self.postings[scope, term].append(meta.session_id)

    def find(self, rows: tuple[Evidence, ...]) -> tuple[ChatSessionMeta | None, frozenset[str]]:
        terms = decision_terms("\n".join(row.text[:350] for row in rows), automatic=False)
        own = self.metas.get(rows[0].session)
        scores: dict[str, float] = defaultdict(float)
        lists = sorted(
            (
                self.postings[rows[0].workspace, term]
                for term in sorted(terms)
                if (rows[0].workspace, term) in self.postings
            ),
            key=len,
        )
        for hits in lists[:16]:
            if len(hits) <= 64:
                for sid in hits:
                    scores[sid] += 1 / len(hits)
        for sid in sorted(scores, key=scores.__getitem__, reverse=True):
            other = self.metas[sid]
            if own is None or (
                sid != own.session_id
                and sid != own.parent_session_id
                and other.parent_session_id not in {own.session_id, own.parent_session_id or "-"}
            ):
                return other, terms
        return None, terms

    @staticmethod
    def original(rows: list[Evidence], source: MemorySource, workspace: str) -> tuple[Evidence, ...]:
        for row in rows:
            if row.item != source.item_id or row.role != source.role or row.role not in ("user", "tool", "assistant"):
                continue
            if source.quote and (offset := row.text.find(source.quote)) >= 0:
                if row.workspace == workspace:
                    return (row,)
                # A personal note may cite a user in a project. Reopen only the already cited words across scopes.
                if not workspace and row.role == "user" and not row.project_only:
                    return (row.slice(offset, offset + len(source.quote)),)
        return ()

    @staticmethod
    def excerpt(rows: list[Evidence], query: tuple[Evidence, ...], terms: frozenset[str]) -> tuple[Evidence, ...]:
        identities = {r.item for r in query}
        copies = {r.text for r in query}
        best = None
        best_score = 0
        for row in rows:
            if row.role not in ("user", "tool") or row.item in identities or row.text in copies:
                continue
            shared = terms & decision_terms(row.text, automatic=False)
            score = sum(not term.startswith("@") for term in shared)
            if score >= 2 and score > best_score:
                best, best_score = row, score
        return (best,) if best else ()
