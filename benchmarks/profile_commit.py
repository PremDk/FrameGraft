"""Opt-in metadata-only range commit measurement (no real video decoding/encoding)."""
from __future__ import annotations

import argparse
import asyncio
import json
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from time import perf_counter
from typing import Any

from framegraft.cas import CAS
from framegraft.config import MediaProfile, Settings
from framegraft.models import FrameRef, GenerationMetadata
from framegraft.vcs import FrameGraft

from .media import machine_info, require


async def profile_commit(work: Path, count: int) -> dict[str, Any]:
    require(count > 0, "Positive frame count required")
    settings = Settings(work / "store")
    profile = MediaProfile(width=32, height=32)
    graph = FrameGraft(settings)
    repo = await graph.init_repo("commit-profile", profile)
    cas = CAS(settings, profile)
    # Deliberately tiny placeholder objects: this measures registration/existence
    # and manifest/branch operations only, not encoded media validity or I/O volume.
    refs = [FrameRef(frame_hash=f"{i:064x}") for i in range(count)]
    rows = []
    for ref in refs:
        path = cas.put("frames", ref.frame_hash, b"metadata-only fixture")
        thumb = cas.put("thumbs", ref.frame_hash, b"preview fixture")
        rows.append((ref.frame_hash, "0" * 16, str(path), str(thumb), GenerationMetadata()))
    await graph.db.register_frames(repo, rows)
    head = await graph.db.branch_head(repo, "main")
    connection = graph.db.connection
    opened = 0

    @asynccontextmanager
    async def counted_connection():
        nonlocal opened
        opened += 1
        async with connection() as conn:
            yield conn

    graph.db.connection = counted_connection  # type: ignore[method-assign]
    try:
        started = perf_counter()
        commit = await graph.commit_range_edit(repo, "main", "insert", 0, 0, refs,
                                               "metadata-only benchmark", expected_head=head)
        elapsed = perf_counter() - started
    finally:
        graph.db.connection = connection  # type: ignore[method-assign]
    require((await graph.db.resolve(repo, commit)).frames == tuple(refs), "Committed manifest mismatch")
    return {"unique_video_refs": count, "commit_s": elapsed, "sqlite_connections_opened": opened,
            "manifest_verified": True, "scope": "metadata/existence/branch only; placeholder media objects"}


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--frames", type=int, default=1800)
    parser.add_argument("--work-dir", type=Path)
    args = parser.parse_args()
    if args.frames < 1:
        parser.error("--frames must be positive")
    with tempfile.TemporaryDirectory(prefix="framegraft-commit-profile-", dir=args.work_dir) as temp:
        root = Path(temp)
        print(json.dumps({"environment": machine_info(Settings(root)), **await profile_commit(root, args.frames)},
                         sort_keys=True))


if __name__ == "__main__":
    asyncio.run(main())
