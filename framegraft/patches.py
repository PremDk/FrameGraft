"""Versioned reference-only patches, explicit review and transactional application."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from .cas import CAS
from .config import MediaProfile
from .db import Commit, Database, canonical_json, make_commit
from .models import (ConflictError, FrameGraftError, FrameRef, MAX_PATCH_RANGE, PatchApplyResult,
                     PatchAudioPolicy, PatchConflictError, PatchError, PatchManifest, PatchValidation)

MAX_PATCH_FILE_BYTES = 512 * 1024


def _require_id(value: str, name: str) -> None:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise PatchError("patch_invalid_id", f"{name} must be a full lowercase SHA-256 ID")


def _digest(payload: dict[str, object]) -> str:
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _parse(patch: PatchManifest | dict[str, object]) -> PatchManifest:
    try:
        # Revalidate instances too (model_copy/update can bypass Pydantic validation).
        data = patch.model_dump(mode="json", warnings=False) if isinstance(patch, PatchManifest) else patch
        return PatchManifest.model_validate(data)
    except (ValidationError, ValueError, TypeError) as exc:
        raise PatchError("patch_invalid_manifest", "Invalid v1 patch schema") from exc


def read_patch_file(path: Path) -> PatchManifest:
    """Decode a bounded UTF-8 patch file, rejecting duplicate JSON keys."""
    def unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate key")
            result[key] = value
        return result

    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_PATCH_FILE_BYTES + 1)
        if len(raw) > MAX_PATCH_FILE_BYTES:
            raise PatchError("patch_invalid_manifest", "Patch file exceeds 512 KiB")
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_pairs)
    except (OSError, ValueError, RecursionError) as exc:
        raise PatchError("patch_invalid_manifest", "Cannot read bounded UTF-8 patch JSON") from exc
    return _parse(data)


async def _check_head(db: Database, repo_id: str, branch: str, expected_head: str) -> None:
    if not db.settings.database.is_file():
        raise PatchError("patch_invalid_target", "FrameGraft database does not exist")
    try:
        head = await db.branch_head(repo_id, branch)
    except FrameGraftError as exc:
        raise PatchError("patch_invalid_target", str(exc)) from exc
    if head != expected_head:
        raise PatchConflictError("Target branch no longer points to the reviewed commit")


async def _resolve(db: Database, repo_id: str, commit_id: str) -> Commit:
    try:
        return await db.resolve_commit_id(repo_id, commit_id)
    except (FrameGraftError, ValueError, TypeError) as exc:
        raise PatchError("patch_invalid_commit", f"Unavailable commit in repository: {commit_id}") from exc


def _range(commit: Commit, start: int, end: int, label: str) -> tuple[FrameRef, ...]:
    if type(start) is not int or type(end) is not int or not 0 <= start <= end <= len(commit.frames):
        raise PatchError("patch_invalid_range", f"{label} range is outside its reviewed timeline")
    if end - start > MAX_PATCH_RANGE:
        raise PatchError("patch_range_limit", f"{label} range exceeds {MAX_PATCH_RANGE} frames")
    return commit.frames[start:end]


@dataclass(frozen=True, slots=True)
class _Plan:
    manifest: PatchManifest
    target: Commit
    profile: MediaProfile

    @property
    def changed(self) -> bool:
        m = self.manifest
        return self.target.frames[m.target_start_idx:m.target_end_idx] != m.frames

    def summary(self) -> PatchValidation:
        m = self.manifest
        return PatchValidation(patch_id=m.patch_id, repo_id=m.repo_id, branch=m.branch,
                               expected_head=m.expected_head, result_frame_count=m.result_frame_count,
                               fps=m.fps, changed=self.changed)


async def _plan(db: Database, repo_id: str, branch: str, source_commit_id: str,
                source_start_idx: int, source_end_idx: int, target_start_idx: int,
                target_end_idx: int, expected_head: str, audio_policy: PatchAudioPolicy) -> _Plan:
    _require_id(source_commit_id, "source_commit_id")
    _require_id(expected_head, "expected_head")
    if audio_policy not in ("source", "preserve_target"):
        raise PatchError("patch_invalid_audio_policy", "Select source or preserve_target explicitly")
    await _check_head(db, repo_id, branch, expected_head)
    source = await _resolve(db, repo_id, source_commit_id)
    target = await _resolve(db, repo_id, expected_head)
    profile = await db.profile(repo_id)
    replacement = _range(source, source_start_idx, source_end_idx, "Source")
    old = _range(target, target_start_idx, target_end_idx, "Target")
    if audio_policy == "preserve_target":
        if len(replacement) != len(old):
            raise PatchError("patch_invalid_audio_policy", "preserve_target requires equal range lengths")
        replacement = tuple(FrameRef(frame_hash=new.frame_hash, audio_hash=prev.audio_hash)
                            for new, prev in zip(replacement, old, strict=True))
    payload = dict(schema_version=1, repo_id=repo_id, branch=branch, profile_key=profile.key,
                   fps=profile.fps, source_commit_id=source_commit_id, expected_head=expected_head,
                   source_start_idx=source_start_idx, source_end_idx=source_end_idx,
                   target_start_idx=target_start_idx, target_end_idx=target_end_idx,
                   audio_policy=audio_policy, frames=[f.model_dump(mode="json") for f in replacement],
                   result_frame_count=len(target.frames)-len(old)+len(replacement))
    return _Plan(_parse({**payload, "patch_id": _digest(payload)}), target, profile)


async def _require_objects(db: Database, plan: _Plan) -> None:
    m = plan.manifest
    cas = CAS(db.settings, plan.profile)
    video = {f.frame_hash for f in m.frames}
    audio = {f.audio_hash for f in m.frames if f.audio_hash is not None}
    try:
        await db.require_frames_registered(m.repo_id, video)
        for digest in sorted(video):
            cas.require("frames", digest)
            cas.require("thumbs", digest)
        for digest in sorted(audio):
            cas.require("audio", digest)
    except FrameGraftError as exc:
        raise PatchError("patch_missing_object", str(exc)) from exc
    await _check_head(db, m.repo_id, m.branch, m.expected_head)


async def prepare_patch(db: Database, repo_id: str, branch: str, source_commit_id: str,
                        source_start_idx: int, source_end_idx: int, target_start_idx: int,
                        target_end_idx: int, expected_head: str,
                        audio_policy: PatchAudioPolicy) -> PatchManifest:
    plan = await _plan(db, repo_id, branch, source_commit_id, source_start_idx, source_end_idx,
                       target_start_idx, target_end_idx, expected_head, audio_policy)
    await _require_objects(db, plan)
    return plan.manifest


async def _validated_plan(db: Database, repo_id: str, branch: str,
                          patch: PatchManifest | dict[str, object]) -> _Plan:
    m = _parse(patch)
    if m.repo_id != repo_id or m.branch != branch:
        raise PatchError("patch_scope_mismatch", "Patch is bound to a different repository or branch")
    if _digest(m.model_dump(mode="json", exclude={"patch_id"})) != m.patch_id:
        raise PatchError("patch_checksum_mismatch", "Manifest content does not match patch_id")
    plan = await _plan(db, repo_id, branch, m.source_commit_id, m.source_start_idx, m.source_end_idx,
                       m.target_start_idx, m.target_end_idx, m.expected_head, m.audio_policy)
    if (plan.manifest.profile_key, plan.manifest.fps) != (m.profile_key, m.fps):
        raise PatchError("patch_profile_mismatch", "Patch media profile differs from target repository")
    if plan.manifest != m:
        raise PatchError("patch_manifest_mismatch", "Patch differs from the reviewed snapshots or computed duration")
    await _require_objects(db, plan)
    return plan


async def validate_patch(db: Database, repo_id: str, branch: str,
                         patch: PatchManifest | dict[str, object]) -> PatchValidation:
    return (await _validated_plan(db, repo_id, branch, patch)).summary()


async def apply_patch(db: Database, repo_id: str, branch: str,
                      patch: PatchManifest | dict[str, object], reviewed_patch_id: str,
                      message: str, author: str) -> PatchApplyResult:
    _require_id(reviewed_patch_id, "reviewed_patch_id")
    if not isinstance(message, str) or not message.strip() or not isinstance(author, str) or not author.strip():
        raise PatchError("patch_invalid_metadata", "Commit message and author are required")
    m = _parse(patch)
    if m.patch_id != reviewed_patch_id:
        raise PatchError("patch_review_mismatch", "Patch is not the explicitly reviewed patch_id")
    plan = await _validated_plan(db, repo_id, branch, m)
    summary = plan.summary()
    commit_id = m.expected_head
    if summary.changed:
        updated = (*plan.target.frames[:m.target_start_idx], *m.frames,
                   *plan.target.frames[m.target_end_idx:])
        provenance = (f"FrameGraft apply_patch: {m.patch_id}; source {m.source_commit_id} "
                      f"[{m.source_start_idx},{m.source_end_idx}) -> target "
                      f"[{m.target_start_idx},{m.target_end_idx}); audio={m.audio_policy}")
        commit = make_commit(repo_id, (m.expected_head,), author, f"{message}\n\n{provenance}", updated)
        try:
            commit_id = await db.advance(repo_id, branch, m.expected_head, commit)
        except ConflictError as exc:
            raise PatchConflictError(str(exc)) from exc
    # _require_objects rechecked head even for no-op validation/application.
    return PatchApplyResult(**summary.model_dump(), commit_id=commit_id)
