"""Provider-neutral local stdio MCP tools for editing and automation clients."""
from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path

from mcp.server.fastmcp import FastMCP
from mcp.types import ImageContent, TextContent

from .cas import CAS
from .config import MediaProfile
from .media import _run
from .models import (BackupReport, BranchInfo, CommitInfo, FrameGraftError, DiffHunk, DoctorReport, FrameRef,
                     GenerationMetadata, HistoryPage, IntegrityReport, ManifestRange, PatchApplyResult, PatchAudioPolicy,
                     PatchManifest, PatchValidation, RepositoryInfo, RestoreResult)
from .vcs import FrameGraft, EditOp

mcp = FastMCP("FrameGraft", instructions=(
    "Provider-neutral local video editing and version control; no embedded AI services. "
    "All frame ranges are zero-based and half-open. Discover repositories and describe a ref "
    "to obtain its commit ID. Create a repair branch, inspect or export a range, import a patch "
    "from any external editor, edit with expected_head, verify the diff, then explicitly merge "
    "with reviewed source and target commit IDs. Access only user-approved local paths."
))
engine = FrameGraft()

@mcp.tool()
async def doctor(min_free_bytes: int | None = None) -> DoctorReport:
    """Read-only local deployment check; warning/error are diagnostic results, not transport errors."""
    return await engine.doctor(min_free_bytes)

@mcp.tool()
async def init_repo(name: str, fps: int = 24, width: int = 1280, height: int = 720) -> str:
    """Create a repository with an empty main branch and immutable media settings."""
    return await engine.init_repo(name, MediaProfile(fps=fps, width=width, height=height))

@mcp.tool()
async def list_repositories() -> list[RepositoryInfo]:
    """List existing projects and their canonical video settings."""
    return await engine.list_repositories()

@mcp.tool()
async def list_branches(repo_id: str) -> list[BranchInfo]:
    """List branches, their current commit IDs, and frame counts."""
    return await engine.list_branches(repo_id)

@mcp.tool()
async def fsck(repo_id: str, deep: bool = False) -> IntegrityReport:
    """Read-only audit of commits and distinct media; incomplete means legacy checksums absent."""
    return await engine.fsck(repo_id, deep)

@mcp.tool()
async def create_backup(destination: str, quiescent: bool) -> BackupReport:
    """Back up the entire quiescent local store to a user-approved new directory; stop writers first."""
    return await engine.create_backup(destination, quiescent)

@mcp.tool()
async def verify_backup(backup_path: str) -> BackupReport:
    """Read-only validation of a local backup manifest, payload and history."""
    return await engine.verify_backup(backup_path)

@mcp.tool()
async def recover_backup(backup_path: str, destination: str) -> BackupReport:
    """Verify and recover a local backup into a user-approved new store; no overwrite."""
    return await engine.recover_backup(backup_path, destination)

@mcp.tool()
async def describe_ref(repo_id: str, ref: str = "main") -> CommitInfo:
    """Resolve a branch or commit to its immutable ID, parents, duration and media profile."""
    return await engine.describe_ref(repo_id, ref)

@mcp.tool()
async def log_commits(repo_id: str, ref: str | None = None, limit: int = 50,
                      cursor: str | None = None) -> HistoryPage:
    """Read up to 100 commit summaries from a pinned history; continue with next_cursor only."""
    return await engine.log_commits(repo_id, ref, limit, cursor)

@mcp.tool()
async def get_manifest_range(repo_id: str, ref: str, start_idx: int, end_idx: int) -> ManifestRange:
    """Read up to 1000 ordered frame/audio references to reuse, restore or assemble footage."""
    return await engine.get_manifest_range(repo_id, ref, start_idx, end_idx)

@mcp.tool()
async def ingest_clip(repo_id: str, video_path: str, metadata: GenerationMetadata | None = None) -> list[FrameRef]:
    """Ingest a local clip and return its ordered frame and audio hashes; no branch mutation."""
    return await engine.ingest_clip(repo_id, video_path, metadata)

@mcp.tool()
async def create_branch(repo_id: str, branch_name: str, from_ref: str = "main") -> str:
    """Create a branch referencing an existing commit without copying video data."""
    return await engine.create_branch(repo_id, branch_name, from_ref)

@mcp.tool()
async def commit_range_edit(repo_id: str, branch: str, op: EditOp, start_idx: int,
                            end_idx: int, frames: list[FrameRef], message: str,
                            author: str = "external-tool", preserve_audio: bool = True,
                            expected_head: str | None = None) -> str:
    """Edit [start_idx,end_idx); pass the reviewed commit ID to reject stale edits."""
    return await engine.commit_range_edit(repo_id, branch, op, start_idx, end_idx, frames,
                                          message, author, preserve_audio, expected_head)

@mcp.tool()
async def restore_snapshot(repo_id: str, branch: str, source_commit_id: str,
                           expected_head: str, message: str, author: str = "external-tool") -> RestoreResult:
    """Restore an exact same-repo snapshot, including audio, as a new guarded commit."""
    return await engine.restore_snapshot(repo_id, branch, source_commit_id, expected_head, message, author)

@mcp.tool()
async def restore_range(repo_id: str, branch: str, source_commit_id: str,
                        source_start_idx: int, source_end_idx: int, target_start_idx: int,
                        target_end_idx: int, expected_head: str, message: str,
                        author: str = "external-tool") -> RestoreResult:
    """Splice immutable source refs into a reviewed target range (up to 1000 frames per range)."""
    return await engine.restore_range(repo_id, branch, source_commit_id, source_start_idx,
        source_end_idx, target_start_idx, target_end_idx, expected_head, message, author)

