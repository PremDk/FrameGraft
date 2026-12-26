"""Reference-only portable patch contract, review binding and atomic application."""
import asyncio
import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

from framegraft.cas import CAS
from framegraft.cli import app
from framegraft.config import MediaProfile, Settings
from framegraft.db import canonical_json, make_commit
from framegraft.models import FrameRef, GenerationMetadata, PatchConflictError, PatchError, PatchManifest
from framegraft.patches import MAX_PATCH_FILE_BYTES
from framegraft.vcs import FrameGraft


async def _fixture(tmp_path):
    graph = FrameGraft(Settings(tmp_path / "store"))
    profile = MediaProfile(width=64, height=64, fps=24)
    repo = await graph.init_repo("video", profile)
    root = await graph.db.branch_head(repo, "main")
    cas = CAS(graph.settings, profile)
    rows, frames = [], []
    # Metadata-only media placeholders; real FFmpeg ingest is covered in MCP test.
    for i in range(1, 6):
        digest = f"{i:064x}"
        video = cas.put("frames", digest, bytes([i]))
        thumb = cas.put("thumbs", digest, bytes([i + 10]))
        rows.append((digest, "0"*16, str(video), str(thumb), GenerationMetadata()))
        audio = cas.put_audio(bytes([i])*profile.audio_bytes) if i not in (2, 5) else None
        frames.append(FrameRef(frame_hash=digest, audio_hash=audio))
    await graph.db.register_frames(repo, rows)
    await graph.create_branch(repo, "source", root)
    source = await graph.commit_range_edit(repo, "source", "insert", 0, 0, frames[:3], "source")
    target_frames = [frames[3], frames[0], frames[4], frames[3]]
    target = await graph.commit_range_edit(repo, "main", "insert", 0, 0, target_frames, "target")
    return graph, repo, root, source, target, frames, target_frames, cas


def _dump(graph):
    with sqlite3.connect(graph.settings.database) as conn:
        return list(conn.iterdump())


def _objects(cas):
    return {str(p.relative_to(cas.root)): p.read_bytes() for p in cas.root.rglob("*") if p.is_file()}


def _reseal(data, **changes):
    # Independent documented canonical JSON checksum, not the implementation helper.
    data = {**data, **changes}
    data.pop("patch_id", None)
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                     allow_nan=False).encode("utf-8")
    return {**data, "patch_id": hashlib.sha256(raw).hexdigest()}


async def test_patch_prepare_review_apply_exact_refs(tmp_path: Path):
    graph, repo, _, source, target, frames, target_frames, cas = await _fixture(tmp_path)
    before, objects = _dump(graph), _objects(cas)
    patch = await graph.prepare_patch(repo, "main", source, 1, 3, 1, 3, target, "source")
    assert patch.schema_version == 1 and patch.frames == tuple(frames[1:3])
    assert patch.profile_key == cas.profile.key and patch.fps == 24 and patch.result_frame_count == 4
    data = patch.model_dump(mode="json")
    assert _reseal(data) == data
    assert await graph.prepare_patch(repo, "main", source, 1, 3, 1, 3, target, "source") == patch
    # JSON transport round trip: no server-side patch state needed.
    transported = json.loads(json.dumps(data))
    validated = await graph.validate_patch(repo, "main", transported)
    assert validated.changed and validated.patch_id == patch.patch_id and validated.result_frame_count == 4
    assert _dump(graph) == before and _objects(cas) == objects

    result = await graph.apply_patch(repo, "main", transported, patch.patch_id, "Apply selected shot")
    commit = await graph.db.resolve_commit_id(repo, result.commit_id)
    assert result.changed and result.expected_head == target and result.patch_id == patch.patch_id
    assert commit.parents == (target,) and commit.frames == (target_frames[0], *frames[1:3], target_frames[-1])
    assert commit.frames[1].audio_hash is None and commit.frames[2].audio_hash == frames[2].audio_hash
    assert patch.patch_id in commit.message and source in commit.message
    assert (await graph.db.resolve_commit_id(repo, source)).frames == tuple(frames[:3])
    assert (await graph.db.resolve_commit_id(repo, target)).frames == tuple(target_frames)
    assert await graph.db.branch_head(repo, "source") == source and _objects(cas) == objects
    with pytest.raises(PatchConflictError, match="patch_stale_head"):
        await graph.apply_patch(repo, "main", transported, patch.patch_id, "Do not replay")


