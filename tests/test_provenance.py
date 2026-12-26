"""Concrete receipt design cases; metadata only, no FFmpeg or persistence."""
import hashlib
import json
from dataclasses import replace

import pytest
from pydantic import ValidationError

from framegraft.db import make_commit
from framegraft.models import FrameGraftError, FrameRef
from framegraft.provenance import ReceiptPayload, SpliceReceipt, choose_receipt, project, seal, verify


def frame(video, audio=None):
    return FrameRef(frame_hash=f"{video:064x}", audio_hash=None if audio is None else f"{audio:064x}")


def commit(frames, parent=None, *, repo="repo", message="edit"):
    return make_commit(repo, () if parent is None else (parent.commit_id,), "editor", message, frames)


def receipt(parent, result, operation, start, end, n, *, source=None, source_start=None,
            audio_policy="supplied", reviewed_patch_id=None):
    return seal(ReceiptPayload(repo_id=parent.repo_id, parent_commit_id=parent.commit_id,
        result_commit_id=result.commit_id, operation=operation, target_start=start, target_end=end,
        replacement_count=n, source_commit_id=source.commit_id if source else None,
        source_start=source_start, audio_policy=audio_policy, reviewed_patch_id=reviewed_patch_id))


def coordinates(spans):
    return [(s.output_start, s.output_end, s.kind, s.source_start) for s in spans]


