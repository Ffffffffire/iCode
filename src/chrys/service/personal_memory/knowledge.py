# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Versioned, owner-only Markdown referenced by approved method entries."""

from __future__ import annotations

import hashlib
import os
import re
from functools import lru_cache
from pathlib import Path, PureWindowsPath
from typing import Any

from chrys.foundation.models.personal_memory import KnowledgePageDraft, KnowledgeSectionRef, MemoryFileSource
from chrys.foundation.platform.files import (
    atomic_write_owner_only_bytes,
    secure_open_owner_only_binary,
    secure_open_regular_binary,
    secure_unlink_owner_verified,
)

MAX_PAGE_BYTES = 16 * 1024
MAX_SECTION_CHARS = 2200
_ID = re.compile(r"[a-f0-9]{16}")
_SECTION_ID = r"[a-z0-9][a-z0-9-]{0,63}"
_ANCHOR = re.compile(rf'<a id="({_SECTION_ID})"></a>')
_HEADING = re.compile(r"(#{1,6})[ \t]+\S")
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")


def catalog_fields(items: list[tuple[str, Any]]) -> dict[str, Any]:
    """Omit optional additions from older catalog records and receipt payloads."""
    defaults = {
        "knowledge_ref": None,
        "knowledge_draft": None,
        "change": None,
        "file_source": None,
        "observed_file": "",
        "rejected_revisions": (),
        "requires_current": True,
        "dream_sources": (),
        "dreaming": False,
        "via_memory_id": "",
        "section_id": "",
        "section_delivered": False,
    }
    return {
        key: value
        for key, value in items
        if key != "section_content" and (key not in defaults or value != defaults[key])
    }


def validate_file_source(workspace: str, ref: MemoryFileSource) -> None:
    if not isinstance(ref.path, str) or not isinstance(ref.sha256, str):
        raise ValueError("A method dependency needs a relative path and file digest.")
    rel = PureWindowsPath(ref.path)
    if (
        not workspace
        or not rel.parts
        or rel.anchor
        or ".." in rel.parts
        or ":" in ref.path
        or len(ref.path) > 400
        or not re.fullmatch(r"[a-f0-9]{64}", ref.sha256)
    ):
        raise ValueError("Bind a relative configuration file inside this method's workspace.")


def bind_file(workspace: str, relative: str) -> MemoryFileSource:
    ref = MemoryFileSource(relative.replace("\\", "/"), "0" * 64)
    validate_file_source(workspace, ref)
    root = Path(workspace).resolve(strict=True)
    path = root.joinpath(ref.path)
    if path.resolve(strict=True) != path or not path.is_relative_to(root):
        raise ValueError("A method dependency must be a regular file inside the workspace.")
    # Windows path.stat() and fstat() can report different ctime semantics. Use handle
    # metadata for both the cache key and the verification after reading.
    with secure_open_regular_binary(path) as stream:
        stat = os.fstat(stream.fileno())
    signature = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    return MemoryFileSource(ref.path, _file_hash(path, signature))


@lru_cache(maxsize=128)
def _file_hash(path: Path, signature: tuple[int, int, int, int, int]) -> str:
    limit = 2 * 1024 * 1024
    if signature[2] > limit:
        raise ValueError("Bind a configuration file of at most 2 MiB.")
    with secure_open_regular_binary(path) as stream:
        payload = stream.read(limit + 1)
        stat = os.fstat(stream.fileno())
    if len(payload) != signature[2] or signature != (
        stat.st_dev,
        stat.st_ino,
        stat.st_size,
        stat.st_mtime_ns,
        stat.st_ctime_ns,
    ):
        raise ValueError("The bound file changed while it was being checked.")
    return hashlib.sha256(payload).hexdigest()


def observed_file(workspace: str, ref: MemoryFileSource) -> str:
    try:
        return bind_file(workspace, ref.path).sha256
    except OSError, ValueError, RuntimeError:
        return "unavailable"


def file_current(workspace: str, ref: MemoryFileSource) -> bool:
    return observed_file(workspace, ref) == ref.sha256


def validate_ref(ref: KnowledgeSectionRef) -> None:
    if (
        not _ID.fullmatch(ref.document_id)
        or type(ref.revision) is not int
        or ref.revision < 1
        or not re.fullmatch(_SECTION_ID, ref.section_id)
        or not re.fullmatch(r"[a-f0-9]{64}", ref.sha256)
    ):
        raise ValueError("Invalid knowledge page reference.")


