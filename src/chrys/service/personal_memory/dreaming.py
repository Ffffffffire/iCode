# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Resumable, single-owner replay over iCode chat history and approved personal knowledge."""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import asdict, dataclass, field, replace
from functools import partial
from itertools import chain
from pathlib import Path
from time import time as _wall_time
from typing import TYPE_CHECKING

from chrys.foundation.models.personal_memory import (
    DreamProgress,
    MemoryActivity,
    MemorySnapshot,
    MemorySource,
    PersonalMemory,
)
from chrys.foundation.platform.files import (
    atomic_write_owner_only_text,
    fsync_directory,
    secure_open_owner_only_append,
    secure_open_owner_only_binary,
    secure_unlink_owner_verified,
)
from chrys.foundation.util.lock import FileLock
from chrys.foundation.util.once_close import finish_close
from chrys.service.state.store import SESSION_FILE_NAME, SESSION_RECOVERY_FILE_NAME, ChatSessionMeta

from . import knowledge
from .dream_model import DreamInputTooLarge, admit
from .dream_sources import (
    METHOD_REVIEW_VERSION,
    Evidence,
    RelatedChats,
    batches,
    digest,
    ephemeral_workspace,
    memory_evidence,
    redact_evidence,
    transcript_evidence,
)
from .organize import OrganizeQueue, OrganizeReason
from .retrieval import MemoryRetriever, decision_terms
from .store import MemoryStoreError, PersonalMemoryStore, workspace_key

if TYPE_CHECKING:
    from chrys.service.state.store import StateStore

type Analyze = Callable[[tuple[Evidence, ...], int], Awaitable[str]]
type Notify = Callable[[DreamProgress], Awaitable[None]]
_log = logging.getLogger(__name__)
WEEKLY_INTERVAL = 7 * 24 * 60 * 60
WEEKLY_BATCH_LIMIT = 8
# A manual sweep is bounded as well: one click must not pay for an unbounded
# replay of the whole history. The next run resumes from the unacknowledged batches.
MANUAL_BATCH_LIMIT = 64
# Candidate floods bury the review queue; each run and each source gets a share,
# and the remainder stays unacknowledged for a later run.
SWEEP_PROPOSAL_LIMIT = 50
SOURCE_PROPOSAL_LIMIT = 3
# A batch that keeps failing the same way is a poison pill: skip its evidence
# instead of re-paying the provider for an identical request.
QUARANTINE_FAILURES = 3


class _WeeklyLimit(Exception):
    """The next pass resumes from already acknowledged evidence."""


class _ProviderUnavailable(RuntimeError):
    """Defer the sweep rather than sending every pending batch to an unavailable provider."""


