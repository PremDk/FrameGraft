"""Local backup and recovery correctness, including failure atomicity."""
import asyncio
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

import pytest
from typer.testing import CliRunner

from framegraft import backup
from framegraft.cas import CAS
from framegraft.cli import app
from framegraft.config import MediaProfile, Settings
from framegraft.db import canonical_json
from framegraft.models import BackupError
from framegraft.vcs import FrameGraft

requires_media = pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
                                    reason="FFmpeg and ffprobe required")


def _dump(db):
    with closing(sqlite3.connect(db)) as connection:
        return list(connection.iterdump())


def _files(root):
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*") if p.is_file()}


async def _empty(tmp_path):
    graph = FrameGraft(Settings(tmp_path / "source"))
    repo = await graph.init_repo("empty")
    await graph.create_branch(repo, "empty-alternate")
    return graph, repo


@requires_media
async def test_backup_whole_store_wal_shared_media_and_recovered_export(tmp_path):
    profile = MediaProfile(width=64, height=64, fps=4)
    graph = FrameGraft(Settings(tmp_path / "store"))
    repo = await graph.init_repo("original", profile)
    clip = tmp_path / "input.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                    "testsrc2=s=64x64:r=4:d=0.5", "-f", "lavfi", "-i",
                    "sine=f=440:r=48000:d=0.5", "-c:v", "ffv1", "-c:a", "pcm_s16le", str(clip)], check=True)
    # Keep the WAL open to prove committed pages are included (no active writer).
    with closing(sqlite3.connect(graph.settings.database)) as wal:
        wal.execute("PRAGMA wal_autocheckpoint=0")
        frames = await graph.ingest_clip(repo, str(clip))
        base = await graph.commit_range_edit(repo, "main", "insert", 0, 0, frames, "source")
        await graph.create_branch(repo, "approved", base)
        deleted = await graph.commit_range_edit(repo, "main", "delete", 0, len(frames), [], "remove")
        sibling = await graph.init_repo("shared", profile)
        refs = await graph.ingest_clip(sibling, str(clip))
        assert refs == frames
        shared = await graph.commit_range_edit(sibling, "main", "insert", 0, 0, refs, "reuse")
        # Preserve uncommitted registrations and unreferenced audio/media.
        alt = tmp_path / "alt.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:s=64x64:r=4:d=0.25",
                        "-c:v", "libx264", "-threads", "1", str(alt)], check=True)
        orphan = (await graph.ingest_clip(repo, str(alt)))[0]
        orphan_audio = CAS(graph.settings, profile).put_audio(bytes(profile.audio_bytes))
        empty = await graph.init_repo("empty", profile)
        wal.execute("UPDATE repositories SET name='empty-wal' WHERE repo_id=?", (empty,))
        wal.commit()
        assert Path(str(graph.settings.database)+"-wal").stat().st_size > 0
        before, objects = _dump(graph.settings.database), _files(graph.settings.objects)
        # User files alongside DB are not part of the backup.
        (graph.settings.root / "private.txt").write_text("not store payload")
        package = tmp_path / "backup"
        created = await graph.create_backup(str(package), True)
        assert created.status == "ok" and created.repositories == 3 and created.commits == 6
        assert created.branches == 4 and created.media_objects == len(objects)
        assert _dump(graph.settings.database) == before and _files(graph.settings.objects) == objects
        assert not (package / "private.txt").exists()
    assert _files(package / "objects") == objects
    assert not (package / "framegraft.sqlite3-wal").exists()
    archived = _files(package)
    verified = await graph.verify_backup(str(package))
    destination = tmp_path / "recovered"
    recovered = await graph.recover_backup(str(package), str(destination))
    assert verified.backup_id == recovered.backup_id == created.backup_id
    assert _files(package) == archived and _files(destination / "objects") == objects
    assert _dump(destination / "framegraft.sqlite3") == before
    new = FrameGraft(Settings(destination))
    assert (await new.db.resolve(repo, base)).frames == tuple(frames)
    assert await new.db.branch_head(repo, "main") == deleted
    assert await new.db.branch_head(repo, "approved") == base
    assert await new.db.branch_head(sibling, "main") == shared
    assert {r.name for r in await new.list_repositories()} == {"original", "shared", "empty-wal"}
    assert (await new.db.frame_metadata(repo, orphan.frame_hash))["frame_hash"] == orphan.frame_hash
    assert CAS(new.settings, profile).require("audio", orphan_audio).is_file()
    assert (await new.fsck(repo)).status == "ok"
    original, restored = tmp_path / "original.mp4", tmp_path / "restored.mp4"
    await graph.export_video(repo, base, str(original))
    await new.export_video(repo, base, str(restored))
    assert original.read_bytes() == restored.read_bytes()
    # The recovered store is usable and independent; edits do not change backup/source.
    await new.create_branch(repo, "recovered-only", base)
    assert _files(package) == archived and _dump(graph.settings.database) == before
    # Removing a payload or re-sealing corrupt encoded bytes must still fail.
    manifest_path = package / "backup-manifest.json"
    manifest_raw = manifest_path.read_bytes()
    manifest = json.loads(manifest_raw)
    entry = next(f for f in manifest["files"] if "/frames/" in f["path"])
    video = package / entry["path"]
    video_bytes = video.read_bytes()
    video.unlink()
    with pytest.raises(BackupError, match="backup_checksum_mismatch"):
        await graph.verify_backup(str(package))
    corrupt = bytearray(video_bytes)
    corrupt[-1] ^= 1
    video.write_bytes(corrupt)
    entry["sha256"] = hashlib.sha256(corrupt).hexdigest()
    manifest.pop("backup_id")
    manifest["backup_id"] = hashlib.sha256(canonical_json(manifest).encode()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(BackupError, match="backup_invalid_store"):
        await graph.recover_backup(str(package), str(tmp_path / "corrupt-recovered"))
    assert not (tmp_path / "corrupt-recovered").exists()
    video.write_bytes(video_bytes)
    manifest_path.write_bytes(manifest_raw)
    assert _files(package) == archived


async def test_backup_fresh_destination_and_cli(tmp_path, monkeypatch):
    graph, _ = await _empty(tmp_path)
    target = tmp_path / "archive"
    with pytest.raises(BackupError, match="backup_requires_quiescence"):
        await graph.create_backup(str(target), False)
    assert not target.exists()
    with pytest.raises(BackupError, match="backup_unsafe_path"):
        await graph.create_backup(str(graph.settings.root / "nested"), True)
    monkeypatch.setenv("FRAMEGRAFT_HOME", str(graph.settings.root))
    runner = CliRunner()

    async def invoke(*args):
        return await asyncio.to_thread(runner.invoke, app, list(args))

    created = await invoke("backup", str(target), "--quiescent")
    assert created.exit_code == 0, created.output
    report = json.loads(created.stdout)
    assert report["repositories"] == 1 and report["commits"] == 1 and report["media_objects"] == 0
    existing = tmp_path / "exists"
    existing.mkdir()
    marker = existing / "marker"
    marker.write_text("keep")
    for fn in (graph.create_backup,):
        with pytest.raises(BackupError, match="backup_destination_exists"):
            await fn(str(existing), True)
    with pytest.raises(BackupError, match="backup_destination_exists"):
        await graph.recover_backup(str(target), str(existing))
    assert marker.read_text() == "keep" and list(existing.iterdir()) == [marker]
    verified = await invoke("verify-backup", str(target))
    assert verified.exit_code == 0 and json.loads(verified.stdout)["backup_id"] == report["backup_id"]
    destination = tmp_path / "new"
    restored = await invoke("recover-backup", str(target), str(destination))
    assert restored.exit_code == 0 and json.loads(restored.stdout)["backup_id"] == report["backup_id"]
    assert _dump(destination / "framegraft.sqlite3") == _dump(graph.settings.database)


async def test_backup_tampering_and_path_safety(tmp_path):
    graph, _ = await _empty(tmp_path)
    package = tmp_path / "backup"
    await graph.create_backup(str(package), True)
    manifest = package / "backup-manifest.json"
    original = manifest.read_bytes()
    data = json.loads(original)
    for altered in (
        {**data, "summary": {**data["summary"], "commits": 22}},
        {**data, "schema_version": True},
    ):
        manifest.write_text(json.dumps(altered))
        with pytest.raises(BackupError, match="backup_invalid_package"):
            await graph.verify_backup(str(package))
    # A resealed traversal entry cannot be read or extracted; actual paths
    # come only from a verified canonical inventory.
    altered = {**data, "files": [{**data["files"][0], "path": "../outside.sqlite3"}]}
    altered.pop("backup_id")
    altered["backup_id"] = hashlib.sha256(canonical_json(altered).encode()).hexdigest()
    manifest.write_text(json.dumps(altered))
    destination = tmp_path / "recover"
    with pytest.raises(BackupError, match="backup_checksum_mismatch"):
        await graph.recover_backup(str(package), str(destination))
    assert not destination.exists()
    manifest.write_bytes(original)
    db = package / "framegraft.sqlite3"
    raw = db.read_bytes()
    changed = bytearray(raw)
    changed[-1] ^= 1
    db.write_bytes(changed)
    with pytest.raises(BackupError, match="backup_checksum_mismatch"):
        await graph.recover_backup(str(package), str(destination))
    assert not destination.exists()
    db.write_bytes(raw)
    (package / "extra.txt").write_text("unexpected")
    with pytest.raises(BackupError, match="backup_invalid_package"):
        await graph.verify_backup(str(package))
    (package / "extra.txt").unlink()
    # Missing payload is rejected. No destination or staging remnants.
    db.unlink()
    with pytest.raises(BackupError):
        await graph.recover_backup(str(package), str(destination))
    assert not destination.exists() and not list(tmp_path.glob(".framegraft-recover-*"))
    db.write_bytes(raw)
    if os.name != "nt":
        db.unlink()
        db.symlink_to(graph.settings.database)
        with pytest.raises(BackupError, match="backup_unsafe_path"):
            await graph.recover_backup(str(package), str(destination))
        assert not destination.exists()
        db.unlink()
        db.write_bytes(raw)
    assert (await graph.verify_backup(str(package))).status == "ok"


async def test_backup_concurrent_write_and_publish_race_cleanup(tmp_path, monkeypatch):
    graph, repo = await _empty(tmp_path)
    target = tmp_path / "backup"
    audit = backup._audit_store

    async def change_source(root, files):
        result = await audit(root, files)
        with closing(sqlite3.connect(graph.settings.database)) as conn:
            conn.execute("UPDATE repositories SET name='changed' WHERE repo_id=?", (repo,))
            conn.commit()
        return result

    monkeypatch.setattr(backup, "_audit_store", change_source)
    with pytest.raises(BackupError, match="backup_source_changed"):
        await graph.create_backup(str(target), True)
    assert not target.exists() and not list(tmp_path.glob(".framegraft-backup-*"))
    monkeypatch.setattr(backup, "_audit_store", audit)
    publish = backup._publish

    def race(stage, destination):
        destination.mkdir()  # A racing creator makes an EMPTY directory.
        publish(stage, destination)

    monkeypatch.setattr(backup, "_publish", race)
    with pytest.raises(BackupError, match="backup_destination_exists"):
        await graph.create_backup(str(target), True)
    assert target.is_dir() and not list(target.iterdir()) and not list(tmp_path.glob(".framegraft-backup-*"))


@requires_media
async def test_backup_legacy_and_missing_media(tmp_path):
    profile = MediaProfile(width=64, height=64, fps=4)
    graph = FrameGraft(Settings(tmp_path / "store"))
    repo = await graph.init_repo("legacy", profile)
    clip = tmp_path / "clip.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=blue:s=64x64:r=4:d=0.25",
                    "-c:v", "libx264", "-threads", "1", str(clip)], check=True)
    frames = await graph.ingest_clip(repo, str(clip))
    await graph.commit_range_edit(repo, "main", "insert", 0, 0, frames, "source")
    with closing(sqlite3.connect(graph.settings.database)) as conn:
        conn.execute("DROP TABLE object_fingerprints")
        conn.commit()
    package = tmp_path / "legacy-backup"
    report = await graph.create_backup(str(package), True)
    assert report.status == "incomplete" and report.legacy_objects == 2
    restored = tmp_path / "legacy-recovered"
    recovered = await graph.recover_backup(str(package), str(restored))
    assert recovered.status == "incomplete" and recovered.legacy_objects == 2
    with closing(sqlite3.connect(restored / "framegraft.sqlite3")) as conn:
        assert not conn.execute("SELECT name FROM sqlite_master WHERE name='object_fingerprints'").fetchall()
    video = CAS(graph.settings, profile).path("frames", frames[0].frame_hash)
    video.unlink()
    bad = tmp_path / "bad-backup"
    with pytest.raises(BackupError, match="backup_missing_object"):
        await graph.create_backup(str(bad), True)
    assert not bad.exists() and not list(tmp_path.glob(".framegraft-backup-*"))