def _section_lines(markdown: str, section_id: str) -> tuple[list[str], int, int]:
    if not re.fullmatch(_SECTION_ID, section_id) or len(markdown.encode("utf-8")) > MAX_PAGE_BYTES:
        raise ValueError("Knowledge pages need a valid anchor and must fit within 16 KiB.")
    lines = markdown.splitlines()
    headings: dict[int, int] = {}
    anchors: dict[str, int] = {}
    fence = ""
    for index, line in enumerate(lines):
        marker = _FENCE.fullmatch(line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
            continue
        if marker:
            fence = marker[1]
        elif anchor := _ANCHOR.fullmatch(line):
            if anchor[1] in anchors:
                raise ValueError("Use distinct knowledge section anchors.")
            anchors[anchor[1]] = index
        elif heading := _HEADING.match(line):
            headings[index] = len(heading[1])
    anchor_index = anchors.get(section_id)
    if anchor_index is None or (start := anchor_index + 1) not in headings or fence:
        raise ValueError("Place the named anchor directly above its heading and close fenced code blocks.")
    level = headings[start]
    end = min(
        [len(lines)]
        + [i for i in anchors.values() if i > start]
        + [i for i, depth in headings.items() if i > start and depth <= level]
    )
    if end == start + 1 or not any(line.strip() for line in lines[start + 1 : end]):
        raise ValueError("The knowledge section needs a body.")
    return lines, start, end


def section(markdown: str, section_id: str) -> str:
    """Read the anchored heading and its body, including nested headings."""
    lines, start, end = _section_lines(markdown, section_id)
    result = "\n".join(lines[start:end]).strip()
    if len(result) > MAX_SECTION_CHARS:
        raise ValueError(f"Keep each recalled knowledge section within {MAX_SECTION_CHARS} characters.")
    return result


def revise_section(markdown: str, section_id: str, body: str) -> str:
    """Replace only this section's body; the author keeps their anchor, title and sibling sections."""
    lines, start, end = _section_lines(markdown, section_id)
    revised = "\n".join((*lines[: start + 1], "", body.strip(), "", *lines[end:]))
    section(revised, section_id)
    return revised


def _root(catalog: Path) -> Path:
    return catalog.with_name(f"{catalog.stem}-knowledge")


def _path(catalog: Path, ref: KnowledgeSectionRef) -> Path:
    validate_ref(ref)
    return _root(catalog) / ref.document_id / f"{ref.revision}.md"


def prepare(document_id: str, revision: int, section_id: str, markdown: str) -> tuple[KnowledgeSectionRef, bytes]:
    markdown = markdown.strip() + "\n"
    section(markdown, section_id)
    payload = markdown.encode("utf-8")
    ref = KnowledgeSectionRef(document_id, revision, section_id, hashlib.sha256(payload).hexdigest())
    validate_ref(ref)
    return ref, payload


def write(catalog: Path, ref: KnowledgeSectionRef, payload: bytes) -> None:
    atomic_write_owner_only_bytes(_path(catalog, ref), payload)


def remove_version(catalog: Path, ref: KnowledgeSectionRef) -> None:
    path = _path(catalog, ref)
    try:
        path.lstat()
    except FileNotFoundError:
        return
    if not secure_unlink_owner_verified(path):
        raise OSError("A knowledge page could not be safely removed.")


def read(catalog: Path, ref: KnowledgeSectionRef) -> str:
    with secure_open_owner_only_binary(_path(catalog, ref)) as stream:
        payload = stream.read(MAX_PAGE_BYTES + 1)
    if len(payload) > MAX_PAGE_BYTES or hashlib.sha256(payload).hexdigest() != ref.sha256:
        raise ValueError("The saved knowledge page differs from the approved version.")
    return payload.decode("utf-8")


def reviewed_page(catalog: Path, ref: KnowledgeSectionRef, body: str = "") -> KnowledgePageDraft:
    markdown = read(catalog, ref).partition("<!-- iCode source memories -->")[0].rstrip()
    if body:
        markdown = revise_section(markdown, ref.section_id, body)
    return KnowledgePageDraft(markdown, ref.section_id)


def file_stamp(catalog: Path, ref: KnowledgeSectionRef) -> str:
    """Invalidate cached verification when the approved page on disk is replaced or removed."""
    try:
        stat = _path(catalog, ref).lstat()
    except FileNotFoundError:
        return "missing"
    return f"{ref.sha256}/{stat.st_ino}/{stat.st_size}/{stat.st_mtime_ns}/{stat.st_ctime_ns}"


def forget(catalog: Path, removed: set[str]) -> None:
    """Remove only managed versions, using the activity journal's forget outbox."""
    for document_id in removed:
        if not _ID.fullmatch(document_id):
            continue
        directory = _root(catalog) / document_id
        try:
            versions = tuple(directory.iterdir())
        except FileNotFoundError:
            continue
        for page in versions:
            if re.fullmatch(r"[1-9][0-9]*\.md", page.name) and not secure_unlink_owner_verified(page):
                raise OSError("A forgotten knowledge page could not be safely removed.")