@dataclass(slots=True)
class _Checkpoint:
    stamp: str = ""
    covered: set[str] = field(default_factory=set)

    @staticmethod
    def failure_path(path: Path) -> Path:
        return path.with_suffix(".fails")

    @classmethod
    def read_failures(cls, path: Path) -> dict[str, int]:
        """Persisted failure counts per batch fingerprint, surviving sweep restarts."""
        try:
            with secure_open_owner_only_binary(cls.failure_path(path)) as stream:
                raw = json.load(stream)
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.ENOTDIR):
                raise
            return {}
        if not isinstance(raw, dict):
            raise ValueError("Invalid dreaming failure journal.")
        return {
            key: count
            for key, count in raw.items()
            if isinstance(key, str) and len(key) == 64 and type(count) is int and count > 0
        }

    def failed(self, path: Path, batch: tuple[Evidence, ...], limit: int = QUARANTINE_FAILURES) -> bool:
        """Record one failure of this exact batch; True once the batch is quarantined."""
        fingerprint = digest(*(row.key for row in batch))
        failures = self.read_failures(path)
        count = failures.get(fingerprint, 0) + 1
        if count >= limit:
            # Quarantine = acknowledging the batch, which pending() then skips for good.
            failures.pop(fingerprint, None)
        else:
            failures[fingerprint] = count
        atomic_write_owner_only_text(self.failure_path(path), json.dumps(failures))
        return count >= limit

    @classmethod
    def read(cls, path: Path) -> _Checkpoint:
        try:
            with secure_open_owner_only_binary(path) as stream:
                raw = json.load(stream)
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ENOTDIR):
                raw = {"version": 1, "stamp": "", "covered": []}
            else:
                raise
        if not isinstance(raw, dict) or raw.get("version") != 1:
            raise ValueError("Invalid dreaming checkpoint.")
        covered, stamp = raw.get("covered"), raw.get("stamp")
        if (
            not isinstance(stamp, str)
            or not isinstance(covered, list)
            or not all(isinstance(key, str) and len(key) == 64 for key in covered)
        ):
            raise ValueError("Invalid coverage fingerprints.")
        seen = set(covered)
        try:
            with secure_open_owner_only_binary(path.with_suffix(".pending")) as stream:
                for line in stream:
                    if line.endswith(b"\n"):
                        if len(line) != 65:
                            raise ValueError("Invalid dreaming journal.")
                        seen.add(line[:-1].decode("ascii"))
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.ENOTDIR):
                raise
        return cls(stamp, seen)

    def acknowledge(self, path: Path, batch: tuple[Evidence, ...]) -> None:
        keys = [row.key for row in batch]
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = secure_open_owner_only_append(path.with_suffix(".pending"))
        with os.fdopen(handle.fd, "r+b") as stream:
            size = stream.seek(0, os.SEEK_END)
            # Records are fixed-width ASCII. Discard only the torn tail from a crash.
            if size % 65:
                stream.truncate(size - size % 65)
            stream.write("".join(key + "\n" for key in keys).encode("ascii"))
            stream.flush()
            os.fsync(stream.fileno())
        if handle.created:
            fsync_directory(path.parent)
        self.covered.update(keys)
        # A completed analysis clears any earlier failure count for this batch.
        failures = self.read_failures(path)
        fingerprint = digest(*keys)
        if fingerprint in failures:
            failures.pop(fingerprint)
            atomic_write_owner_only_text(self.failure_path(path), json.dumps(failures))

    def pending(self, rows: list[Evidence]) -> list[Evidence]:
        return [row for row in rows if row.key not in self.covered]

    def finish(self, path: Path, stamp: str, rows: list[Evidence]) -> None:
        atomic_write_owner_only_text(
            path, json.dumps({"version": 1, "stamp": stamp, "covered": sorted({row.key for row in rows})})
        )
        secure_unlink_owner_verified(path.with_suffix(".pending"))
        secure_unlink_owner_verified(self.failure_path(path))


async def _finish_thread[T](fn: Callable[..., T], *args: object) -> T:
    """Keep a cancelled writer or lock acquisition inside its owning sweep."""
    future = asyncio.get_running_loop().run_in_executor(None, partial(fn, *args))
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        with suppress(Exception, asyncio.CancelledError):
            await finish_close(future)
        raise


def _session_stamp(sessions: StateStore, meta: ChatSessionMeta) -> str:
    directory = sessions.session_dir(meta.session_id)
    parts = [meta.session_id, meta.updated_at.isoformat(), str(meta.message_count), meta.primary_cwd]
    for path in (
        directory / SESSION_FILE_NAME,
        directory / SESSION_RECOVERY_FILE_NAME,
        sessions.sessions_root / (meta.session_id + ".json"),
    ):
        try:
            stat = path.stat()
        except FileNotFoundError:
            parts.append("-")
        else:
            parts.append(f"{stat.st_ino}/{stat.st_size}/{stat.st_mtime_ns}/{stat.st_ctime_ns}")
    return digest(*parts)


def last_progress(catalog: Path) -> DreamProgress:
    """Last checkpoint reported by the process that owned the sweep; contains counts only."""
    try:
        with secure_open_owner_only_binary(catalog.with_suffix(".dreaming") / "status.json") as stream:
            status = DreamProgress(**json.loads(stream.read(1024)))
        if status.phase not in ("scanning", "complete", "paused", "retry", "partial"):
            raise ValueError("Unknown phase.")
        if any(
            type(v) is not int or v < 0
            for v in (status.total, status.completed, status.batches, status.proposed, status.errors)
        ):
            raise ValueError("Invalid progress.")
        return status
    except OSError, ValueError, TypeError:
        return DreamProgress()


