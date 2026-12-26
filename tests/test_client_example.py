"""Exercise the shipped two-stage client as independent processes and via CLI."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
                                reason="FFmpeg and ffprobe required")

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "examples" / "mcp_reviewed_repair.py"


def run(args, env, success=True):
    result = subprocess.run([sys.executable, *map(str, args)], cwd=ROOT, env=env,
                            capture_output=True, text=True, timeout=120)
    if success:
        assert result.returncode == 0, result.stderr[-7000:]
        return json.loads(result.stdout)
    assert result.returncode != 0, result.stdout
    return result.stderr


def test_reviewed_repair_client_cross_interface(tmp_path: Path):
    # Deliberately set a different existing store. The example must not touch it.
    other = tmp_path / "existing"
    other.mkdir()
    (other / "marker.txt").write_text("untouched")
    inherited = {**os.environ, "FRAMEGRAFT_HOME": str(other)}
    workspace = tmp_path / "isolated"
    prepared = run([SCRIPT, "prepare", workspace], inherited)
    assert prepared["status"] == "awaiting_external_review"
    repo, base, source, pid = (prepared[k] for k in ("repo_id", "base", "source", "patch_id"))
    patch = json.loads((workspace / "patch.json").read_text())
    assert patch["patch_id"] == pid and patch["audio_policy"] == "preserve_target"
    assert not (workspace / "repaired.mp4").exists()
    assert (workspace / "shot-4.jpg").read_bytes().startswith(b"\xff\xd8")
    assert (workspace / "anchor-3.png").read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert all((workspace / path).is_file() for path in prepared["review_files"])

    contract = json.loads((workspace / "mcp-contract.json").read_text())
    assert contract["initialize"]["protocolVersion"]
    tools = {t["name"]: t for t in contract["tools"]}
    assert {"prepare_patch", "validate_patch", "apply_patch", "get_anchor_frames"} <= tools.keys()
    assert "reviewed_patch_id" in tools["apply_patch"]["inputSchema"]["required"]
    assert "expected_head" in tools["prepare_patch"]["inputSchema"]["required"]
    assert tools["apply_patch"]["outputSchema"]["properties"]["commit_id"]

    cli_env = {**os.environ, "FRAMEGRAFT_HOME": str(workspace / "store")}
    cli = ["-m", "framegraft.cli"]
    def cli_json(*args):
        return run([*cli, *args], cli_env)

    assert cli_json("status", repo, "--ref", "repair")["commit_id"] == base
    # Exact same preparation from a second interface and validation of MCP JSON.
    regenerated = cli_json("prepare-patch", repo, "repair", source, 0, 3, 4, 7,
                           "--expected-head", base, "--audio-policy", "preserve_target")
    assert regenerated == patch
    assert cli_json("validate-patch", repo, "repair", workspace / "patch.json")["patch_id"] == pid

    # Wrong ID, missing explicit review and non-fresh directory must not mutate.
    assert "Reviewed patch ID differs" in run([SCRIPT, "apply", workspace, "--reviewed-patch-id",
                                              "0"*64], inherited, success=False)
    assert "reviewed-patch-id" in run([SCRIPT, "apply", workspace], inherited, success=False)
    run([SCRIPT, "prepare", workspace], inherited, success=False)
    assert cli_json("status", repo, "--ref", "repair")["commit_id"] == base

    # This synthetic test explicitly elects the prepared patch, without claiming
    # human or AI visual-quality approval. The real example never chooses its own ID.
    report = run([SCRIPT, "apply", workspace, "--reviewed-patch-id", pid], inherited)
    head = report["application"]["commit_id"]
    assert head != base and report["changed_frame_indices"] == [4, 5, 6]
    assert report["changed_video_packet_indices"] == [4, 5, 6]
    assert report["unchanged_video_packets"] == 9 and report["audio_refs_preserved"]
    assert report["video_duration_seconds"] == report["audio_duration_seconds"] == 1
    assert report["branches"] == {"main": base, "alternate": source, "repair": head}
    assert (workspace / "repaired.mp4").stat().st_size > 0
    assert json.loads((workspace / "result.json").read_text()) == report
    assert cli_json("status", repo, "--ref", "repair")["commit_id"] == head
    run([SCRIPT, "apply", workspace, "--reviewed-patch-id", pid], inherited, success=False)
    assert cli_json("status", repo, "--ref", "repair")["commit_id"] == head
    assert sorted(p.name for p in other.iterdir()) == ["marker.txt"]
    assert (other / "marker.txt").read_text() == "untouched"