def test_same_snapshot_id_different_deleted_occurrences():
    a, b = frame(1), frame(2)
    parent = commit([a, a, b])
    first = commit(parent.frames[1:], parent)
    second = commit([parent.frames[0], parent.frames[2]], parent)
    assert first.commit_id == second.commit_id
    # Existing v1 hash checked independently, not derived from a receipt.
    payload = {"version": 1, "repo_id": "repo", "parents": [parent.commit_id],
               "author": "editor", "message": "edit", "frames": [a.model_dump(), b.model_dump()]}
    assert first.commit_id == hashlib.sha256(json.dumps(payload, sort_keys=True,
        separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    r1 = receipt(parent, first, "delete", 0, 1, 0)
    r2 = receipt(parent, second, "delete", 1, 2, 0)
    assert r1.receipt_id != r2.receipt_id
    assert r1 == receipt(parent, first, "delete", 0, 1, 0)
    assert choose_receipt("repo", first.commit_id, []).status == "untracked"
    assert choose_receipt("repo", first.commit_id, [r1, r1]).receipt == r1
    for choices in ([r1, r2], [r2, r1]):
        choice = choose_receipt("repo", first.commit_id, choices)
        assert choice.status == "ambiguous" and choice.receipt is None
    with pytest.raises(FrameGraftError, match="different snapshot"):
        choose_receipt("different", first.commit_id, [r1])
    verify(r1, parent, first)
    verify(r2, parent, second)
    assert coordinates(project(r1, 3, 2, 0, 2)) == [(0, 2, "inherited", 1)]
    assert coordinates(project(r2, 3, 2, 0, 2)) == [(0, 1, "inherited", 0), (1, 2, "inherited", 2)]


def test_insert_replace_clipping_and_bounds():
    a, b, c = frame(1), frame(2), frame(3)
    parent = commit([a, a, b, c])
    result = commit([a, a, a, a, b, c], parent)
    r = receipt(parent, result, "insert", 1, 1, 2)
    verify(r, parent, result)
    spans = project(r, 4, 6, 0, 6)
    assert coordinates(spans) == [(0, 1, "inherited", 0), (1, 3, "supplied", None), (3, 6, "inherited", 1)]
    assert spans[1].source_commit_id is None
    assert coordinates(project(r, 4, 6, 2, 5)) == [(2, 3, "supplied", None), (3, 5, "inherited", 1)]
    assert project(r, 4, 6, 3, 3) == []
    replaced = commit([a, c, b, a, c], parent)
    rr = receipt(parent, replaced, "replace", 1, 3, 3)
    verify(rr, parent, replaced)
    assert coordinates(project(rr, 4, 5, 0, 5)) == [(0, 1, "inherited", 0), (1, 4, "supplied", None), (4, 5, "inherited", 3)]
    # Projection can operate on summary counts alone, including large timelines.
    assert len(project(r, 1000000, 1000002, 999000, 1000000)) == 1
    for x, y in [(-1, 1), (4, 3), (0, 7), (True, 1)]:
        with pytest.raises(FrameGraftError):
            project(r, 4, 6, x, y)
    with pytest.raises(FrameGraftError):
        project(r, 1000000, 1000002, 0, 1001)
    with pytest.raises(FrameGraftError):
        project(r, 4, 7, 0, 1)


def test_restore_duplicate_source_locations_and_exact_audio():
    a, b, c = frame(1, 10), frame(2), frame(3, 30)
    parent = commit([a, b, c])
    source = commit([b, b, a], parent, message="alternate")
    result = commit([a, b, b, c], parent)
    r = receipt(parent, result, "restore_range", 1, 2, 2, source=source,
                source_start=0, audio_policy="source")
    verify(r, parent, result, source)
    spans = project(r, 3, 4, 1, 3)
    assert coordinates(spans) == [(1, 3, "copied", 0)]
    assert spans[0].source_commit_id == source.commit_id
    assert project(r, 3, 4, 2, 3)[0].source_start == 1
    wrong = commit([a, frame(2, 10), b, c], parent)
    bad = receipt(parent, wrong, "restore_range", 1, 2, 2, source=source,
                  source_start=0, audio_policy="source")
    with pytest.raises(FrameGraftError, match="explicit source/audio"):
        verify(bad, parent, wrong, source)


def test_reviewed_patch_preserve_target_and_source_audio():
    parent = commit([frame(1, 10), frame(2)])
    source = commit([frame(3), frame(4, 20)], parent)
    result = commit([frame(3, 10), frame(4)], parent)
    patch_id = "f" * 64
    r = receipt(parent, result, "apply_patch", 0, 2, 2, source=source, source_start=0,
                audio_policy="preserve_target", reviewed_patch_id=patch_id)
    verify(r, parent, result, source)
    assert r.reviewed_patch_id == patch_id
    assert len(project(r, 2, 2, 0, 2)) == 1
    wrong = receipt(parent, result, "apply_patch", 0, 2, 2, source=source, source_start=0,
                    audio_policy="source", reviewed_patch_id=patch_id)
    with pytest.raises(FrameGraftError):
        verify(wrong, parent, result, source)


def test_whole_restore_revert_and_noop():
    root = commit([frame(1), frame(2)])
    parent = commit([frame(3)], root)
    result = commit(root.frames, parent)
    for op in ("restore_snapshot", "revert_head"):
        r = receipt(parent, result, op, 0, 1, 2, source=root, source_start=0, audio_policy="source")
        verify(r, parent, result, root)
    other = commit(root.frames, message="not a parent")
    bad = receipt(parent, result, "revert_head", 0, 1, 2, source=other, source_start=0, audio_policy="source")
    with pytest.raises(FrameGraftError, match="direct parent"):
        verify(bad, parent, result, other)
    noop = commit(parent.frames, parent)
    with pytest.raises(FrameGraftError, match="Unchanged"):
        verify(receipt(parent, noop, "replace", 0, 1, 1), parent, noop)


def test_checksums_strict_schema_and_semantic_resealing():
    parent = commit([frame(1), frame(2), frame(3)])
    result = commit([frame(1), frame(4), frame(3)], parent)
    r = receipt(parent, result, "replace", 1, 2, 1)
    verify(r, parent, result)
    assert SpliceReceipt.model_validate_json(r.model_dump_json()) == r
    payload = r.model_dump()
    with pytest.raises(ValidationError, match="checksum"):
        SpliceReceipt.model_validate({**payload, "target_start": 0})
    for overrides in ({"schema_version": True}, {"target_start": False}, {"target_end": -1},
                      {"source_start": 0}, {"operation": "delete"}, {"parent_commit_id": r.result_commit_id}, {"extra_field": 1}):
        with pytest.raises(ValidationError):
            SpliceReceipt.model_validate({**payload, **overrides})
    # A resealed claim can still be false: hash alone never proves correct mapping.
    data = r.model_dump(exclude={"receipt_id"})
    wrong = seal(ReceiptPayload(**{**data, "target_start": 0, "target_end": 1}))
    with pytest.raises(FrameGraftError, match="untouched"):
        verify(wrong, parent, result)
    with pytest.raises(FrameGraftError, match="repository"):
        verify(r, replace(parent, repo_id="other", commit_id=commit(parent.frames, repo="other").commit_id), result)
    with pytest.raises(FrameGraftError, match="canonical"):
        verify(r, parent, replace(result, message="changed"))