def next_weekly_at(catalog: Path) -> int:
    try:
        with secure_open_owner_only_binary(catalog.with_suffix(".dreaming") / "weekly.json") as stream:
            deadline = json.loads(stream.read(64))
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return 0
        raise
    if type(deadline) is not int or deadline < 0:
        raise ValueError("Invalid weekly review deadline.")
    return deadline


class DreamWorker:
    def __init__(self, store: PersonalMemoryStore, sessions: StateStore) -> None:
        self.store = store
        self.sessions = sessions
        self.directory = store.path.with_suffix(".dreaming")
        self.progress = DreamProgress()
        self._retriever = MemoryRetriever()
        self._related: RelatedChats | None = None
        self._chats: list[ChatSessionMeta] = []
        self._outcomes: dict[str, list[MemoryActivity]] = {}
        self._last_chat: tuple[str, list[Evidence]] | None = None
        self._manual = False
        self._calls = 0
        self._admitted: dict[str, int] = {}
        self._compared: dict[tuple[str, ...], bool] = {}

    def _reserve_week(self, manual: bool) -> bool:
        now = int(_wall_time())
        if not manual and next_weekly_at(self.store.path) > now:
            return False
        self.directory.mkdir(parents=True, exist_ok=True)
        atomic_write_owner_only_text(self.directory / "weekly.json", str(now + WEEKLY_INTERVAL))
        return True

    def _write_progress(self, progress: DreamProgress) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        atomic_write_owner_only_text(self.directory / "status.json", json.dumps(asdict(progress)))

    def _eligible(self, entries: tuple[PersonalMemory, ...]) -> tuple[PersonalMemory, ...]:
        catalog = {entry.id: entry for entry in entries}
        return tuple(
            entry for entry in entries if entry.state == "active" and self.store.evidence_current(entry, catalog)
        )

    async def sweep(
        self,
        analyze: Analyze,
        *,
        available: Callable[[], bool] = lambda: True,
        notify: Notify | None = None,
        manual: bool = False,
    ) -> DreamProgress:
        state = await asyncio.to_thread(self.store.load)
        if not (manual or state.dreaming) or state.mode == "off" or not available():
            self.progress = DreamProgress("paused")
            return self.progress
        # A separate advisory lock protects model work across processes. Foreground catalog writes use their own lock.
        lock = FileLock(self.store.path.with_suffix(".dream.lock"), timeout=0)
        owns_lock = False
        previous_write = 0.0

        async def report(status: DreamProgress) -> None:
            nonlocal previous_write
            now = time.monotonic()
            if status.phase != "scanning" or not previous_write or now - previous_write >= 2:
                await _finish_thread(self._write_progress, status)
                previous_write = now
                if notify:
                    await notify(status)

        try:
            try:
                await _finish_thread(lock.acquire)
                owns_lock = True
            except TimeoutError:
                self.progress = replace(await asyncio.to_thread(last_progress, self.store.path), phase="busy")
                if notify:
                    await notify(self.progress)
                return self.progress
            state = await asyncio.to_thread(self.store.load)
            if state.mode == "off" or not (manual or state.dreaming) or not available():
                return DreamProgress("paused")
            if not await _finish_thread(self._reserve_week, manual):
                self.progress = await asyncio.to_thread(last_progress, self.store.path)
                return self.progress
            self._manual, self._calls = manual, 0
            self._admitted = {}
            active = await asyncio.to_thread(self._eligible, state.entries)
            repairs = await asyncio.to_thread(self._repair_queue, state)
            versions = {e.id: e.revision for e in active}
            for event in state.activity:
                if (
                    event.action in ("applied", "not_applicable", "helpful")
                    and event.source
                    and event.source.item_id
                    and event.source.quote
                    and event.source.role in ("user", "tool")
                    and versions.get(event.memory_id) == event.revision
                ):
                    self._outcomes.setdefault(event.source.session_id, []).append(event)
            sessions = [
                m
                for m in await self.sessions.list_sessions(kind="chat")
                if isinstance(m, ChatSessionMeta) and not ephemeral_workspace(m.primary_cwd)
            ]
            self._chats = sessions
            ordinary = tuple(e for e in active if e.id not in repairs and not ephemeral_workspace(e.draft.workspace))
            self.progress = DreamProgress("scanning", total=len(sessions) + len(ordinary) + len(repairs))
            await report(self.progress)
            for entry, reasons in repairs.values():
                if not await self._ready(available):
                    break
                await self._repair(entry, reasons, state, ordinary, analyze, available)
                await report(self.progress)
            else:
                for source in chain(ordinary, sessions):
                    if not await self._source(source, ordinary, analyze, available, report):
                        break
            if self.progress.phase == "scanning":
                self.progress = replace(self.progress, phase="retry" if self.progress.errors else "complete")
        except _ProviderUnavailable:
            self.progress = replace(self.progress, phase="retry", errors=self.progress.errors + 1)
        except _WeeklyLimit:
            self.progress = replace(self.progress, phase="partial")
        except asyncio.CancelledError:
            self.progress = replace(self.progress, phase="paused")
            raise
        except (ValueError, OSError) as exc:
            _log.info("Background review will retry (%s)", type(exc).__name__)
            self.progress = replace(self.progress, phase="retry", errors=self.progress.errors + 1)
        finally:
            try:
                if previous_write:
                    await _finish_thread(self._write_progress, self.progress)
            finally:
                if owns_lock:
                    self._related = None
                    self._last_chat = None
                    self._chats = []
                    self._outcomes.clear()
                    self._compared.clear()
                await _finish_thread(lock.release)
        if notify:
            await notify(self.progress)
        return self.progress

    def _knowledge_rows(self, entry: PersonalMemory) -> list[Evidence]:
        ref = entry.draft.knowledge_ref
        page = knowledge.read(self.store.path, ref).partition("<!-- iCode source memories -->")[0] if ref else ""
        return list(memory_evidence(entry, page))

    @staticmethod
    def _repair_queue(state: MemorySnapshot) -> dict[str, tuple[PersonalMemory, str]]:
        entries = {e.id: e for e in state.entries}
        result = {}
        for item in OrganizeQueue(state).items():
            entry = entries[item.memory_id]
            reasons = [r.value for r in item.reasons if r != OrganizeReason.DUPLICATE]
            if (
                reasons
                and entry.state in ("active", "stale")
                and entry.draft.kind == "lesson"
                and (entry.draft.relations or entry.draft.knowledge_ref or entry.draft.file_source)
            ):
                result[entry.id] = (entry, ", ".join(reasons))
        return result

    def _reference(self, entry: PersonalMemory) -> Evidence:
        row = next(memory_evidence(entry))
        if ref := entry.draft.knowledge_ref:
            body = knowledge.section(knowledge.read(self.store.path, ref), ref.section_id)
            return replace(row, section_body=redact_evidence(body))
        return row

    def _repair_material(
        self, entry: PersonalMemory, reasons: str, state: MemorySnapshot, active: tuple[PersonalMemory, ...]
    ) -> tuple[Evidence, tuple[Evidence, ...]]:
        catalog = {e.id: e for e in state.entries}
        valid = {e.id for e in active}
        target = self._reference(entry)
        versions = {entry.id: entry.revision}
        observations = []
        observed = (
            knowledge.observed_file(entry.draft.workspace, entry.draft.file_source) if entry.draft.file_source else ""
        )
        if entry.draft.file_source and observed != entry.draft.file_source.sha256:
            observations.append(
                f"Bound file {entry.draft.file_source.path} changed or is unavailable. Its contents have not been verified. A file-bound method needs an explicitly rechecked file before it can be reissued."
            )
        extra = []
        # Include the changed ancestor of an indirect dependency; keep this diagnostic
        # neighborhood bounded independently of the library size.
        pending = list(entry.draft.relations)
        while pending and len(versions) < 13:
            link = pending.pop(0)
            if link.memory_id in versions:
                continue
            parent = catalog.get(link.memory_id)
            if parent is None:
                observations.append("Forgotten source.")
                continue
            if parent.draft.workspace not in ("", entry.draft.workspace):
                observations.append("Source outside the method's scope.")
                continue
            versions[parent.id] = parent.revision
            observations.append(
                f"{parent.draft.title[:120]}: cited v{link.revision}, now v{parent.revision} ({parent.state})."
            )
            if parent.id in valid and len(extra) < 6:
                extra.append(self._reference(parent))
            elif parent.state in ("active", "stale"):
                pending.extend(parent.draft.relations)
        alternatives = self._comparison((target,), active)
        extra.extend(row for row in alternatives if row.memory_id not in versions)
        return replace(
            target,
            review_reason=" ".join((reasons, *observations)),
            review_versions=tuple(sorted(versions.items())),
            observed_file=observed,
        ), tuple(extra)

    async def _repair(
        self,
        entry: PersonalMemory,
        reasons: str,
        state: MemorySnapshot,
        active: tuple[PersonalMemory, ...],
        analyze: Analyze,
        available: Callable[[], bool],
    ) -> None:
        try:
            target, extra = await asyncio.to_thread(self._repair_material, entry, reasons, state, active)
            reviewed_ids = {mid for mid, _ in target.review_versions}
            correction = next(
                (
                    e.source
                    for e in reversed(state.activity)
                    if e.memory_id in reviewed_ids
                    and e.action in ("incorrect", "not_applicable")
                    and e.source
                    and e.source.role == "user"
                ),
                None,
            )
            neighbor, reference = await self._other_chat((target,), entry, correction)
            extra += neighbor
            stamp = digest(
                target.key,
                target.review_reason,
                str(target.review_versions),
                target.observed_file,
                *(r.key for r in extra),
            )
            target = replace(target, review_stamp=stamp)
            path = self.directory / (digest("repair:" + entry.id) + ".json")
            checkpoint = await asyncio.to_thread(_Checkpoint.read, path)
            if checkpoint.stamp != stamp and target.key not in checkpoint.covered:
                await self._batch(
                    analyze, (target,), extra, checkpoint, path, available, [reference] if reference else []
                )
            if checkpoint.stamp != stamp:
                await _finish_thread(checkpoint.finish, path, stamp, [target])
            self.progress = replace(self.progress, completed=self.progress.completed + 1)
        except MemoryStoreError as exc:
            if exc.code == "memory_dream_disabled":
                self.progress = replace(self.progress, phase="paused")
            else:
                self.progress = replace(self.progress, errors=self.progress.errors + 1)
        except (ValueError, OSError, TimeoutError) as exc:
            _log.info("Method repair remains pending (%s)", type(exc).__name__)
            self.progress = replace(self.progress, errors=self.progress.errors + 1)

    def _comparison(self, batch: tuple[Evidence, ...], active: tuple[PersonalMemory, ...]) -> tuple[Evidence, ...]:
        workspace = batch[0].workspace
        excluded = {r.memory_id for r in batch}
        allowed = {e.id: e for e in active if e.id not in excluded and e.draft.workspace in ("", workspace)}
        if not allowed:
            return ()
        authors = {(r.session, r.item) for r in batch if r.session}
        outcomes = {mid for row in batch for mid, _ in row.outcomes}
        linked = {link.memory_id for row in batch if row.memory_draft for link in row.memory_draft.relations}
        topics = {t.casefold() for row in batch for t in row.topics}
        direct = sorted(
            (
                e
                for e in allowed.values()
                if e.id in outcomes
                or (e.source.session_id, e.source.item_id) in authors
                or e.id in linked
                or any(link.memory_id in excluded for link in e.draft.relations)
                or any(t.casefold() in topics for t in e.draft.topics)
            ),
            key=lambda e: (e.id not in outcomes, (e.source.session_id, e.source.item_id) not in authors),
        )[:2]
        query = "\n".join(" ".join((*r.topics, r.text[:350], r.text[-200:])) for r in batch)
        remaining = frozenset(allowed).difference(e.id for e in direct)
        if len(direct) < 2 and remaining:
            terms = decision_terms(query, automatic=False)
            for match in self._retriever.search(active, query, workspace, automatic=False, eligible_ids=remaining):
                entry = allowed[match.memory_id]
                draft = entry.draft
                anchors = decision_terms(" ".join((draft.title, draft.when_to_use, *draft.topics)), automatic=False)
                shared = terms & (anchors | decision_terms(draft.content, automatic=False))
                if (
                    "identity" in match.routes
                    or "title" in match.routes
                    or (shared & anchors and sum(not t.startswith("@") for t in shared) >= 2)
                ):
                    direct.append(entry)
                    if len(direct) == 2:
                        break
        return tuple(self._reference(e) for e in direct)

    async def _other_chat(
        self, batch: tuple[Evidence, ...], memory: PersonalMemory | None, correction: MemorySource | None = None
    ) -> tuple[tuple[Evidence, ...], tuple[ChatSessionMeta, str] | None]:
        if self._related is None:
            self._related = await asyncio.to_thread(RelatedChats, self._chats)
        source = correction or (memory.source if memory else None)
        origin = self._related.metas.get(source.session_id) if source and source.item_id and source.quote else None
        if origin and batch[0].workspace and workspace_key(origin.primary_cwd) != batch[0].workspace:
            origin = None
        other, terms = (origin, frozenset()) if origin else await asyncio.to_thread(self._related.find, batch)
        if other is None:
            return (), None
        stamp = await asyncio.to_thread(_session_stamp, self.sessions, other)
        if self._last_chat is None or self._last_chat[0] != stamp:
            transcript = await self.sessions.load_session_transcript(other.session_id, include_folds=True)
            if transcript is None:
                return (), None
            rows = await asyncio.to_thread(
                transcript_evidence,
                transcript,
                other.session_id,
                workspace_key(other.primary_cwd),
                title=other.display_title,
            )
            self._last_chat = stamp, rows
        if origin and memory and source:
            verified = await asyncio.to_thread(RelatedChats.original, self._last_chat[1], source, batch[0].workspace)
            matches = tuple(replace(row, source_for=memory.id) for row in verified)
        else:
            matches = await asyncio.to_thread(RelatedChats.excerpt, self._last_chat[1], batch, terms)
        return matches, (other, stamp) if matches else None

    async def _ready(self, available: Callable[[], bool]) -> bool:
        state = await asyncio.to_thread(self.store.load)
        if available() and (self._manual or state.dreaming) and state.mode != "off":
            return True
        self.progress = replace(self.progress, phase="paused")
        return False

    async def _source(
        self,
        source: PersonalMemory | ChatSessionMeta,
        active: tuple[PersonalMemory, ...],
        analyze: Analyze,
        available: Callable[[], bool],
        notify: Notify | None,
    ) -> bool:
        if not await self._ready(available):
            return False
        try:
            if isinstance(source, PersonalMemory):
                name = "memory:" + source.id
                ref = source.draft.knowledge_ref
                page_stamp = await asyncio.to_thread(knowledge.file_stamp, self.store.path, ref) if ref else ""
                stamp = digest(source.id, str(source.revision), page_stamp, METHOD_REVIEW_VERSION)
            else:
                name = "session:" + source.session_id
                chat_stamp = await asyncio.to_thread(_session_stamp, self.sessions, source)
                outcomes = self._outcomes.get(source.session_id, ())
                stamp = digest(chat_stamp, *(str(e.sequence) for e in outcomes)) if outcomes else chat_stamp
            path = self.directory / (digest(name) + ".json")
            checkpoint = await asyncio.to_thread(_Checkpoint.read, path)
            if checkpoint.stamp != stamp:
                if isinstance(source, PersonalMemory):
                    rows = await asyncio.to_thread(self._knowledge_rows, source)
                else:
                    transcript = await self.sessions.load_session_transcript(source.session_id, include_folds=True)
                    if transcript is None:
                        raise ValueError("Chat checkpoint unavailable.")
                    rows = await asyncio.to_thread(
                        transcript_evidence,
                        transcript,
                        source.session_id,
                        workspace_key(source.primary_cwd),
                        title=source.display_title,
                    )
                    # Link only a still-visible original occurrence to the exact memory version it evaluated.
                    if outcomes:
                        events_by_item: dict[tuple[str, str], list[tuple[str, str, str]]] = {}
                        for event in outcomes:
                            if origin := event.source:
                                events_by_item.setdefault((origin.item_id, origin.role), []).append(
                                    (event.memory_id, event.action, origin.quote)
                                )
                        for i, row in enumerate(rows):
                            matches = {
                                mid: action
                                for mid, action, quote in events_by_item.get((row.item, row.role), ())
                                if quote in row.text
                            }
                            if matches:
                                rows[i] = replace(row, outcomes=tuple(sorted(matches.items())))
                pending = await asyncio.to_thread(checkpoint.pending, rows)
                failed = False
                for batch in batches(pending):
                    if not await self._ready(available):
                        return False
                    try:
                        extra = await asyncio.to_thread(self._comparison, batch, active)
                        try:
                            neighbor, reference = await self._other_chat(
                                batch, source if isinstance(source, PersonalMemory) else None
                            )
                        except OSError, ValueError:
                            # A comparison is optional. Its own source pass will report the read failure.
                            neighbor, reference = (), None
                        checked = [(source, chat_stamp)] if isinstance(source, ChatSessionMeta) else []
                        if reference is not None:
                            checked.append(reference)
                        comparisons = extra + neighbor
                        if self._manual or comparisons:
                            await self._batch(analyze, batch, comparisons, checkpoint, path, available, checked)
                        else:
                            # The source remains searchable as corroboration when related new evidence arrives.
                            await _finish_thread(checkpoint.acknowledge, path, batch)
                    except MemoryStoreError as exc:
                        if exc.code == "memory_dream_disabled":
                            self.progress = replace(self.progress, phase="paused")
                            return False
                        raise
                    except ValueError, OSError, TimeoutError:
                        failed = True
                        self.progress = replace(self.progress, errors=self.progress.errors + 1)
                        if await _finish_thread(checkpoint.failed, path, batch):
                            _log.warning(
                                "A batch failed analysis %d times; its evidence is now skipped.", QUARANTINE_FAILURES
                            )
                            await _finish_thread(checkpoint.acknowledge, path, batch)
                    if notify:
                        await notify(self.progress)
                if failed:
                    return True
                await _finish_thread(checkpoint.finish, path, stamp, rows)
            self.progress = replace(self.progress, completed=self.progress.completed + 1)
        except _ProviderUnavailable, _WeeklyLimit:
            raise
        except Exception as exc:
            # A damaged source or provider failure must not prevent other sessions making progress.
            _log.info("Dreaming source remains pending (%s)", type(exc).__name__)
            self.progress = replace(self.progress, errors=self.progress.errors + 1)
        return True

    def _validate_rows(self, rows: tuple[Evidence, ...]) -> None:
        live = self.store.load()
        catalog = {e.id: e for e in live.entries}
        if not (self._manual or live.dreaming) or live.mode == "off":
            raise MemoryStoreError("Dreaming paused.", code="memory_dream_disabled")
        if any(
            (e := catalog.get(r.memory_id)) is None
            or e.revision != r.revision
            or (
                e.state not in ("active", "stale")
                if r.review_reason
                else (e.state != "active" or not self.store.evidence_current(e, catalog))
            )
            for r in rows
            if r.memory_id
        ):
            raise ValueError("Memory changed during analysis.")

    async def _batch(
        self,
        analyze: Analyze,
        batch: tuple[Evidence, ...],
        extra: tuple[Evidence, ...],
        checkpoint: _Checkpoint,
        path: Path,
        available: Callable[[], bool],
        checked: list[tuple[ChatSessionMeta, str]],
    ) -> None:
        rows = batch + extra
        await asyncio.to_thread(self._validate_rows, rows)
        for meta, stamp in checked:
            if await asyncio.to_thread(_session_stamp, self.sessions, meta) != stamp:
                raise ValueError("Chat changed before analysis.")
        if not available():
            raise MemoryStoreError("Dreaming paused.", code="memory_dream_disabled")
        # Mirrored weekly comparisons of the exact same evidence add no new joint observation.
        pair = tuple(sorted(digest(r.session, r.key, r.section_body) for r in rows)) if extra and len(rows) == 2 else ()
        if not self._manual and pair and pair in self._compared:
            if not self._compared[pair]:
                raise ValueError("This comparison already needs a retry.")
            await _finish_thread(checkpoint.acknowledge, path, batch)
            return
        if self._calls >= (MANUAL_BATCH_LIMIT if self._manual else WEEKLY_BATCH_LIMIT):
            # A manual sweep is bounded too; the next run resumes from unacknowledged batches.
            raise _WeeklyLimit
        if self.progress.proposed >= SWEEP_PROPOSAL_LIMIT:
            raise _WeeklyLimit
        budget = min(
            SOURCE_PROPOSAL_LIMIT - self._admitted.get(path.name, 0),
            SWEEP_PROPOSAL_LIMIT - self.progress.proposed,
        )
        if budget <= 0:
            # This source already contributed its share; keep the evidence as covered
            # instead of paying the provider for candidates that would be dropped.
            _log.info("A source reached its proposal limit; later batches stay covered without analysis.")
            await _finish_thread(checkpoint.acknowledge, path, batch)
            return
        self._calls += 1
        if not self._manual and pair:
            self._compared[pair] = False
        try:
            raw = await analyze(rows, len(batch))
        except DreamInputTooLarge:
            self._calls -= 1  # Context sizing failed before the provider request.
            if batch[0].review_reason:
                raise ValueError("The model context cannot fit the repair and its evidence.") from None
            if extra and (len(extra) > 1 or self._manual):
                await self._batch(analyze, batch, extra[:-1], checkpoint, path, available, checked)
                return
            if len(batch) == 1:
                row = batch[0]
                if len(row.text) <= 64:
                    raise
                midpoint = len(row.text) // 2
                parts = ((row.slice(0, midpoint),), (row.slice(midpoint, len(row.text)),))
            else:
                middle = len(batch) // 2
                parts = (batch[:middle], batch[middle:])
            for part in parts:
                if not await self._ready(available):
                    raise MemoryStoreError("Dreaming paused.", code="memory_dream_disabled") from None
                remaining = tuple(row for row in part if row.key not in checkpoint.covered)
                if remaining:
                    await self._batch(analyze, remaining, extra, checkpoint, path, available, checked)
            if len(batch) == 1:
                await _finish_thread(checkpoint.acknowledge, path, batch)
            if pair and not self._manual:
                self._compared[pair] = True
            return
        except Exception as exc:
            raise _ProviderUnavailable from exc
        if not await self._ready(lambda: True):
            raise MemoryStoreError("Dreaming paused.", code="memory_dream_disabled")
        for meta, stamp in checked:
            if await asyncio.to_thread(_session_stamp, self.sessions, meta) != stamp:
                raise ValueError("Chat changed during analysis.")
        added = await _finish_thread(partial(admit, budget=budget), self.store, raw, rows, len(batch), self._manual)
        self._admitted[path.name] = self._admitted.get(path.name, 0) + added
        await _finish_thread(checkpoint.acknowledge, path, batch)
        if pair and not self._manual:
            self._compared[pair] = True
        self.progress = replace(
            self.progress, batches=self.progress.batches + 1, proposed=self.progress.proposed + added
        )
