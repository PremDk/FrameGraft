"""Explicit snapshot restoration and head revert; no media writes or history rewrite."""
from __future__ import annotations

import re
from typing import Literal

from .cas import CAS
from .db import Commit, Database, make_commit
from .models import ConflictError, FrameGraftError, RestoreConflictError, RestoreError, RestoreResult

MAX_RESTORE_RANGE = 1000
Operation = Literal["restore_snapshot", "restore_range", "revert_head"]
Bounds = tuple[int, int]


def _require_id(value: str, field: str) -> None:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise RestoreError("restore_invalid_id", f"{field} must be a full lowercase commit ID")


async def _resolve(db: Database, repo_id: str, commit_id: str) -> Commit:
    _require_id(commit_id, "commit_id")
    try:
        return await db.resolve_commit_id(repo_id, commit_id)
    except (FrameGraftError, ValueError) as exc:
        raise RestoreError("restore_invalid_commit", f"Unavailable commit in repository: {commit_id}") from exc


async def _reviewed_target(db: Database, repo_id: str, branch: str, expected_head: str,
                           message: str, author: str) -> Commit:
    _require_id(expected_head, "expected_head")
    if not isinstance(message, str) or not message.strip() or not isinstance(author, str) or not author.strip():
        raise RestoreError("restore_invalid_metadata", "Commit message and author are required")
    try:
        head = await db.branch_head(repo_id, branch)
    except FrameGraftError as exc:
        raise RestoreError("restore_invalid_target", str(exc)) from exc
    if head != expected_head:
        raise RestoreConflictError("Target branch no longer points to the reviewed commit")
    return await _resolve(db, repo_id, expected_head)


def _validate_bounds(commit: Commit, bounds: Bounds, label: str) -> None:
    start, end = bounds
    if type(start) is not int or type(end) is not int or not 0 <= start <= end <= len(commit.frames):
        raise RestoreError("restore_invalid_range", f"{label} range is outside its reviewed timeline")
    if end - start > MAX_RESTORE_RANGE:
        raise RestoreError("restore_range_limit", f"{label} range exceeds {MAX_RESTORE_RANGE} frames")


async def _apply(db: Database, operation: Operation, target: Commit, branch: str,
                 source: Commit, source_bounds: Bounds, target_bounds: Bounds,
                 message: str, author: str) -> RestoreResult:
    ss, se = source_bounds
    ts, te = target_bounds
    replacement = source.frames[ss:se]
    # Validate the exact objects being introduced, even for identical/no-op restores.
    # The repository fixes the profile and the CAS paths are derived, not copied.
    video = {f.frame_hash for f in replacement}
    audio = {f.audio_hash for f in replacement if f.audio_hash is not None}
    try:
        cas = CAS(db.settings, await db.profile(target.repo_id))
        await db.require_frames_registered(target.repo_id, video)
        for digest in sorted(video):
            cas.require("frames", digest)
            cas.require("thumbs", digest)
        for digest in sorted(audio):
            cas.require("audio", digest)
    except FrameGraftError as exc:
        raise RestoreError("restore_missing_object", str(exc)) from exc

    updated = (*target.frames[:ts], *replacement, *target.frames[te:])
    changed = updated != target.frames
    commit_id = target.commit_id
    if changed:
        # Retain source provenance in the immutable message without pretending it
        # is a second merge parent or changing the version-1 commit identity.
        provenance = f"FrameGraft {operation}: source {source.commit_id} [{ss},{se}) -> target [{ts},{te})"
        commit = make_commit(target.repo_id, (target.commit_id,), author,
                             f"{message}\n\n{provenance}", updated)
        try:
            commit_id = await db.advance(target.repo_id, branch, target.commit_id, commit)
        except ConflictError as exc:
            raise RestoreConflictError(str(exc)) from exc
    elif await db.branch_head(target.repo_id, branch) != target.commit_id:
        raise RestoreConflictError("Target branch changed during restore")
    return RestoreResult(operation=operation, repo_id=target.repo_id, branch=branch,
                         source_commit_id=source.commit_id, previous_head=target.commit_id,
                         commit_id=commit_id, changed=changed, source_start_idx=ss,
                         source_end_idx=se, target_start_idx=ts, target_end_idx=te,
                         frame_count=len(updated))


async def restore_snapshot(db: Database, repo_id: str, branch: str, source_commit_id: str,
                           expected_head: str, message: str, author: str) -> RestoreResult:
    target = await _reviewed_target(db, repo_id, branch, expected_head, message, author)
    source = await _resolve(db, repo_id, source_commit_id)
    return await _apply(db, "restore_snapshot", target, branch, source,
                        (0, len(source.frames)), (0, len(target.frames)), message, author)


async def restore_range(db: Database, repo_id: str, branch: str, source_commit_id: str,
                        source_start_idx: int, source_end_idx: int, target_start_idx: int,
                        target_end_idx: int, expected_head: str, message: str,
                        author: str) -> RestoreResult:
    target = await _reviewed_target(db, repo_id, branch, expected_head, message, author)
    source = await _resolve(db, repo_id, source_commit_id)
    source_bounds = (source_start_idx, source_end_idx)
    target_bounds = (target_start_idx, target_end_idx)
    _validate_bounds(source, source_bounds, "Source")
    _validate_bounds(target, target_bounds, "Target")
    return await _apply(db, "restore_range", target, branch, source, source_bounds,
                        target_bounds, message, author)


async def revert_head(db: Database, repo_id: str, branch: str, expected_head: str,
                      message: str, author: str, parent_commit_id: str | None) -> RestoreResult:
    target = await _reviewed_target(db, repo_id, branch, expected_head, message, author)
    if parent_commit_id is not None:
        _require_id(parent_commit_id, "parent_commit_id")
    if not target.parents:
        raise RestoreError("restore_invalid_parent", "Initial commit has no parent to restore")
    if parent_commit_id is None:
        if len(target.parents) != 1:
            raise RestoreError("restore_invalid_parent", "Merge head requires an explicit parent_commit_id")
        parent_commit_id = target.parents[0]
    elif parent_commit_id not in target.parents:
        raise RestoreError("restore_invalid_parent", "Selected commit is not a direct parent of the reviewed head")
    source = await _resolve(db, repo_id, parent_commit_id)
    return await _apply(db, "revert_head", target, branch, source,
                        (0, len(source.frames)), (0, len(target.frames)), message, author)
