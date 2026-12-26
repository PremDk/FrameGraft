"""Compare one bounded encode batch: former RGB file spool vs the current stdin path."""
from __future__ import annotations

import argparse
import json
import tempfile
from pathlib import Path
from time import perf_counter
from typing import Any

from framegraft.cas import frame_identity
from framegraft.config import MediaProfile, Settings
from framegraft.media import MediaWorker, _run

from .media import RESOLUTIONS, machine_info, require, resource_report, resource_snapshot


def compare_batch_io(work: Path, profile: MediaProfile, count: int) -> dict[str, Any]:
    limit = max(1, min(32, (64 * 1024 * 1024) // profile.rgb_bytes))
    require(1 <= count <= limit, f"Compare a single bounded batch of 1–{limit} frames")
    work.mkdir(parents=True, exist_ok=True)
    spool = MediaWorker(Settings(work / "spool-store"), profile)
    stream = MediaWorker(Settings(work / "stream-store"), profile)
    raw = _run(spool._ffmpeg("-f", "lavfi", "-i",
                          f"testsrc2=size={profile.width}x{profile.height}:rate={profile.fps}",
                          "-frames:v", str(count), "-pix_fmt", "rgb24", "-threads", "1",
                          "-f", "rawvideo", "pipe:1"))
    require(len(raw) == count * profile.rgb_bytes, "Fixture RGB size mismatch")
    batch = {}
    for i in range(count):
        rgb = raw[i * profile.rgb_bytes:(i + 1) * profile.rgb_bytes]
        digest, phash, thumb = frame_identity(rgb, profile)
        batch[digest] = (rgb, phash, thumb)
    del raw
    require(len(batch) == count, "Batch should contain distinct synthetic frames")
    old_work, new_work = work / "old", work / "new"
    old_segments = old_work / "segments"
    old_segments.mkdir(parents=True)
    new_work.mkdir()
    # This is the exact former transport: same encoder arguments, batch order,
    # publication and segment checks; only input file vs stdin differs.
    before = resource_snapshot()
    started = perf_counter()
    raw_path = old_work / "batch.rgb"
    with raw_path.open("wb") as f:
        for rgb, _, _ in batch.values():
            f.write(rgb)
    _run(spool._batch_command(str(raw_path), old_segments))
    spool._publish_batch(batch, old_segments)
    raw_path.unlink()
    old_s = perf_counter() - started
    after = resource_snapshot()
    started = perf_counter()
    stream._encode_batch(batch, new_work)
    new_s = perf_counter() - started
    finished = resource_snapshot()
    for digest in batch:
        for kind in ("frames", "thumbs"):
            require(spool.cas.require(kind, digest).read_bytes() == stream.cas.require(kind, digest).read_bytes(),
                    f"Stored {kind} bytes differ for {digest}")
    require(not (new_work / "batch.rgb").exists(), "Unexpected raw RGB spool")
    old_resources = resource_report(before, after)
    new_resources = resource_report(after, finished)
    for resources in (old_resources, new_resources):
        if resources is not None:
            resources["block_ops_scope"] = "encode/publish delta; OS counters, not physical bytes"
    return {"width": profile.width, "height": profile.height, "fps": profile.fps, "unique_frames": count,
            "raw_spool_bytes_avoided": count * profile.rgb_bytes,
            "spool_seconds": old_s, "stream_seconds": new_s,
            "spool_resources": old_resources, "stream_resources": new_resources,
            "stored_ts_and_jpeg_bytes_identical": True,
            "scope": "encode/publish only; fixture/preview creation and equality verification excluded; RSS lifetime cumulative"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--resolution", choices=tuple(RESOLUTIONS), default="1080p")
    parser.add_argument("--fps", choices=(24, 30), type=int, default=30)
    parser.add_argument("--frames", type=int, help="Defaults to one full bounded batch")
    parser.add_argument("--work-dir", type=Path)
    args = parser.parse_args()
    width, height = RESOLUTIONS[args.resolution]
    profile = MediaProfile(width=width, height=height, fps=args.fps)
    limit = max(1, min(32, (64 * 1024 * 1024) // profile.rgb_bytes))
    count = limit if args.frames is None else args.frames
    if not 1 <= count <= limit:
        parser.error(f"--frames must be between 1 and {limit}")
    with tempfile.TemporaryDirectory(prefix="framegraft-batch-profile-", dir=args.work_dir) as temp:
        root = Path(temp)
        print(json.dumps({"environment": machine_info(Settings(root)), **compare_batch_io(root, profile, count)},
                         sort_keys=True))


if __name__ == "__main__":
    main()
