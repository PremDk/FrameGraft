"""Small integrity fixtures; corruption is confined to temporary synthetic stores."""
import asyncio
import hashlib
import json
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from framegraft.cas import CAS
from framegraft.cli import app
from framegraft.config import MediaProfile, Settings
from framegraft.models import FrameGraftError
from framegraft.vcs import FrameGraft

requires_media = pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
                                    reason="FFmpeg and ffprobe required")


def snapshot(graph: FrameGraft) -> tuple[list[str], dict[str, str]]:
    with sqlite3.connect(graph.settings.database) as conn:
        database = list(conn.iterdump())
    files = {p.relative_to(graph.settings.objects).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
             for p in graph.settings.objects.rglob("*") if p.is_file()}
    return database, files


async def project(tmp: Path) -> tuple[FrameGraft, str, Path, CAS]:
    profile = MediaProfile(width=64, height=64, fps=4)
    graph = FrameGraft(Settings(tmp / "store"))
    repo = await graph.init_repo("source", profile)
    media = tmp / "source.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=blue:s=64x64:r=4:d=0.5",
                    "-f", "lavfi", "-i", "sine=f=440:r=48000:d=0.5", "-c:v", "ffv1",
                    "-c:a", "pcm_s16le", str(media)], check=True)
    frames = await graph.ingest_clip(repo, str(media))
    assert len(frames) == 2 and frames[0].frame_hash == frames[1].frame_hash
    await graph.commit_range_edit(repo, "main", "insert", 0, 0, frames, "source")
    return graph, repo, media, CAS(graph.settings, profile)


@requires_media
async def test_integrity_shared_objects_historical_refs_and_cli(tmp_path: Path, monkeypatch) -> None:
    graph, repo, media, cas = await project(tmp_path)
    frames = (await graph.db.resolve(repo, "main")).frames
    await graph.create_branch(repo, "other")
    # Even a frame removed from the current main remains in history.
    await graph.commit_range_edit(repo, "main", "delete", 0, 2, [], "remove")
    sibling = await graph.init_repo("sibling", cas.profile)
    sibling_frames = await graph.ingest_clip(sibling, str(media))
    assert tuple(sibling_frames) == frames
    await graph.commit_range_edit(sibling, "main", "insert", 0, 0, sibling_frames, "share")
    before = snapshot(graph)
    report = await graph.fsck(repo, deep=True)
    assert report.status == "ok" and report.deep
    assert (report.branches_checked, report.commits_checked, report.reachable_commits) == (2, 3, 3)
    assert report.unique_frames == 1 and report.verified_fingerprints == 2
    assert report.unique_audio == len({f.audio_hash for f in frames})
    assert (await graph.fsck(sibling)).status == "ok"
    assert snapshot(graph) == before
    # A valid checksum remains even if content is reused under a different repository.
    digest = frames[0].frame_hash
    with sqlite3.connect(graph.settings.database) as conn:
        conn.execute("DELETE FROM frame_metadata WHERE repo_id=? AND frame_hash=?", (repo, digest))
    assert (await graph.fsck(sibling)).status == "ok"
    scoped = await graph.fsck(repo)
    assert scoped.status == "corrupt" and scoped.issue_counts == {"unregistered_frame": 1}
    # Flip a payload byte without changing TS length or packet sync.
    ts = cas.path("frames", digest)
    data = bytearray(ts.read_bytes())
    data[100] ^= 1
    ts.write_bytes(data)
    cas.path("thumbs", digest).unlink()
    audio_digest = frames[0].audio_hash
    assert audio_digest
    wav = cas.path("audio", audio_digest)
    data = bytearray(wav.read_bytes())
    data[-1] ^= 1
    wav.write_bytes(data)
    before = snapshot(graph)
    corrupt = await graph.fsck(repo)
    assert corrupt.status == "corrupt"
    assert corrupt.issue_counts == {"invalid_media": 1, "missing_object": 1,
        "stored_hash_mismatch": 1, "unregistered_frame": 1}
    assert snapshot(graph) == before
    monkeypatch.setenv("FRAMEGRAFT_HOME", str(graph.settings.root))
    result = await asyncio.to_thread(CliRunner().invoke, app, ["fsck", repo])
    assert result.exit_code == 1
    assert json.loads(result.stdout)["status"] == "corrupt"


