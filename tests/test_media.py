import shutil
import subprocess
from pathlib import Path

import pytest

from framegraft.cas import CAS
from framegraft.config import MediaProfile, Settings
from framegraft.media import MediaWorker
from framegraft.models import ConflictError, FrameGraftError, GenerationMetadata
from framegraft.vcs import FrameGraft

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
                                reason="FFmpeg and ffprobe required")

def video(path: Path, source: str, audio: bool = False) -> None:
    command = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", source]
    if audio:
        command += ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=1",
                    "-c:a", "aac", "-shortest"]
    command += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-threads", "1", str(path)]
    subprocess.run(command, check=True)

def packets(path: Path) -> list[str]:
    # Normalize container-dependent H.264 encapsulation to Annex B to compare payloads.
    raw = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:v",
                                   "-c:v", "copy", "-bsf:v", "h264_mp4toannexb", "-f", "framehash", "-"])
    return [line.split(",")[-1].strip() for line in raw.decode().splitlines() if not line.startswith("#")]

async def test_surgical_repair_export(tmp_path: Path) -> None:
    original = tmp_path / "original.mp4"
    patch = tmp_path / "patch.mp4"
    video(original, "testsrc2=size=96x64:rate=24:duration=1", audio=True)
    video(patch, "color=red:size=96x64:rate=24:duration=0.125")
    settings = Settings(tmp_path / "store")
    profile = MediaProfile(width=96, height=64)
    graph = FrameGraft(settings)
    repo = await graph.init_repo("demo", profile)
    initial = await graph.ingest_clip(repo, str(original))
    assert len(initial) == 24 and all(f.audio_hash for f in initial)
    duplicate = await graph.ingest_clip(repo, str(original))
    assert duplicate == initial
    root = await graph.commit_range_edit(repo, "main", "insert", 0, 0, initial, "original")
    await graph.create_branch(repo, "fix")
    await graph.create_branch(repo, "independent")
    await graph.create_branch(repo, "conflict")
    replacement = await graph.ingest_clip(repo, str(patch), GenerationMetadata(prompt="red"))
    assert len(replacement) == 3 and len(set(replacement)) == 1
    repaired_id = await graph.commit_range_edit(repo, "fix", "replace", 5, 8, replacement, "fix")
    repaired = (await graph.db.resolve(repo, "fix")).frames
    assert (await graph.db.resolve(repo, "main")).commit_id == root
    assert repaired[:5] == tuple(initial[:5]) and repaired[8:] == tuple(initial[8:])
    assert [f.audio_hash for f in repaired] == [f.audio_hash for f in initial]
    diff = await graph.diff_commits(repo, "main", "fix")
    assert [(h.op, h.start_a, h.end_a) for h in diff] == [
        ("equal", 0, 5), ("replace", 5, 8), ("equal", 8, 24)]
    details = await graph.inspect_frames(repo, "fix", 5, 8)
    assert details[0].metadata.prompt == "red"
    await graph.update_frame_qa(repo, repaired[5].frame_hash, 0.94, 0.9, [])
    assert (await graph.inspect_frames(repo, "fix", 5, 6))[0].qa_score == 0.94
    assert await graph.merge_branch(repo, "fix") == repaired_id
    await graph.commit_range_edit(repo, "independent", "replace", 10, 13, replacement, "another")
    merged = await graph.merge_branch(repo, "independent")
    assert len((await graph.db.resolve(repo, merged)).parents) == 2
    await graph.commit_range_edit(repo, "conflict", "replace", 5, 8, [initial[0]] * 3, "overlap")
    with pytest.raises(ConflictError):
        await graph.merge_branch(repo, "conflict")
    assert (await graph.db.resolve(repo, "main")).commit_id == merged
    before_path, after_path = tmp_path / "before.mp4", tmp_path / "after.mp4"
    await graph.export_video(repo, root, str(before_path))
    await graph.export_video(repo, repaired_id, str(after_path))
    worker = MediaWorker(settings, profile)
    streams = worker.probe(after_path)["streams"]
    assert streams[0]["codec_name"] == "h264"
    assert int(streams[0]["nb_frames"]) == 24
    assert abs(float(streams[0]["duration"]) - 1) < 0.002
    assert streams[1]["codec_name"] == "aac"
    assert abs(float(streams[1]["duration"]) - 1) < 0.025
    before_packets, after_packets = packets(before_path), packets(after_path)
    assert len(before_packets) == len(after_packets) == 24
    assert before_packets[:5] == after_packets[:5]
    assert before_packets[8:] == after_packets[8:]
    assert before_packets[5:8] != after_packets[5:8]
    cas = CAS(settings, profile)
    for frame in set(replacement):
        stream = worker.probe(cas.require("frames", frame.frame_hash))["streams"][0]
        assert stream["codec_name"] == "h264" and stream["has_b_frames"] == 0
    # Confirm repeated input frames are stored once and profile namespaces are isolated.
    assert len(list(cas.root.glob("frames/*/*/*.ts"))) == len({f.frame_hash for f in initial + replacement})
    assert len(cas.read_audio(initial[0].audio_hash)) == profile.audio_bytes

async def test_silent_export_insert_delete(tmp_path: Path) -> None:
    clip = tmp_path / "clip.mp4"
    video(clip, "color=blue:size=64x64:rate=25:duration=0.2")
    graph = FrameGraft(Settings(tmp_path / "store"))
    repo = await graph.init_repo("silent", MediaProfile(fps=25, width=64, height=64))
    frames = await graph.ingest_clip(repo, str(clip))
    assert len(frames) == 5 and all(f.audio_hash is None for f in frames)
    await graph.commit_range_edit(repo, "main", "insert", 0, 0, frames, "initial")
    await graph.commit_range_edit(repo, "main", "delete", 1, 3, [], "cut")
    out = tmp_path / "silent.mp4"
    await graph.export_video(repo, "main", str(out))
    streams = MediaWorker(graph.settings, await graph.db.profile(repo)).probe(out)["streams"]
    assert len(streams) == 1 and int(streams[0]["nb_frames"]) == 3
