"""Guarded restorations preserve exact media references and append-only history."""
import asyncio
import json
import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

from framegraft.cas import CAS
from framegraft.cli import app
from framegraft.config import MediaProfile, Settings
from framegraft.db import make_commit
from framegraft.models import (ConflictError, FrameRef, GenerationMetadata, RestoreConflictError,
                             RestoreError)
from framegraft.vcs import FrameGraft


async def _fixture(tmp_path):
    graph = FrameGraft(Settings(tmp_path / "store"))
    profile = MediaProfile(width=64, height=64)
    repo = await graph.init_repo("video", profile)
    root = await graph.db.branch_head(repo, "main")
    cas = CAS(graph.settings, profile)
    rows = []
    frames = []
    # Placeholder encoded objects for metadata-only tests. Real ingestion is
    # exercised by the stdio test; restoration must never decode/re-encode.
    for i in range(1, 5):
        digest = f"{i:064x}"
        video = cas.put("frames", digest, bytes([i]))
        thumb = cas.put("thumbs", digest, bytes([i + 10]))
        rows.append((digest, "0"*16, str(video), str(thumb), GenerationMetadata()))
        audio = cas.put_audio(bytes([i])*profile.audio_bytes) if i != 2 else None
        frames.append(FrameRef(frame_hash=digest, audio_hash=audio))
    await graph.db.register_frames(repo, rows)
    await graph.create_branch(repo, "source", root)
    source = await graph.commit_range_edit(repo, "source", "insert", 0, 0, frames[:3], "source")
    # One identical visual frame has different audio in the target.
    voiced = FrameRef(frame_hash=frames[1].frame_hash, audio_hash=frames[3].audio_hash)
    target_frames = [frames[3], voiced, frames[0], frames[3]]
    target = await graph.commit_range_edit(repo, "main", "insert", 0, 0, target_frames, "target")
    return graph, repo, root, source, target, frames, target_frames, cas


def _dump(graph):
    with sqlite3.connect(graph.settings.database) as conn:
        return list(conn.iterdump())


def _objects(cas):
    return {str(p.relative_to(cas.root)): p.read_bytes() for p in cas.root.rglob("*") if p.is_file()}


async def _assert_snapshot(graph, repo, commit, expected, parents=None):
    saved = await graph.db.resolve_commit_id(repo, commit)
    assert saved.frames == tuple(expected)
    if parents is not None:
        assert saved.parents == tuple(parents)
    return saved


async def test_restore_snapshot_empty_and_noop(tmp_path: Path):
    graph, repo, root, source, target, frames, target_frames, cas = await _fixture(tmp_path)
    objects = _objects(cas)
    result = await graph.restore_snapshot(repo, "main", source, target, "Restore approved")
    assert result.model_dump() == {
        "schema_version": 1, "operation": "restore_snapshot", "repo_id": repo, "branch": "main",
        "source_commit_id": source, "previous_head": target, "commit_id": result.commit_id,
        "changed": True, "source_start_idx": 0, "source_end_idx": 3,
        "target_start_idx": 0, "target_end_idx": 4, "frame_count": 3}
    new = await _assert_snapshot(graph, repo, result.commit_id, frames[:3], [target])
    assert new.message == f"Restore approved\n\nFrameGraft restore_snapshot: source {source} [0,3) -> target [0,4)"
    before = _dump(graph)
    noop = await graph.restore_snapshot(repo, "main", source, result.commit_id, "No change")
    assert not noop.changed and noop.commit_id == result.commit_id and _dump(graph) == before
    empty = await graph.restore_snapshot(repo, "main", root, result.commit_id, "Empty timeline")
    assert empty.changed and empty.frame_count == 0
    await _assert_snapshot(graph, repo, empty.commit_id, [], [result.commit_id])
    await _assert_snapshot(graph, repo, source, frames[:3], [root])
    await _assert_snapshot(graph, repo, target, target_frames, [root])
    assert await graph.db.branch_head(repo, "source") == source
    assert await graph.db.branch_head(repo, "main") == empty.commit_id
    assert _objects(cas) == objects


