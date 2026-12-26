"""Adversarial metadata-only sequence and merge tests (no media re-encoding)."""
from functools import lru_cache
from itertools import product
from pathlib import Path

import pytest

from framegraft import sequence
from framegraft.config import Settings
from framegraft.db import make_commit
from framegraft.models import ConflictError, FrameRef
from framegraft.vcs import FrameGraft, diff_frames, three_way


def frame(i: int, audio: int | None = None) -> FrameRef:
    return FrameRef(frame_hash=f"{i:064x}", audio_hash=None if audio is None else f"{audio:064x}")


def timeline(*ids: int) -> list[FrameRef]:
    return [frame(i) for i in ids]


def reconstructed(a, b, hunks) -> list[FrameRef]:
    out = []
    i = j = 0
    for h in hunks:
        assert (h.start_a, h.start_b) == (i, j)
        assert i <= h.end_a <= len(a) and j <= h.end_b <= len(b)
        old, new = a[i:h.end_a], b[j:h.end_b]
        if h.op == "equal":
            assert old and old == new
            out.extend(old)
        elif h.op == "insert":
            assert not old and new
            out.extend(new)
        elif h.op == "delete":
            assert old and not new
        else:
            assert old and new and h.op == "replace"
            out.extend(new)
        i, j = h.end_a, h.end_b
    assert (i, j) == (len(a), len(b))
    return out


@lru_cache(None)
def optimal_matchings(a: tuple[int, ...], b: tuple[int, ...], i=0, j=0):
    """Independent tiny LCS oracle: enumerate all maximum ordered index matchings."""
    if i == len(a) or j == len(b):
        return frozenset({()})
    choices = set(optimal_matchings(a, b, i+1, j)) | set(optimal_matchings(a, b, i, j+1))
    if a[i] == b[j]:
        choices.update(((i, j), *rest) for rest in optimal_matchings(a, b, i+1, j+1))
    longest = max(map(len, choices))
    return frozenset(c for c in choices if len(c) == longest)


def test_exhaustive_tiny_diff_and_alignment() -> None:
    words = [p for n in range(5) for p in product(range(2), repeat=n)]
    refs = {word: timeline(*word) for word in words}
    for a in words:
        for b in words:
            left, right = refs[a], refs[b]
            hunks = diff_frames(left, right)
            assert reconstructed(left, right, hunks) == right
            assert not any(h.coarse for h in hunks)
            possible = optimal_matchings(a, b)
            distance = len(a)+len(b)-2*len(next(iter(possible)))
            assert sequence._unique_alignment(left, right, distance) == (len(possible) == 1)
            if len(a) != len(b):
                cost = sum(h.end_a-h.start_a+h.end_b-h.start_b for h in hunks if h.op != "equal")
                assert cost == distance


def test_repeat_alignment_across_trimmed_boundaries() -> None:
    base = timeline(1, 1, 2, 3, 4)
    left = timeline(1, 2, 3, 4)
    right = timeline(9, 1, 2, 3, 4)
    # Prefix trimming chooses deletion of the second 1, masking a possible
    # overlap with the replacement of the first 1.
    assert [(h.start_a, h.end_a) for h in diff_frames(base, left) if h.op == "delete"] == [(1, 2)]
    with pytest.raises(ConflictError, match="Ambiguous sequence alignment"):
        three_way(base, left, right)
    with pytest.raises(ConflictError, match="Ambiguous sequence alignment"):
        three_way(base, left, timeline(1, 1, 2, 3, 9))
    # Reordering distinct IDs can also have several optimal matchings.
    base = timeline(1, 2, 3, 4, 5, 6)
    with pytest.raises(ConflictError, match="Ambiguous sequence alignment"):
        three_way(base, timeline(2, 1, 3, 4, 5, 6, 7), timeline(1, 2, 3, 4, 9, 6))
    # Identical outcomes or a single changed side require no inferred alignment.
    assert three_way(base, timeline(2, 1), timeline(2, 1)) == timeline(2, 1)
    assert three_way(base, base, timeline(2, 1)) == timeline(2, 1)


def test_unique_repeated_runs_and_audio_identity() -> None:
    base = timeline(1, 1, 2, 3, 4)
    left = timeline(1, 1, 2, 8, 3, 4)
    right = timeline(1, 1, 2, 3, 9)
    assert three_way(base, left, right) == timeline(1, 1, 2, 8, 3, 9)
    # Visually identical frames carry independent audio; match full references.
    base = [frame(1, 1), frame(1, 2), frame(2, 3), frame(3, 4)]
    left = [base[0], *base[2:]]
    right = [frame(1, 99), *base[1:]]
    assert three_way(base, left, right) == [frame(1, 99), *base[2:]]
    assert [(h.op, h.start_a, h.end_a) for h in diff_frames(base, right)] == [
        ("replace", 0, 1), ("equal", 1, 4)]


def test_shifted_sequences_and_large_sparse_middle() -> None:
    base = timeline(*range(4000))
    left = [*base[:100], frame(5000), frame(5001), *base[100:3500], *base[3501:]]
    right = [*base[:2000], frame(6000), *base[2001:]]
    hunks = diff_frames(base, left)
    assert reconstructed(base, left, hunks) == left
    assert [(h.op, h.start_a, h.end_a) for h in hunks if h.op != "equal"] == [
        ("insert", 100, 100), ("delete", 3500, 3501)]
    assert three_way(base, left, right) == [
        *base[:100], frame(5000), frame(5001), *base[100:2000],
        frame(6000), *base[2001:3500], *base[3501:]]
    # Adjacent edited ranges are allowed; touching insertions are not.
    base = timeline(1, 2, 3, 4, 5)
    assert three_way(base, timeline(1, 8, 9, 3, 4, 5),
                     timeline(1, 2, 7, 4, 5)) == timeline(1, 8, 9, 7, 4, 5)
    with pytest.raises(ConflictError, match="Overlapping edits"):
        three_way(base, timeline(1, 8, 2, 3, 4, 5), timeline(1, 9, 3, 4, 5))
    with pytest.raises(ConflictError, match="Overlapping edits"):
        three_way(base, timeline(1, 8, 2, 3, 4, 5), timeline(1, 9, 2, 3, 4, 5))


