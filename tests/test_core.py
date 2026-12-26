import io
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from framegraft.cas import CAS, frame_identity, frame_previews, sha256
from framegraft.config import MediaProfile, Settings
from framegraft.db import make_commit
from framegraft.models import ConflictError, FrameGraftError, FrameRef, GenerationMetadata
from framegraft.media import _read_exact, _run_streamed
from framegraft.vcs import FrameGraft, diff_frames, three_way

def frame(i: int) -> FrameRef:
    return FrameRef(frame_hash=f"{i:064x}")

def test_cas(tmp_path: Path) -> None:
    profile = MediaProfile(width=32, height=32)
    cas = CAS(Settings(tmp_path), profile)
    pixels = bytes(profile.rgb_bytes)
    digest, phash, thumb = frame_identity(pixels, profile)
    assert digest == sha256(pixels)
    assert len(phash) == 16 and thumb.startswith(b"\xff\xd8")
    assert frame_identity(pixels, profile) == (digest, phash, thumb)
    assert frame_previews(pixels, profile) == (phash, thumb)
    with pytest.raises(FrameGraftError, match="Invalid RGB24"):
        frame_previews(pixels[:-1], profile)
    path = cas.put("thumbs", digest, thumb)
    assert cas.put("thumbs", digest, b"different") == path
    assert path.read_bytes() == thumb
    pcm = bytes(profile.audio_bytes)
    assert cas.read_audio(cas.put_audio(pcm)) == pcm
    with pytest.raises(FrameGraftError):
        cas.path("frames", "../escape")

def test_read_exact_full_partial_and_eof() -> None:
    block = b"ab" * 1024

    class FullBlock(io.BytesIO):
        def read(self, size: int = -1) -> bytes:
            return block if size == len(block) else super().read(size)

    class PartialBlock(io.BytesIO):
        def read(self, size: int = -1) -> bytes:
            return super().read(min(size, 3) if size >= 0 else 3)

    assert _read_exact(FullBlock(), len(block)) is block  # no second full-frame copy
    stream = PartialBlock(b"abcdefg")
    assert _read_exact(stream, 5) == b"abcde"
    assert _read_exact(stream, 5) == b"fg"  # caller sees truncated EOF as before
    assert _read_exact(stream, 5) == b""
    assert _read_exact(io.BytesIO(b"x"), 0) == b""


def test_profile() -> None:
    with pytest.raises(ValueError):
        MediaProfile(width=33)
    with pytest.raises(ValueError):
        MediaProfile(fps=29)
    assert MediaProfile().samples_per_frame == 2000

def test_diff_and_merge() -> None:
    base = [frame(i) for i in range(10)]
    left = base[:2] + [frame(50)] + base[3:]
    right = base[:6] + [frame(70)] + base[7:]
    hunks = diff_frames(base, left)
    assert [(h.op, h.start_a, h.end_a) for h in hunks] == [
        ("equal", 0, 2), ("replace", 2, 3), ("equal", 3, 10)]
    assert three_way(base, left, right)[2:7:4] == [frame(50), frame(70)]
    assert three_way(base, left, left) == left
    with pytest.raises(ConflictError):
        three_way(base, left, base[:2] + [frame(90)] + base[3:])
    assert three_way(base, base[:2] + [frame(50)] + base[2:], right) == [
        *base[:2], frame(50), *base[2:6], frame(70), *base[7:]]

async def test_database_branch_and_conflict(tmp_path: Path) -> None:
    graph = FrameGraft(Settings(tmp_path))
    repo = await graph.init_repo("one", MediaProfile(width=32, height=32))
    root = await graph.db.resolve(repo, "main")
    assert root.frames == ()
    assert await graph.create_branch(repo, "repair") == root.commit_id
    other = await graph.init_repo("two")
    with pytest.raises(FrameGraftError):
        await graph.db.resolve(other, root.commit_id)
    with pytest.raises(FrameGraftError):
        await graph.commit_range_edit(repo, "main", "insert", 0, 0, [frame(12)], "bad")
    first = make_commit(repo, [root.commit_id], "test", "first", [])
    second = make_commit(repo, [root.commit_id], "test", "second", [])
    await graph.db.advance(repo, "main", root.commit_id, first)
    with pytest.raises(ConflictError):
        await graph.db.advance(repo, "main", root.commit_id, second)
    assert (await graph.db.resolve(repo, "repair")).commit_id == root.commit_id
    assert (await graph.db.resolve(repo, "main")).commit_id == first.commit_id