async def test_restore_range_audio_insert_delete_and_noop(tmp_path: Path):
    graph, repo, root, source, target, frames, target_frames, cas = await _fixture(tmp_path)
    objects = _objects(cas)
    # Same video hash but an explicit absent source audio hash removes target audio.
    restored = await graph.restore_range(repo, "main", source, 1, 2, 1, 2, target, "Restore silence")
    expected = [target_frames[0], frames[1], *target_frames[2:]]
    assert restored.changed and restored.operation == "restore_range"
    assert restored.frame_count == len(expected)
    await _assert_snapshot(graph, repo, restored.commit_id, expected, [target])
    before = _dump(graph)
    noop = await graph.restore_range(repo, "main", source, 1, 2, 1, 2, restored.commit_id, "Identical")
    empty_noop = await graph.restore_range(repo, "main", root, 0, 0, 2, 2, restored.commit_id, "Empty")
    assert not noop.changed and not empty_noop.changed and _dump(graph) == before
    replaced = await graph.restore_range(repo, "main", source, 0, 3, 1, 2, restored.commit_id, "Longer")
    expected = [expected[0], *frames[:3], *expected[2:]]
    await _assert_snapshot(graph, repo, replaced.commit_id, expected, [restored.commit_id])
    inserted = await graph.restore_range(repo, "main", source, 0, 1, 0, 0, replaced.commit_id, "Insert")
    expected = [frames[0], *expected]
    await _assert_snapshot(graph, repo, inserted.commit_id, expected, [replaced.commit_id])
    deleted = await graph.restore_range(repo, "main", root, 0, 0, 1, 3, inserted.commit_id, "Delete")
    expected = [expected[0], *expected[3:]]
    await _assert_snapshot(graph, repo, deleted.commit_id, expected, [inserted.commit_id])
    await _assert_snapshot(graph, repo, target, target_frames, [root])
    assert _objects(cas) == objects


async def test_restore_invalid_ids_scope_ranges_and_metadata(tmp_path: Path):
    graph, repo, root, source, target, frames, _, _ = await _fixture(tmp_path)
    foreign = await graph.init_repo("foreign")
    foreign_head = await graph.db.branch_head(foreign, "main")
    before = _dump(graph)
    for alias in ("source", source[:12], source.upper(), None):
        with pytest.raises(RestoreError, match="restore_invalid_id"):
            await graph.restore_snapshot(repo, "main", alias, target, "invalid")
    for bad_id in (foreign_head, "f"*64):
        with pytest.raises(RestoreError, match="restore_invalid_commit"):
            await graph.restore_snapshot(repo, "main", bad_id, target, "invalid")
    for stale in (root, foreign_head):
        with pytest.raises(ConflictError, match="restore_stale_head"):
            await graph.restore_snapshot(repo, "main", source, stale, "stale")
    with pytest.raises(RestoreError, match="restore_invalid_id"):
        await graph.restore_snapshot(repo, "main", source, None, "required")
    with pytest.raises(RestoreError, match="restore_invalid_target"):
        await graph.restore_snapshot(repo, "unknown", source, target, "no branch")
    for message, author in ((" ", "user"), ("message", "")):
        with pytest.raises(RestoreError, match="restore_invalid_metadata"):
            await graph.restore_snapshot(repo, "main", source, target, message, author)
    for ranges in [(-1, 1, 0, 1), (2, 1, 0, 1), (0, 4, 0, 1), (0, 1, 0, 5),
                   (0, 1, 3, 2), (True, 1, 0, 1), (0, 1, 0, 1.5)]:
        with pytest.raises(RestoreError, match="restore_invalid_range"):
            await graph.restore_range(repo, "main", source, *ranges, target, "invalid")
    assert _dump(graph) == before

    large = await graph.commit_range_edit(repo, "source", "insert", 0, 0, [frames[0]]*1001, "long")
    for ranges, sid, head in [((0, 1001, 0, 0), large, target), ((0, 1, 0, 1001), source, large)]:
        branch = "main" if head == target else "source"
        with pytest.raises(RestoreError, match="restore_range_limit"):
            await graph.restore_range(repo, branch, sid, *ranges, head, "too long")
    bounded = await graph.restore_range(repo, "main", large, 0, 1000, 0, 0, target, "bounded")
    assert bounded.frame_count == 1004
    full = await graph.restore_snapshot(repo, "main", large, bounded.commit_id, "whole long snapshot")
    assert full.frame_count == 1004
    await _assert_snapshot(graph, repo, full.commit_id, [frames[0]]*1001+frames[:3])


async def test_restore_requires_registered_profile_objects(tmp_path: Path):
    graph, repo, _, source, target, frames, _, cas = await _fixture(tmp_path)
    # Absence of any copied object fails before a commit. Restore the fixture
    # after each missing-kind case; inherited, untouched refs are not audited.
    frame = frames[0]
    for kind, digest in (("frames", frame.frame_hash), ("thumbs", frame.frame_hash), ("audio", frame.audio_hash)):
        path = cas.path(kind, digest)
        data = path.read_bytes()
        path.unlink()
        before = _dump(graph)
        with pytest.raises(RestoreError, match=f"restore_missing_object: Missing {kind}"):
            await graph.restore_range(repo, "main", source, 0, 1, 0, 1, target, "missing object")
        assert _dump(graph) == before
        path.write_bytes(data)
    # Media bytes can exist in the CAS shared by projects using the same profile,
    # but the source frame must still be registered in this repository.
    other = await graph.init_repo("same-profile", cas.profile)
    video = cas.path("frames", frame.frame_hash)
    thumb = cas.path("thumbs", frame.frame_hash)
    await graph.db.register_frames(other, [(frame.frame_hash, "0"*16, str(video), str(thumb), GenerationMetadata())])
    with sqlite3.connect(graph.settings.database) as conn:
        conn.execute("DELETE FROM frame_metadata WHERE repo_id=? AND frame_hash=?", (repo, frame.frame_hash))
    before = _dump(graph)
    with pytest.raises(RestoreError, match="restore_missing_object: Frame is not registered"):
        await graph.restore_snapshot(repo, "main", source, target, "unregistered")
    assert _dump(graph) == before