async def test_patch_audio_policies_noop_insert_delete(tmp_path: Path):
    graph, repo, root, source, target, frames, target_frames, cas = await _fixture(tmp_path)
    # Preserve target audio exactly even when the source has audio (target null wins)
    # and when source is silent (target voiced wins).
    patch = await graph.prepare_patch(repo, "main", source, 1, 3, 1, 3, target, "preserve_target")
    expected = tuple(FrameRef(frame_hash=s.frame_hash, audio_hash=t.audio_hash)
                     for s, t in zip(frames[1:3], target_frames[1:3], strict=True))
    assert patch.frames == expected and patch.frames[0].audio_hash and patch.frames[1].audio_hash is None
    with pytest.raises(PatchError, match="patch_invalid_audio_policy"):
        await graph.prepare_patch(repo, "main", source, 0, 2, 1, 2, target, "preserve_target")
    result = await graph.apply_patch(repo, "main", patch, patch.patch_id, "Keep soundtrack")
    saved = await graph.db.resolve_commit_id(repo, result.commit_id)
    assert saved.frames == (target_frames[0], *expected, target_frames[3])
    noop = await graph.prepare_patch(repo, "main", result.commit_id, 0, 2, 0, 2, result.commit_id, "source")
    before = _dump(graph)
    assert not (await graph.validate_patch(repo, "main", noop)).changed
    no = await graph.apply_patch(repo, "main", noop, noop.patch_id, "No change")
    assert not no.changed and no.commit_id == result.commit_id and _dump(graph) == before
    insertion = await graph.prepare_patch(repo, "main", source, 0, 3, 0, 0, result.commit_id, "source")
    inserted = await graph.apply_patch(repo, "main", insertion, insertion.patch_id, "Insert")
    assert inserted.result_frame_count == 7
    deletion = await graph.prepare_patch(repo, "main", root, 0, 0, 0, 3, inserted.commit_id, "source")
    deleted = await graph.apply_patch(repo, "main", deletion, deletion.patch_id, "Delete")
    assert deleted.result_frame_count == 4
    assert (await graph.db.resolve_commit_id(repo, deleted.commit_id)).frames == saved.frames
    whole = await graph.prepare_patch(repo, "main", root, 0, 0, 0, 4, deleted.commit_id, "source")
    final = await graph.apply_patch(repo, "main", whole, whole.patch_id, "Empty")
    assert final.result_frame_count == 0
    assert (await graph.db.resolve_commit_id(repo, final.commit_id)).frames == ()
    identical = await graph.prepare_patch(repo, "main", root, 0, 0, 0, 0, final.commit_id, "source")
    assert not (await graph.validate_patch(repo, "main", identical)).changed


