import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import ImageContent

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
                                reason="FFmpeg and ffprobe required")

async def test_stdio_mcp_workflow(tmp_path: Path) -> None:
    clip = tmp_path / "clip.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                    "color=green:size=64x64:rate=24:duration=0.1", "-c:v", "libx264",
                    "-threads", "1", str(clip)], check=True)
    env = {**os.environ, "FRAMEGRAFT_HOME": str(tmp_path / "store")}
    server = StdioServerParameters(command=sys.executable, args=["-m", "framegraft.mcp_server"], env=env)
    async with stdio_client(server) as (read, write):
        async with ClientSession(read, write) as client:
            await client.initialize()
            tools = {tool.name for tool in (await client.list_tools()).tools}
            assert {"init_repo", "get_anchor_frames", "export_video", "merge_branch",
                "list_repositories", "list_branches", "describe_ref", "get_manifest_range",
                "export_range", "fsck", "doctor", "log_commits", "restore_snapshot", "restore_range", "revert_head",
                "prepare_patch", "validate_patch", "apply_patch"} <= tools
            preflight = await client.call_tool("doctor")
            assert not preflight.isError
            assert preflight.structuredContent["schema_version"] == 1
            assert preflight.structuredContent["status"] == "warning"
            assert preflight.structuredContent["store_state"] == "uninitialized"
            assert not (tmp_path / "store").exists()
            empty = await client.call_tool("list_repositories")
            assert not empty.isError and empty.structuredContent["result"] == []
            created = await client.call_tool("init_repo", {"name": "demo", "width": 64, "height": 64})
            assert not created.isError
            repo = created.structuredContent["result"]
            repositories = await client.call_tool("list_repositories")
            assert repositories.structuredContent["result"][0]["repo_id"] == repo
            status = await client.call_tool("describe_ref", {"repo_id": repo})
            assert not status.isError
            root = status.structuredContent["commit_id"]
            assert status.structuredContent["frame_count"] == 0
            ingested = await client.call_tool("ingest_clip", {"repo_id": repo, "video_path": str(clip)})
            assert not ingested.isError
            frames = ingested.structuredContent["result"]
            saved = await client.call_tool("commit_range_edit", {"repo_id": repo, "branch": "main",
                "op": "insert", "start_idx": 0, "end_idx": 0, "frames": frames, "message": "initial",
                "expected_head": root})
            assert not saved.isError
            inspection = await client.call_tool("inspect_frames",
                {"repo_id": repo, "ref": "main", "start_idx": 0, "end_idx": 1})
            assert not inspection.isError
            assert any(isinstance(c, ImageContent) and c.mimeType == "image/jpeg" for c in inspection.content)
            anchor = await client.call_tool("get_anchor_frames", {"repo_id": repo, "ref": "main", "indices": [0]})
            assert not anchor.isError
            assert any(isinstance(c, ImageContent) and c.mimeType == "image/png" for c in anchor.content)

            head = saved.structuredContent["result"]
            history = await client.call_tool("log_commits", {"repo_id": repo, "limit": 1})
            assert not history.isError
            page = history.structuredContent
            assert page["schema_version"] == 1 and page["anchor_commit_id"] == head
            assert page["commits"][0]["commit_id"] == head and page["next_cursor"]
            continuation = await client.call_tool("log_commits", {
                "repo_id": repo, "cursor": page["next_cursor"], "limit": 1})
            assert not continuation.isError
            assert continuation.structuredContent["commits"][0]["commit_id"] == root
            assert continuation.structuredContent["next_cursor"] is None
            invalid_history = await client.call_tool("log_commits", {"repo_id": repo, "cursor": "bad"})
            assert invalid_history.isError
            assert any("history_invalid_cursor" in c.text for c in invalid_history.content)
            changes = await client.call_tool("diff_commits", {"repo_id": repo, "ref_a": root, "ref_b": head})
            assert not changes.isError
            assert changes.structuredContent["result"] == [{
                "op": "insert", "start_a": 0, "end_a": 0, "start_b": 0,
                "end_b": len(frames), "coarse": False}]
            audit = await client.call_tool("fsck", {"repo_id": repo})
            assert not audit.isError
            assert audit.structuredContent["schema_version"] == 1
            assert audit.structuredContent["status"] == "ok"
            assert audit.structuredContent["verified_fingerprints"] == 2
            branches = await client.call_tool("list_branches", {"repo_id": repo})
            assert branches.structuredContent["result"][0]["head"] == head
            segment = await client.call_tool("get_manifest_range",
                {"repo_id": repo, "ref": head, "start_idx": 0, "end_idx": 1})
            assert not segment.isError
            assert segment.structuredContent["commit_id"] == head
            assert segment.structuredContent["frames"] == frames[:1]
            stale = await client.call_tool("commit_range_edit", {"repo_id": repo, "branch": "main",
                "op": "delete", "start_idx": 0, "end_idx": 1, "frames": [],
                "message": "stale request", "expected_head": root})
            assert stale.isError
            output = tmp_path / "segment.mp4"
            extracted = await client.call_tool("export_range", {"repo_id": repo, "ref": head,
                "start_idx": 0, "end_idx": 1, "output_path": str(output)})
            assert not extracted.isError and output.is_file()
            raw = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=nb_frames", "-of", "csv=p=0", str(output)])
            assert raw.decode().strip() == "1"
            after = await client.call_tool("describe_ref", {"repo_id": repo})
            assert after.structuredContent["commit_id"] == head

            restored = await client.call_tool("restore_snapshot", {"repo_id": repo, "branch": "main",
                "source_commit_id": root, "expected_head": head, "message": "restore empty"})
            assert not restored.isError
            empty = restored.structuredContent
            assert empty["schema_version"] == 1 and empty["changed"] and empty["frame_count"] == 0
            assert empty["previous_head"] == head and empty["source_commit_id"] == root
            stale_restore = await client.call_tool("restore_snapshot", {"repo_id": repo, "branch": "main",
                "source_commit_id": head, "expected_head": head, "message": "stale"})
            assert stale_restore.isError and any("restore_stale_head" in c.text for c in stale_restore.content)
            reverted = await client.call_tool("revert_head", {"repo_id": repo, "branch": "main",
                "expected_head": empty["commit_id"], "message": "restore video"})
            assert not reverted.isError and reverted.structuredContent["frame_count"] == len(frames)
            range_result = await client.call_tool("restore_range", {"repo_id": repo, "branch": "main",
                "source_commit_id": head, "source_start_idx": 0, "source_end_idx": 1,
                "target_start_idx": 0, "target_end_idx": len(frames),
                "expected_head": reverted.structuredContent["commit_id"], "message": "restore shot"})
            assert not range_result.isError and range_result.structuredContent["frame_count"] == 1
            manifest = await client.call_tool("get_manifest_range", {"repo_id": repo,
                "ref": range_result.structuredContent["commit_id"], "start_idx": 0, "end_idx": 1})
            assert not manifest.isError and manifest.structuredContent["frames"] == frames[:1]

            # Interoperable reference-only patch with real ingested objects.
            patch_target = range_result.structuredContent["commit_id"]
            prepared = await client.call_tool("prepare_patch", {"repo_id": repo, "branch": "main",
                "source_commit_id": head, "source_start_idx": 0, "source_end_idx": len(frames),
                "target_start_idx": 0, "target_end_idx": 1, "expected_head": patch_target,
                "audio_policy": "source"})
            assert not prepared.isError
            patch = prepared.structuredContent
            assert patch["schema_version"] == 1 and patch["frames"] == frames
            validated = await client.call_tool("validate_patch", {"repo_id": repo, "branch": "main", "patch": patch})
            assert not validated.isError and validated.structuredContent["changed"]
            bad = await client.call_tool("apply_patch", {"repo_id": repo, "branch": "main",
                "patch": patch, "reviewed_patch_id": "f"*64, "message": "wrong review"})
            assert bad.isError and any("patch_review_mismatch" in c.text for c in bad.content)
            applied = await client.call_tool("apply_patch", {"repo_id": repo, "branch": "main",
                "patch": patch, "reviewed_patch_id": patch["patch_id"], "message": "reviewed patch"})
            assert not applied.isError
            assert applied.structuredContent["result_frame_count"] == len(frames)
            reviewed = await client.call_tool("get_manifest_range", {"repo_id": repo,
                "ref": applied.structuredContent["commit_id"], "start_idx": 0, "end_idx": len(frames)})
            assert not reviewed.isError and reviewed.structuredContent["frames"] == frames

            # The whole-store backup has a deliberate caller quiescence assertion.
            archive = tmp_path / "archive"
            refused = await client.call_tool("create_backup", {"destination": str(archive), "quiescent": False})
            assert refused.isError and not archive.exists()
            backed_up = await client.call_tool("create_backup", {"destination": str(archive), "quiescent": True})
            assert not backed_up.isError and backed_up.structuredContent["status"] == "ok"
            checked = await client.call_tool("verify_backup", {"backup_path": str(archive)})
            assert not checked.isError
            assert checked.structuredContent["backup_id"] == backed_up.structuredContent["backup_id"]
            recovered_dir = tmp_path / "recovered"
            recovered = await client.call_tool("recover_backup", {"backup_path": str(archive),
                "destination": str(recovered_dir)})
            assert not recovered.isError and recovered.structuredContent["backup_id"] == checked.structuredContent["backup_id"]
            assert (recovered_dir / "framegraft.sqlite3").is_file()
