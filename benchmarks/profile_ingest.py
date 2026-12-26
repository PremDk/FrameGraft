"""Opt-in wall-time cProfile of the real worker and separate SQLite registration."""
from __future__ import annotations

import argparse
import asyncio
import cProfile
import hashlib
import json
import pstats
import tempfile
from pathlib import Path
from time import perf_counter
from typing import Any, Callable

from framegraft.cas import CAS, frame_identity, frame_previews, sha256
from framegraft.config import MediaProfile, Settings
from framegraft.media import MediaWorker, _read_exact, _run, _run_streamed
from framegraft.models import GenerationMetadata
from framegraft.vcs import FrameGraft

from .media import RESOLUTIONS, cas_usage, fixture, machine_info, require


def function_stats(stats: pstats.Stats, function: Callable[..., Any]) -> dict[str, float | int]:
    code = function.__code__
    calls = stats.stats.get((code.co_filename, code.co_firstlineno, code.co_name))
    if calls is None:
        return {"calls": 0, "exclusive_seconds": 0.0, "cumulative_seconds": 0.0}
    _, count, own, cumulative, _ = calls
    return {"calls": count, "exclusive_seconds": own, "cumulative_seconds": cumulative}


async def profile_ingest(work: Path, profile: MediaProfile, frames: int) -> dict[str, Any]:
    require(frames > 1, "At least two frames are required")
    work.mkdir(parents=True, exist_ok=False)
    settings = Settings(work / "store")
    source = work / "source.mp4"
    fixture(settings, profile, source, frames)
    graph = FrameGraft(settings)
    repo = await graph.init_repo("profile", profile)
    worker = MediaWorker(settings, profile)
    profiler = cProfile.Profile()
    start = perf_counter()
    # Use the same worker and registration method as FrameGraft.ingest_clip; run the
    # worker here in the profiled thread so cProfile sees its wall time and calls.
    refs, rows, fingerprints = profiler.runcall(worker.ingest, source, GenerationMetadata())
    worker_s = perf_counter() - start
    start = perf_counter()
    await graph.db.register_frames(repo, rows, fingerprints)
    registration_s = perf_counter() - start
    require(len(refs) == frames and all(f.audio_hash for f in refs), "Ingest frame/audio count is wrong")
    # A successful guarded commit also confirms all refs were registered and stored.
    base = (await graph.db.resolve(repo, "main")).commit_id
    start = perf_counter()
    commit = await graph.commit_range_edit(repo, "main", "insert", 0, 0, refs, "profile fixture", expected_head=base)
    commit_s = perf_counter() - start
    require(len((await graph.db.resolve(repo, commit)).frames) == frames, "Profile manifest frame count is wrong")
    stats = pstats.Stats(profiler)
    functions = {"video_normalization_total": MediaWorker._video, "decode_pipe_and_pcm_reads": _read_exact,
                 "sha256_all_calls": sha256, "frame_identity": frame_identity, "frame_previews": frame_previews,
                 "batch_encoding_and_publish": MediaWorker._encode_batch,
                 "streamed_encoder_write_and_wait": _run_streamed,
                 "audio_total": MediaWorker._audio, "ffmpeg_ffprobe_subprocess_wait": _run,
                 "cas_publish_all_calls": CAS.publish,
                 "stored_fingerprint_attempts": CAS.put_fingerprinted}
    logical, allocated = cas_usage(settings, profile)
    # Outside the timings: compare fresh-store contents across controlled code changes.
    digests = {kind: hashlib.sha256() for kind in ("frames", "thumbs", "audio")}
    for kind, hashes in (("frames", {f.frame_hash for f in refs}), ("thumbs", {f.frame_hash for f in refs}),
                         ("audio", {f.audio_hash for f in refs if f.audio_hash is not None})):
        for digest in sorted(hashes):
            content = worker.cas.require(kind, digest).read_bytes()
            digests[kind].update(digest.encode("ascii"))
            digests[kind].update(hashlib.sha256(content).digest())
    manifest_digest = hashlib.sha256(json.dumps([f.model_dump() for f in refs], sort_keys=True,
                                                 separators=(",", ":")).encode()).hexdigest()
    return {"width": profile.width, "height": profile.height, "fps": profile.fps, "frames": frames,
            "unique_video_frames": len({f.frame_hash for f in refs}),
            "profiled_worker_s": worker_s, "db_registration_s": registration_s, "initial_commit_s": commit_s,
            "cas_logical_bytes": logical, "cas_allocated_bytes": allocated,
            "fingerprints": {"manifest": manifest_digest, **{k: h.hexdigest() for k, h in digests.items()}},
            "stats_scope": "nested cumulative wall times; do not sum. Includes FFmpeg subprocess wait but not its internal functions.",
            "functions": {name: function_stats(stats, func) for name, func in functions.items()}}


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--resolution", choices=tuple(RESOLUTIONS), default="1080p")
    parser.add_argument("--fps", choices=(24, 30), type=int, default=30)
    parser.add_argument("--frames", type=int, default=60)
    parser.add_argument("--work-dir", type=Path)
    args = parser.parse_args()
    if args.frames < 2:
        parser.error("--frames must be at least 2")
    width, height = RESOLUTIONS[args.resolution]
    with tempfile.TemporaryDirectory(prefix="framegraft-profile-", dir=args.work_dir) as temp:
        root = Path(temp)
        report = await profile_ingest(root / "case", MediaProfile(width=width, height=height, fps=args.fps), args.frames)
        print(json.dumps({"environment": machine_info(Settings(root)), **report}, sort_keys=True))


if __name__ == "__main__":
    asyncio.run(main())