async def test_patch_rejects_tampering_even_with_recomputed_checksum(tmp_path: Path):
    graph, repo, root, source, target, frames, _, _ = await _fixture(tmp_path)
    patch = await graph.prepare_patch(repo, "main", source, 1, 3, 1, 3, target, "source")
    data = patch.model_dump(mode="json")
    before = _dump(graph)
    altered = {**data, "result_frame_count": 900}
    with pytest.raises(PatchError, match="patch_checksum_mismatch"):
        await graph.validate_patch(repo, "main", altered)
    # Recomputing a checksum does not establish snapshot consistency.
    for changes, code in [
        ({"result_frame_count": 5}, "patch_manifest_mismatch"),
        ({"frames": [frames[4].model_dump(), frames[1].model_dump()]}, "patch_manifest_mismatch"),
        ({"frames": list(reversed(data["frames"]))}, "patch_manifest_mismatch"),
        ({"audio_policy": "preserve_target"}, "patch_manifest_mismatch"),
        ({"profile_key": "other-codec"}, "patch_profile_mismatch"),
        ({"fps": 30}, "patch_profile_mismatch"),
        ({"source_commit_id": "f"*64}, "patch_invalid_commit"),
        ({"source_end_idx": 4}, "patch_invalid_range"),
        ({"repo_id": "another"}, "patch_scope_mismatch"),
        ({"branch": "source"}, "patch_scope_mismatch"),
    ]:
        tampered = _reseal(data, **changes)
        with pytest.raises(PatchError, match=code):
            await graph.validate_patch(repo, "main", tampered)
        with pytest.raises(PatchError, match=code):
            await graph.apply_patch(repo, "main", tampered, tampered["patch_id"], "Invalid")
    # Valid but different reviewed selection cannot be substituted without the new ID.
    alternative = await graph.prepare_patch(repo, "main", source, 0, 2, 1, 3, target, "source")
    with pytest.raises(PatchError, match="patch_review_mismatch"):
        await graph.apply_patch(repo, "main", alternative, patch.patch_id, "Wrong review")
    with pytest.raises(PatchError, match="patch_invalid_id"):
        await graph.apply_patch(repo, "main", patch, "", "Missing review")
    with pytest.raises(PatchError, match="patch_invalid_metadata"):
        await graph.apply_patch(repo, "main", patch, patch.patch_id, " ")
    for changes in ({"schema_version": 2}, {"schema_version": True}, {"source_start_idx": "0"},
                    {"source_start_idx": True}, {"unexpected": 1}, {"frames": data["frames"] * 501}):
        with pytest.raises(PatchError, match="patch_invalid_manifest"):
            await graph.validate_patch(repo, "main", {**data, **changes})
    wrong_model = patch.model_copy(update={"result_frame_count": "4"})
    with pytest.raises(PatchError, match="patch_invalid_manifest"):
        await graph.validate_patch(repo, "main", wrong_model)
    assert _dump(graph) == before


async def test_patch_scope_bounds_and_profile_objects(tmp_path: Path):
    graph, repo, root, source, target, frames, _, cas = await _fixture(tmp_path)
    other = await graph.init_repo("other", cas.profile)
    foreign_head = await graph.db.branch_head(other, "main")
    before = _dump(graph)
    for bad in ("source", source[:12]):
        with pytest.raises(PatchError, match="patch_invalid_id"):
            await graph.prepare_patch(repo, "main", bad, 0, 1, 0, 1, target, "source")
    with pytest.raises(PatchError, match="patch_invalid_commit"):
        await graph.prepare_patch(repo, "main", foreign_head, 0, 0, 0, 1, target, "source")
    with pytest.raises(PatchConflictError):
        await graph.prepare_patch(repo, "main", source, 0, 1, 0, 1, root, "source")
    for bounds in ((-1, 1, 0, 1), (0, 4, 0, 1), (0, 1, 3, 2), (True, 1, 0, 1)):
        with pytest.raises(PatchError, match="patch_invalid_range"):
            await graph.prepare_patch(repo, "main", source, *bounds, target, "source")
    with pytest.raises(PatchError, match="patch_invalid_audio_policy"):
        await graph.prepare_patch(repo, "main", source, 0, 1, 0, 1, target, "guess")
    assert _dump(graph) == before
    patch = await graph.prepare_patch(repo, "main", source, 0, 1, 0, 1, target, "source")
    for kind, digest in (("frames", frames[0].frame_hash), ("thumbs", frames[0].frame_hash),
                         ("audio", frames[0].audio_hash)):
        path = cas.path(kind, digest)
        raw = path.read_bytes()
        path.unlink()
        # The same digest in another profile is not enough.
        wrong = CAS(graph.settings, MediaProfile(width=32, height=32))
        wrong.put(kind, digest, raw)
        with pytest.raises(PatchError, match="patch_missing_object"):
            await graph.prepare_patch(repo, "main", source, 0, 1, 0, 1, target, "source")
        with pytest.raises(PatchError, match="patch_missing_object"):
            await graph.validate_patch(repo, "main", patch)
        with pytest.raises(PatchError, match="patch_missing_object"):
            await graph.apply_patch(repo, "main", patch, patch.patch_id, "Missing media")
        path.write_bytes(raw)
    with sqlite3.connect(graph.settings.database) as conn:
        conn.execute("DELETE FROM frame_metadata WHERE repo_id=? AND frame_hash=?",
                     (repo, frames[0].frame_hash))
    before = _dump(graph)
    with pytest.raises(PatchError, match="patch_missing_object"):
        await graph.apply_patch(repo, "main", patch, patch.patch_id, "Missing registration")
    assert _dump(graph) == before
    large = await graph.commit_range_edit(repo, "source", "insert", 0, 0, [frames[1]]*1001, "large")
    with pytest.raises(PatchError, match="patch_range_limit"):
        await graph.prepare_patch(repo, "main", large, 0, 1001, 0, 0, target, "source")
    with pytest.raises(PatchError, match="patch_range_limit"):
        await graph.prepare_patch(repo, "source", source, 0, 1, 0, 1001, large, "source")
    bounded = await graph.prepare_patch(repo, "main", large, 0, 1000, 0, 0, target, "source")
    assert len(bounded.frames) == 1000 and bounded.result_frame_count == 1004


