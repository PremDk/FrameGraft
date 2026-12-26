"""Version graph, range edits, manifest diff and conservative three-way merging."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Literal, Sequence

from . import backup, doctor, patches, restore
from .cas import CAS
from .config import MediaProfile, Settings
from .db import Commit, Database, make_commit
from .history import log_commits
from .integrity import check_integrity
from .media import MediaWorker
from .sequence import diff_frames, three_way
from .models import (BackupReport, BranchInfo, CommitInfo, ConflictError, FrameGraftError, DiffHunk, DoctorReport,
                     FrameDetail, FrameRef, GenerationMetadata, HistoryPage, IntegrityReport,
                     ManifestRange, PatchApplyResult, PatchAudioPolicy, PatchManifest, PatchValidation,
                     RepositoryInfo, RestoreResult)

EditOp = Literal["insert", "replace", "delete"]

class FrameGraft:
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or Settings.from_env()
        self.db = Database(self.settings)

    async def doctor(self, min_free_bytes: int | None = None) -> DoctorReport:
        """Inspect local installation and store without creating or modifying it."""
        return await doctor.diagnose(self.settings, min_free_bytes)

    async def initialize(self) -> None:
        await self.db.initialize()

    async def init_repo(self, name: str, profile: MediaProfile | None = None) -> str:
        await self.initialize()
        return await self.db.init_repo(name, profile or MediaProfile())

    async def list_repositories(self) -> list[RepositoryInfo]:
        """Discover video projects in this store, including on a fresh installation."""
        await self.initialize()
        return await self.db.list_repositories()

    async def list_branches(self, repo_id: str) -> list[BranchInfo]:
        return await self.db.list_branches(repo_id)

    async def fsck(self, repo_id: str, deep: bool = False) -> IntegrityReport:
        """Inspect repository history and stored media without modifying them."""
        return await check_integrity(self.settings, repo_id, deep)

    async def create_backup(self, destination: str, quiescent: bool) -> BackupReport:
        """Create a verified whole-store backup in a fresh local directory; stop writers first."""
        return await backup.create_backup(self.settings, Path(destination), quiescent)

    async def verify_backup(self, backup_path: str) -> BackupReport:
        """Read-only verification of all backup bytes, SQLite history and media."""
        return await backup.verify_backup(Path(backup_path))

    async def recover_backup(self, backup_path: str, destination: str) -> BackupReport:
        """Verify and recover into a fresh store, never overwrite an existing destination."""
        return await backup.recover_backup(self.settings, Path(backup_path), Path(destination))

    async def describe_ref(self, repo_id: str, ref: str = "main") -> CommitInfo:
        return await self.db.describe_ref(repo_id, ref)

    async def log_commits(self, repo_id: str, ref: str | None = None, limit: int = 50,
                          cursor: str | None = None) -> HistoryPage:
        """Read an anchored page of reachable commit summaries; use cursor for continuation."""
        return await log_commits(self.settings, repo_id, ref, limit, cursor)

    async def get_manifest_range(self, repo_id: str, ref: str, start_idx: int,
                                 end_idx: int) -> ManifestRange:
        """Retrieve reusable references without re-ingesting or exporting media."""
        commit = await self.db.resolve(repo_id, ref)
        if not 0 <= start_idx <= end_idx <= len(commit.frames):
            raise FrameGraftError("Manifest range is outside the timeline")
        if end_idx - start_idx > 1000:
            raise FrameGraftError("Read at most 1000 frame references per call")
        return ManifestRange(commit_id=commit.commit_id, start_idx=start_idx,
            end_idx=end_idx, total_frames=len(commit.frames),
            frames=list(commit.frames[start_idx:end_idx]))

    async def ingest_clip(self, repo_id: str, video_path: str,
                          metadata: GenerationMetadata | None = None) -> list[FrameRef]:
        profile = await self.db.profile(repo_id)
        worker = MediaWorker(self.settings, profile)
        frames, rows, fingerprints = await asyncio.to_thread(worker.ingest, Path(video_path),
                                               metadata or GenerationMetadata())
        await self.db.register_frames(repo_id, rows, fingerprints)
        return frames

    async def create_branch(self, repo_id: str, branch_name: str, from_ref: str = "main") -> str:
        return await self.db.create_branch(repo_id, branch_name, from_ref)

    async def commit_range_edit(self, repo_id: str, branch: str, op: EditOp,
                                start_idx: int, end_idx: int, frames: Sequence[FrameRef],
                                message: str, author: str = "user",
                                preserve_audio: bool = True,
                                expected_head: str | None = None) -> str:
        """Half-open ranges [start_idx,end_idx); insert requires equal bounds."""
        head = await self.db.branch_head(repo_id, branch)
        if expected_head is not None and head != expected_head:
            raise ConflictError("Branch no longer points to the reviewed commit")
        parent = await self.db.resolve(repo_id, head)
        if not 0 <= start_idx <= end_idx <= len(parent.frames):
            raise FrameGraftError("Edit range is outside the current timeline")
        if not message.strip() or not author.strip():
            raise FrameGraftError("Commit message and author are required")
        if op == "insert":
            if start_idx != end_idx or not frames:
                raise FrameGraftError("Insert needs an empty range and one or more frames")
        elif op == "delete":
            if frames or start_idx == end_idx:
                raise FrameGraftError("Delete needs a nonempty range and no frames")
        elif op == "replace":
            if not frames or start_idx == end_idx:
                raise FrameGraftError("Replace needs a nonempty range and replacement frames")
        else:
            raise FrameGraftError("Unknown edit operation")
        cas = CAS(self.settings, await self.db.profile(repo_id))
        video_hashes = {frame.frame_hash for frame in frames}
        audio_hashes = {frame.audio_hash for frame in frames if frame.audio_hash is not None}
        await self.db.require_frames_registered(repo_id, video_hashes)
        for digest in sorted(video_hashes):
            cas.require("frames", digest)
        for digest in sorted(audio_hashes):
            cas.require("audio", digest)
        replacement = list(frames)
        if preserve_audio and op == "replace" and len(replacement) == end_idx-start_idx:
            replacement = [FrameRef(frame_hash=f.frame_hash, audio_hash=f.audio_hash or old.audio_hash)
                           for f, old in zip(replacement, parent.frames[start_idx:end_idx], strict=True)]
        updated = (*parent.frames[:start_idx], *replacement, *parent.frames[end_idx:])
        if updated == parent.frames:
            return head
        commit = make_commit(repo_id, (head,), author, message, updated)
        return await self.db.advance(repo_id, branch, head, commit)

    async def restore_snapshot(self, repo_id: str, branch: str, source_commit_id: str,
                               expected_head: str, message: str, author: str = "user") -> RestoreResult:
        """Restore an exact immutable snapshot as a new commit, with a required target head."""
        return await restore.restore_snapshot(self.db, repo_id, branch, source_commit_id,
                                               expected_head, message, author)

    async def restore_range(self, repo_id: str, branch: str, source_commit_id: str,
                            source_start_idx: int, source_end_idx: int, target_start_idx: int,
                            target_end_idx: int, expected_head: str, message: str,
                            author: str = "user") -> RestoreResult:
        """Splice up to 1000 source refs into up to 1000 reviewed target frames."""
        return await restore.restore_range(self.db, repo_id, branch, source_commit_id,
            source_start_idx, source_end_idx, target_start_idx, target_end_idx, expected_head, message, author)

    async def revert_head(self, repo_id: str, branch: str, expected_head: str, message: str,
                          author: str = "user", parent_commit_id: str | None = None) -> RestoreResult:
        """Restore the reviewed head's parent snapshot; a merge requires parent selection."""
        return await restore.revert_head(self.db, repo_id, branch, expected_head,
                                         message, author, parent_commit_id)

    async def prepare_patch(self, repo_id: str, branch: str, source_commit_id: str,
                            source_start_idx: int, source_end_idx: int, target_start_idx: int,
                            target_end_idx: int, expected_head: str,
                            audio_policy: PatchAudioPolicy) -> PatchManifest:
        """Prepare a reference-only patch from reviewed immutable snapshots without applying it."""
        return await patches.prepare_patch(self.db, repo_id, branch, source_commit_id,
            source_start_idx, source_end_idx, target_start_idx, target_end_idx, expected_head, audio_policy)

    async def validate_patch(self, repo_id: str, branch: str,
                             patch: PatchManifest | dict[str, object]) -> PatchValidation:
        """Reconstruct and validate a patch against its original reviewed target without mutation."""
        return await patches.validate_patch(self.db, repo_id, branch, patch)

    async def apply_patch(self, repo_id: str, branch: str, patch: PatchManifest | dict[str, object],
                          reviewed_patch_id: str, message: str, author: str = "user") -> PatchApplyResult:
        """Apply only the explicitly reviewed patch ID with a transactional target-head guard."""
        return await patches.apply_patch(self.db, repo_id, branch, patch, reviewed_patch_id, message, author)

    async def diff_commits(self, repo_id: str, ref_a: str, ref_b: str) -> list[DiffHunk]:
        a, b = await asyncio.gather(self.db.resolve(repo_id, ref_a), self.db.resolve(repo_id, ref_b))
        return await asyncio.to_thread(diff_frames, a.frames, b.frames)

    async def inspect_frames(self, repo_id: str, ref: str, start_idx: int,
                             end_idx: int, step: int = 1) -> list[FrameDetail]:
        commit = await self.db.resolve(repo_id, ref)
        if step <= 0 or not 0 <= start_idx <= end_idx <= len(commit.frames):
            raise FrameGraftError("Invalid inspection range or step")
        indices = range(start_idx, end_idx, step)
        if len(indices) > 100:
            raise FrameGraftError("Inspect at most 100 frames per call; increase step or split the range")
        cas = CAS(self.settings, await self.db.profile(repo_id))
        results = []
        for i in indices:
            frame = commit.frames[i]
            m = await self.db.frame_metadata(repo_id, frame.frame_hash)
            results.append(FrameDetail(index=i, frame=frame, phash=m["phash"],
                thumbnail_path=str(cas.require("thumbs", frame.frame_hash)),
                metadata=GenerationMetadata.model_validate_json(m["metadata_json"]),
                qa_score=m["qa_score"], consistency_score=m["character_consistency_score"],
                flags=json.loads(m["artifact_flags_json"])))
        return results

    async def update_frame_qa(self, repo_id: str, frame_hash: str, qa_score: float,
                              consistency_score: float, flags: list[str]) -> bool:
        await self.db.update_qa(repo_id, frame_hash, qa_score, consistency_score, flags)
        return True

    async def _ancestors(self, repo_id: str, commit: Commit) -> dict[str, Commit]:
        found: dict[str, Commit] = {}
        pending = [commit.commit_id]
        while pending:
            current = pending.pop()
            if current not in found:
                found[current] = await self.db.resolve(repo_id, current)
                pending.extend(found[current].parents)
        return found

    async def merge_branch(self, repo_id: str, source_branch: str,
                           target_branch: str = "main", author: str = "user",
                           expected_source_head: str | None = None,
                           expected_target_head: str | None = None) -> str:
        source_head, target_head = await asyncio.gather(
            self.db.branch_head(repo_id, source_branch), self.db.branch_head(repo_id, target_branch))
        if expected_source_head is not None and source_head != expected_source_head:
            raise ConflictError("Source branch no longer points to the reviewed commit")
        if expected_target_head is not None and target_head != expected_target_head:
            raise ConflictError("Target branch no longer points to the reviewed commit")
        if source_head == target_head:
            return target_head
        source, target = await asyncio.gather(self.db.resolve(repo_id, source_head),
                                               self.db.resolve(repo_id, target_head))
        sa, ta = await asyncio.gather(self._ancestors(repo_id, source), self._ancestors(repo_id, target))
        if source_head in ta:
            return target_head
        if target_head in sa:
            return await self.db.fast_forward(repo_id, target_branch, target_head, source_head,
                                              source_guard=(source_branch, source_head))
        common = set(sa) & set(ta)
        bases = common - {p for c in common for p in sa[c].parents}
        if len(bases) != 1:
            raise ConflictError("Merge does not have a unique common base")
        base = sa[bases.pop()]
        merged = await asyncio.to_thread(three_way, base.frames, target.frames, source.frames)
        commit = make_commit(repo_id, (target_head, source_head), author,
                             f"Merge {source_branch} into {target_branch}", merged)
        return await self.db.advance(repo_id, target_branch, target_head, commit,
                                     source_guard=(source_branch, source_head))

    async def export_video(self, repo_id: str, ref: str, output_path: str) -> str:
        commit = await self.db.resolve(repo_id, ref)
        worker = MediaWorker(self.settings, await self.db.profile(repo_id))
        return str(await asyncio.to_thread(worker.export, commit.frames, Path(output_path)))

    async def export_range(self, repo_id: str, ref: str, start_idx: int,
                           end_idx: int, output_path: str) -> str:
        """Export just the requested frames and aligned audio without mutating history."""
        commit = await self.db.resolve(repo_id, ref)
        if not 0 <= start_idx < end_idx <= len(commit.frames):
            raise FrameGraftError("Export range must be nonempty and inside the timeline")
        worker = MediaWorker(self.settings, await self.db.profile(repo_id))
        return str(await asyncio.to_thread(worker.export, commit.frames[start_idx:end_idx],
                                           Path(output_path)))