@mcp.tool()
async def revert_head(repo_id: str, branch: str, expected_head: str, message: str,
                      parent_commit_id: str | None = None, author: str = "external-tool") -> RestoreResult:
    """Restore the reviewed current head's parent snapshot as a new commit; select a parent for merges."""
    return await engine.revert_head(repo_id, branch, expected_head, message, author, parent_commit_id)

@mcp.tool()
async def prepare_patch(repo_id: str, branch: str, source_commit_id: str,
                        source_start_idx: int, source_end_idx: int, target_start_idx: int, target_end_idx: int,
                        expected_head: str, audio_policy: PatchAudioPolicy) -> PatchManifest:
    """Prepare same-repo reference-only patch JSON from pinned snapshots; no edit is applied."""
    return await engine.prepare_patch(repo_id, branch, source_commit_id, source_start_idx,
        source_end_idx, target_start_idx, target_end_idx, expected_head, audio_policy)

@mcp.tool()
async def validate_patch(repo_id: str, branch: str, patch: PatchManifest) -> PatchValidation:
    """Validate patch checksum, exact snapshot reconstruction, media presence and current target; read-only."""
    return await engine.validate_patch(repo_id, branch, patch)

@mcp.tool()
async def apply_patch(repo_id: str, branch: str, patch: PatchManifest, reviewed_patch_id: str,
                      message: str, author: str = "external-tool") -> PatchApplyResult:
    """Apply the explicitly reviewed patch ID to the bound branch with mandatory stale-head protection."""
    return await engine.apply_patch(repo_id, branch, patch, reviewed_patch_id, message, author)

@mcp.tool()
async def diff_commits(repo_id: str, ref_a: str, ref_b: str) -> list[DiffHunk]:
    """Compare full frame/audio refs; coarse=true marks bounded sequence-diff fallback."""
    return await engine.diff_commits(repo_id, ref_a, ref_b)

@mcp.tool(structured_output=False)
async def inspect_frames(repo_id: str, ref: str, start_idx: int, end_idx: int,
                         step: int = 1, include_images: bool = True) -> list[TextContent | ImageContent]:
    """Inspect a range of frames and return metadata with native JPEG images for vision models."""
    if step <= 0 or (include_images and len(range(start_idx, end_idx, step)) > 40):
        raise FrameGraftError("Inspect at most 40 images per call with a positive step")
    results = await engine.inspect_frames(repo_id, ref, start_idx, end_idx, step)
    output: list[TextContent | ImageContent] = []
    for detail in results:
        output.append(TextContent(type="text", text=detail.model_dump_json()))
        if include_images:
            data = await asyncio.to_thread(Path(detail.thumbnail_path).read_bytes)
            output.append(ImageContent(type="image", data=base64.b64encode(data).decode(), mimeType="image/jpeg"))
    return output

@mcp.tool(structured_output=False)
async def get_anchor_frames(repo_id: str, ref: str, indices: list[int]) -> list[TextContent | ImageContent]:
    """Return up to eight full-resolution decoded anchor frames as PNG images."""
    if not 1 <= len(indices) <= 8:
        raise FrameGraftError("Request one to eight anchors")
    commit = await engine.db.resolve(repo_id, ref)
    cas = CAS(engine.settings, await engine.db.profile(repo_id))
    result: list[TextContent | ImageContent] = []
    for i in indices:
        if not 0 <= i < len(commit.frames):
            raise FrameGraftError("Anchor index outside timeline")
        frame = commit.frames[i]
        path = cas.require("frames", frame.frame_hash)
        image = await asyncio.to_thread(_run, [engine.settings.ffmpeg, "-v", "error",
            "-i", str(path), "-frames:v", "1", "-f", "image2pipe", "-c:v", "png", "-threads", "1", "pipe:1"])
        result.extend([TextContent(type="text", text=json.dumps({"index": i, "frame_hash": frame.frame_hash})),
                       ImageContent(type="image", data=base64.b64encode(image).decode(), mimeType="image/png")])
    return result

@mcp.tool()
async def update_frame_qa(repo_id: str, frame_hash: str, qa_score: float,
                          consistency_score: float, flags: list[str]) -> bool:
    """Store agent-provided quality scores, between zero and one, and artifact flags."""
    return await engine.update_frame_qa(repo_id, frame_hash, qa_score, consistency_score, flags)

@mcp.tool()
async def merge_branch(repo_id: str, source_branch: str, target_branch: str = "main",
                       expected_source_head: str | None = None,
                       expected_target_head: str | None = None) -> str:
    """Merge reviewed snapshots; optionally require exact source and target heads."""
    return await engine.merge_branch(repo_id, source_branch, target_branch, author="external-tool",
        expected_source_head=expected_source_head, expected_target_head=expected_target_head)

@mcp.tool()
async def export_video(repo_id: str, ref: str, output_path: str) -> str:
    """Export MP4 with stream-copied H.264 video, and AAC-encoded aligned audio."""
    return await engine.export_video(repo_id, ref, output_path)

@mcp.tool()
async def export_range(repo_id: str, ref: str, start_idx: int, end_idx: int, output_path: str) -> str:
    """Export part of a timeline as MP4 for any external editor without changing the commit."""
    return await engine.export_range(repo_id, ref, start_idx, end_idx, output_path)

def main() -> None:
    mcp.run(transport="stdio")

if __name__ == "__main__":
    main()