async def test_snapshot_discovery_and_stale_guards(tmp_path: Path) -> None:
    graph = FrameGraft(Settings(tmp_path))
    assert await graph.list_repositories() == []
    repo = await graph.init_repo("project", MediaProfile(width=32, height=32))
    root = await graph.describe_ref(repo)
    assert root.frame_count == 0 and root.duration_seconds == 0
    assert [p.repo_id for p in await graph.list_repositories()] == [repo]
    await graph.create_branch(repo, "repair")
    first = make_commit(repo, [root.commit_id], "editor", "new snapshot", [frame(1)] * 2)
    await graph.db.advance(repo, "main", root.commit_id, first)
    refs = await graph.get_manifest_range(repo, "main", 0, 1)
    assert refs.commit_id == first.commit_id and refs.frames == [frame(1)] and refs.total_frames == 2
    assert (await graph.describe_ref(repo)).parents == [root.commit_id]
    assert {b.name:b.head for b in await graph.list_branches(repo)} == {
        "main": first.commit_id, "repair": root.commit_id}
    with pytest.raises(ConflictError):
        await graph.commit_range_edit(repo, "main", "delete", 0, 1, [], "stale",
                                      expected_head=root.commit_id)
    with pytest.raises(ConflictError):
        await graph.merge_branch(repo, "repair", expected_source_head=first.commit_id)
    with pytest.raises(ConflictError):
        await graph.merge_branch(repo, "repair", expected_target_head=root.commit_id)
    with pytest.raises(FrameGraftError):
        await graph.get_manifest_range(repo, "main", 1, 3)
    assert (await graph.describe_ref(repo)).commit_id == first.commit_id


def test_streamed_command_failure() -> None:
    # Child exits without consuming input; large input exercises broken-pipe handling.
    with pytest.raises(FrameGraftError, match="test encoder failure"):
        _run_streamed([sys.executable, "-c", "import sys; sys.stderr.write('test encoder failure'); sys.exit(2)"],
                      [b"x" * (1024 * 1024)])


async def test_bulk_commit_validates_repo_and_objects(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    profile = MediaProfile(width=32, height=32)
    graph = FrameGraft(Settings(tmp_path / "store"))
    repo = await graph.init_repo("bulk", profile)
    other = await graph.init_repo("other", profile)
    cas = CAS(graph.settings, profile)
    refs = [frame(i) for i in range(505)]  # crosses the bounded SQL query boundary
    rows = []
    for ref in refs:
        path = cas.put("frames", ref.frame_hash, b"metadata-only fixture")
        rows.append((ref.frame_hash, "0" * 16, str(path), str(path), GenerationMetadata()))
    await graph.db.register_frames(repo, rows)
    await graph.db.require_frames_registered(repo, [refs[0].frame_hash] * 3)
    with pytest.raises(FrameGraftError, match="Frame is not registered"):
        await graph.db.require_frames_registered(repo, [ref.frame_hash for ref in refs] + [frame(999).frame_hash])
    original = await graph.db.branch_head(repo, "main")
    other_head = await graph.db.branch_head(other, "main")
    with pytest.raises(FrameGraftError, match="Frame is not registered"):
        await graph.commit_range_edit(other, "main", "insert", 0, 0, refs, "wrong repository")
    assert await graph.db.branch_head(other, "main") == other_head
    missing_audio = FrameRef(frame_hash=refs[0].frame_hash, audio_hash=frame(999).frame_hash)
    with pytest.raises(FrameGraftError, match="Missing audio object"):
        await graph.commit_range_edit(repo, "main", "insert", 0, 0, [missing_audio], "missing audio")
    missing_video = cas.require("frames", refs[-1].frame_hash)
    missing_video.unlink()
    with pytest.raises(FrameGraftError, match="Missing frames object"):
        await graph.commit_range_edit(repo, "main", "insert", 0, 0, refs, "missing video")
    assert await graph.db.branch_head(repo, "main") == original
    cas.put("frames", refs[-1].frame_hash, b"metadata-only fixture")
    pcm_hash = cas.put_audio(bytes(profile.audio_bytes))
    timeline = refs + [FrameRef(frame_hash=refs[0].frame_hash, audio_hash=pcm_hash)] * 3
    real_connection = graph.db.connection
    connections = 0

    @asynccontextmanager
    async def counted_connection():
        nonlocal connections
        connections += 1
        async with real_connection() as conn:
            yield conn

    with monkeypatch.context() as ctx:
        ctx.setattr(graph.db, "connection", counted_connection)
        committed = await graph.commit_range_edit(repo, "main", "insert", 0, 0, timeline,
                                                  "bulk insert", expected_head=original)
    assert connections <= 5  # not one SQLite connection per frame
    assert (await graph.db.resolve(repo, committed)).frames == tuple(timeline)