async def test_patch_concurrent_target_change_rolls_back(tmp_path: Path, monkeypatch):
    graph, repo, _, source, target, _, target_frames, _ = await _fixture(tmp_path)
    patch = await graph.prepare_patch(repo, "main", source, 0, 2, 0, 1, target, "source")
    prior = graph.db.advance
    competing = make_commit(repo, (target,), "other", "concurrent", target_frames[1:])
    attempted = []

    async def race(repo_id, branch, expected, commit, **kwargs):
        attempted.append(commit.commit_id)
        await prior(repo_id, branch, expected, competing)
        return await prior(repo_id, branch, expected, commit, **kwargs)

    monkeypatch.setattr(graph.db, "advance", race)
    with pytest.raises(PatchConflictError):
        await graph.apply_patch(repo, "main", patch, patch.patch_id, "Racing apply")
    assert await graph.db.branch_head(repo, "main") == competing.commit_id
    with sqlite3.connect(graph.settings.database) as conn:
        assert conn.execute("SELECT COUNT(*) FROM commits WHERE commit_id=?", (attempted[0],)).fetchone()[0] == 0


async def test_patch_cli_round_trip_bounded_json_and_missing_store(tmp_path: Path, monkeypatch):
    graph, repo, _, source, target, _, _, _ = await _fixture(tmp_path)
    absent = FrameGraft(Settings(tmp_path / "absent"))
    absent.settings.root.mkdir()
    with pytest.raises(PatchError, match="patch_invalid_target"):
        await absent.prepare_patch(repo, "main", source, 0, 1, 0, 1, target, "source")
    assert not absent.settings.database.exists()
    monkeypatch.setenv("FRAMEGRAFT_HOME", str(graph.settings.root))
    runner = CliRunner()

    async def invoke(*args):
        return await asyncio.to_thread(runner.invoke, app, list(args))

    base = ["prepare-patch", repo, "main", source, "0", "1", "1", "3", "--expected-head", target]
    assert (await invoke(*base)).exit_code != 0
    prepared = await invoke(*base, "--audio-policy", "source")
    assert prepared.exit_code == 0, prepared.output
    data = json.loads(prepared.stdout)
    model = PatchManifest.model_validate(data)
    path = tmp_path / "patch.json"
    path.write_text(prepared.stdout, encoding="utf-8")
    before = _dump(graph)
    valid = await invoke("validate-patch", repo, "main", str(path))
    assert valid.exit_code == 0 and json.loads(valid.stdout)["patch_id"] == model.patch_id
    apply_args = ["apply-patch", repo, "main", str(path), "apply"]
    assert (await invoke(*apply_args)).exit_code != 0
    for invalid in (b"not JSON", b"\xff", b'{"schema_version":1,"schema_version":1}',
                    b" "*(MAX_PATCH_FILE_BYTES+1)):
        path.write_bytes(invalid)
        rejected = await invoke("validate-patch", repo, "main", str(path))
        assert rejected.exit_code == 1 and "patch_invalid_manifest" in rejected.stderr
    assert _dump(graph) == before
    path.write_text(prepared.stdout, encoding="utf-8")
    applied = await invoke(*apply_args, "--reviewed-patch-id", model.patch_id)
    assert applied.exit_code == 0, applied.output
    result = json.loads(applied.stdout)
    assert result["changed"] and result["result_frame_count"] == 3
    assert (await graph.db.branch_head(repo, "main")) == result["commit_id"]