async def test_restore_transaction_rejects_concurrent_target_change(tmp_path: Path, monkeypatch):
    graph, repo, _, source, target, frames, target_frames, _ = await _fixture(tmp_path)
    advance = graph.db.advance
    competing = make_commit(repo, (target,), "other", "concurrent edit", target_frames[:-1])
    attempted = []

    async def race(repo_id, branch, expected, commit, **kwargs):
        attempted.append(commit.commit_id)
        await advance(repo_id, branch, expected, competing)
        return await advance(repo_id, branch, expected, commit, **kwargs)

    monkeypatch.setattr(graph.db, "advance", race)
    with pytest.raises(RestoreConflictError, match="restore_stale_head"):
        await graph.restore_snapshot(repo, "main", source, target, "racing restore")
    assert await graph.db.branch_head(repo, "main") == competing.commit_id
    await _assert_snapshot(graph, repo, source, frames[:3])
    with sqlite3.connect(graph.settings.database) as conn:
        assert conn.execute("SELECT COUNT(*) FROM commits WHERE commit_id=?", (attempted[0],)).fetchone()[0] == 0


async def test_revert_only_reviewed_head_and_explicit_merge_parent(tmp_path: Path):
    graph, repo, root, source, target, frames, target_frames, _ = await _fixture(tmp_path)
    await graph.create_branch(repo, "empty", root)
    with pytest.raises(RestoreError, match="restore_invalid_parent"):
        await graph.revert_head(repo, "empty", root, "root")
    with pytest.raises(RestoreError, match="restore_invalid_parent"):
        await graph.revert_head(repo, "main", target, "wrong parent", parent_commit_id=source)
    merged = make_commit(repo, (target, source), "editor", "merge", [*target_frames, frames[2]])
    await graph.db.advance(repo, "main", target, merged)
    before = _dump(graph)
    for parent in (None, root):
        with pytest.raises(RestoreError, match="restore_invalid_parent"):
            await graph.revert_head(repo, "main", merged.commit_id, "select parent", parent_commit_id=parent)
    assert _dump(graph) == before
    result = await graph.revert_head(repo, "main", merged.commit_id, "Undo merge", parent_commit_id=source)
    assert result.operation == "revert_head" and result.source_commit_id == source
    await _assert_snapshot(graph, repo, result.commit_id, frames[:3], [merged.commit_id])
    # Reverting the revert brings back the exact merge snapshot, not an inverse diff.
    redo = await graph.revert_head(repo, "main", result.commit_id, "Undo revert")
    await _assert_snapshot(graph, repo, redo.commit_id, merged.frames, [result.commit_id])
    with pytest.raises(RestoreConflictError):
        await graph.revert_head(repo, "main", merged.commit_id, "old head")
    await graph.create_branch(repo, "first", merged.commit_id)
    first = await graph.revert_head(repo, "first", merged.commit_id, "Other parent", parent_commit_id=target)
    await _assert_snapshot(graph, repo, first.commit_id, target_frames, [merged.commit_id])
    assert await graph.db.branch_head(repo, "source") == source


async def test_restore_cli_requires_review_and_returns_versioned_json(tmp_path: Path, monkeypatch):
    graph, repo, root, source, target, frames, _, _ = await _fixture(tmp_path)
    monkeypatch.setenv("FRAMEGRAFT_HOME", str(graph.settings.root))
    runner = CliRunner()
    async def invoke(*args):
        return await asyncio.to_thread(runner.invoke, app, list(args))
    base = ["restore-snapshot", repo, "main", source, "restore"]
    assert (await invoke(*base)).exit_code != 0
    stale = await invoke(*base, "--expected-head", root)
    assert stale.exit_code == 1 and "restore_stale_head" in stale.stderr
    result = await invoke(*base, "--expected-head", target)
    assert result.exit_code == 0, result.output
    restored = json.loads(result.stdout)
    assert restored["schema_version"] == 1 and restored["source_commit_id"] == source
    result = await invoke("restore-range", repo, "main", root, "0", "0", "0", "1", "remove",
                          "--expected-head", restored["commit_id"])
    assert result.exit_code == 0, result.output
    deleted = json.loads(result.stdout)
    assert deleted["frame_count"] == 2
    result = await invoke("revert-head", repo, "main", "undo remove", "--expected-head", deleted["commit_id"])
    assert result.exit_code == 0, result.output
    await _assert_snapshot(graph, repo, json.loads(result.stdout)["commit_id"], frames[:3])