@requires_media
async def test_legacy_not_silently_blessed_and_additive_migration(tmp_path: Path, monkeypatch) -> None:
    graph, repo, media, cas = await project(tmp_path)
    # Emulate a pre-fingerprint DB/schema; the exact same media bytes remain present.
    with sqlite3.connect(graph.settings.database) as conn:
        conn.execute("DROP TABLE object_fingerprints")
    before = snapshot(graph)
    report = await graph.fsck(repo, deep=True)
    assert report.status == "incomplete" and report.legacy_objects == 2
    assert report.issue_counts == {"unverified_legacy_object": 2}
    assert snapshot(graph) == before
    await graph.ingest_clip(repo, str(media))
    assert (await graph.fsck(repo)).legacy_objects == 2
    monkeypatch.setenv("FRAMEGRAFT_HOME", str(graph.settings.root))
    result = await asyncio.to_thread(CliRunner().invoke, app, ["fsck", repo])
    assert result.exit_code == 2
    assert json.loads(result.stdout)["status"] == "incomplete"
    # New unique media triggers additive migration but does not backfill legacy objects.
    alternate = tmp_path / "new.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
        "color=red:s=64x64:r=4:d=0.25", "-c:v", "ffv1", str(alternate)], check=True)
    new = await graph.ingest_clip(repo, str(alternate))
    await graph.commit_range_edit(repo, "main", "insert", 2, 2, new, "new")
    report = await graph.fsck(repo)
    assert report.status == "incomplete" and report.verified_fingerprints == 2 and report.legacy_objects == 2
    # Legacy files with structural errors are corrupt even without an original fingerprint.
    old = (await graph.db.resolve(repo, "main")).frames[0]
    cas.path("frames", old.frame_hash).write_bytes(b"truncated")
    cas.path("thumbs", old.frame_hash).write_bytes(b"not a JPEG")
    report = await graph.fsck(repo)
    assert report.status == "corrupt" and report.issue_counts["invalid_media"] == 2


async def test_graph_scope_commit_hash_and_cycles(tmp_path: Path) -> None:
    graph = FrameGraft(Settings(tmp_path / "store"))
    repo = await graph.init_repo("a")
    sibling = await graph.init_repo("b")
    root = await graph.db.branch_head(repo, "main")
    other = await graph.db.branch_head(sibling, "main")
    await graph.create_branch(repo, "alternate")
    with sqlite3.connect(graph.settings.database) as conn:
        # Cross-repository branch target, parent cycle, wrong count and changed identity.
        conn.execute("UPDATE branches SET head_commit_id=? WHERE repo_id=? AND branch_name='alternate'",
                     (other, repo))
        conn.execute("UPDATE commits SET parent_commit_id=?, frame_count=42 WHERE commit_id=?", (root, root))
    before = snapshot(graph)
    report = await graph.fsck(repo)
    assert report.status == "corrupt"
    assert set(report.issue_counts) == {"invalid_branch_head", "invalid_root", "commit_cycle",
                                      "frame_count_mismatch", "commit_hash_mismatch"}
    assert (await graph.fsck(sibling)).status == "ok"
    assert snapshot(graph) == before
    with sqlite3.connect(graph.settings.database) as conn:
        conn.execute("UPDATE commits SET parent_commit_id=?, manifest_json='not-json' WHERE commit_id=?",
                     (other, root))
    report = await graph.fsck(repo)
    assert report.issue_counts["invalid_manifest"] == 1
    assert report.issue_counts["invalid_parent"] == 1


async def test_missing_database_is_not_created(tmp_path: Path) -> None:
    graph = FrameGraft(Settings(tmp_path / "missing"))
    with pytest.raises(FrameGraftError, match="database does not exist"):
        await graph.fsck("unknown")
    assert not graph.settings.root.exists()