def test_bounded_fallback_and_merge_rejection(monkeypatch) -> None:
    base = timeline(1, 2, 3, 4, 5, 6)
    left = timeline(1, 7, 8, 9, 4, 5, 6)
    right = timeline(1, 2, 3, 4, 5, 10)
    with monkeypatch.context() as patch:
        patch.setattr(sequence, "MAX_MYERS_DISTANCE", 1)
        hunks = diff_frames(base, left)
        assert reconstructed(base, left, hunks) == left
        assert [h.op for h in hunks] == ["equal", "replace", "equal"]
        assert hunks[1].coarse
        with pytest.raises(ConflictError, match="Sequence diff budget"):
            three_way(base, left, right)
    with monkeypatch.context() as patch:
        patch.setattr(sequence, "MAX_MYERS_WORK", 1)
        assert any(h.coarse for h in diff_frames(base, left))
    with monkeypatch.context() as patch:
        patch.setattr(sequence, "MAX_ALIGNMENT_CELLS", 1)
        with pytest.raises(ConflictError, match="Alignment proof budget"):
            three_way(base, left, right)


async def _store(tmp: Path, base: list[FrameRef], target: list[FrameRef], source: list[FrameRef]):
    graph = FrameGraft(Settings(tmp))
    repo = await graph.init_repo("sequence")
    root = await graph.db.branch_head(repo, "main")
    b = make_commit(repo, (root,), "test", "base", base)
    await graph.db.advance(repo, "main", root, b)
    await graph.create_branch(repo, "source")
    s = make_commit(repo, (b.commit_id,), "test", "source", source)
    await graph.db.advance(repo, "source", b.commit_id, s)
    if target == base:
        t = b
    else:
        t = make_commit(repo, (b.commit_id,), "test", "target", target)
        await graph.db.advance(repo, "main", b.commit_id, t)
    return graph, repo, t, s


async def _commit_count(graph: FrameGraft, repo: str) -> int:
    async with graph.db.connection() as conn:
        async with conn.execute("SELECT count(*) FROM commits WHERE repo_id=?", (repo,)) as cursor:
            row = await cursor.fetchone()
            return row[0]


async def test_ambiguous_branch_merge_does_not_mutate_history(tmp_path: Path) -> None:
    graph, repo, target, source = await _store(tmp_path, timeline(1, 1, 2, 3),
                                              timeline(9, 1, 2, 3), timeline(1, 2, 3))
    count = await _commit_count(graph, repo)
    with pytest.raises(ConflictError, match="Ambiguous sequence alignment"):
        await graph.merge_branch(repo, "source", expected_source_head=source.commit_id,
                                 expected_target_head=target.commit_id)
    assert await graph.db.branch_head(repo, "main") == target.commit_id
    assert await graph.db.branch_head(repo, "source") == source.commit_id
    assert await _commit_count(graph, repo) == count


async def test_disjoint_length_changing_branch_merge(tmp_path: Path) -> None:
    graph, repo, target, source = await _store(tmp_path, timeline(1, 2, 3, 4, 5, 6),
                                              timeline(1, 2, 3, 4, 6), timeline(1, 8, 2, 3, 4, 5, 6))
    merged = await graph.merge_branch(repo, "source", expected_source_head=source.commit_id,
                                      expected_target_head=target.commit_id)
    result = await graph.db.resolve(repo, "main")
    assert result.commit_id == merged
    assert result.frames == tuple(timeline(1, 8, 2, 3, 4, 6))
    assert result.parents == (target.commit_id, source.commit_id)
    assert await graph.db.branch_head(repo, "source") == source.commit_id


@pytest.mark.parametrize("divergent", [False, True])
async def test_source_head_guard_during_merge(tmp_path: Path, monkeypatch, divergent: bool) -> None:
    base = timeline(1, 2, 3, 4)
    graph, repo, target, source = await _store(tmp_path, base,
        timeline(1, 2, 3, 8) if divergent else base, timeline(9, 1, 2, 3, 4))
    original_advance = graph.db.advance
    original_ff = graph.db.fast_forward
    moved = make_commit(repo, (source.commit_id,), "test", "source moved", timeline(9, 1, 2, 3, 5))
    # Update the source after the service captured its immutable head but before
    # the target transaction. No timing/sleep dependency in this concurrency test.
    if divergent:
        async def race_advance(repo_id, branch, expected, commit, source_guard=None):
            await original_advance(repo, "source", source.commit_id, moved)
            return await original_advance(repo_id, branch, expected, commit, source_guard)
        monkeypatch.setattr(graph.db, "advance", race_advance)
    else:
        async def race_ff(repo_id, branch, expected, new, source_guard=None):
            await original_advance(repo, "source", source.commit_id, moved)
            return await original_ff(repo_id, branch, expected, new, source_guard)
        monkeypatch.setattr(graph.db, "fast_forward", race_ff)
    count = await _commit_count(graph, repo)
    with pytest.raises(ConflictError, match="Source branch changed during merge"):
        await graph.merge_branch(repo, "source", expected_source_head=source.commit_id,
                                 expected_target_head=target.commit_id)
    assert await graph.db.branch_head(repo, "main") == target.commit_id
    assert await graph.db.branch_head(repo, "source") == moved.commit_id
    assert await _commit_count(graph, repo) == count+1
