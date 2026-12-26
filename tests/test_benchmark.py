"""Small regular regression for the same correctness checks used by HD benchmarks."""
import shutil
from pathlib import Path

import pytest

from benchmarks.media import benchmark
from framegraft.config import MediaProfile

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
                                reason="FFmpeg and ffprobe required")


@pytest.mark.parametrize("fps", [24, 30])
async def test_media_benchmark(tmp_path: Path, fps: int) -> None:
    result = await benchmark(tmp_path / "case", MediaProfile(width=96, height=64, fps=fps), fps // 2)
    assert result["input"]["frames"] == fps // 2
    assert result["input"]["unique_video_frames"] > 1
    assert result["patch"]["unique_video_frames"] == 1
    assert result["cas_logical_bytes_after_patch"]["audio"] == result["cas_logical_bytes_original"]["audio"]
    if result["cas_allocated_bytes_original"] is not None:
        assert result["cas_allocated_bytes_original"]["total"] > 0
        assert result["cas_allocated_bytes_after_patch"]["audio"] == result["cas_allocated_bytes_original"]["audio"]
    if result["resources"] is not None:
        assert result["resources"]["parent_high_water_rss_bytes"] > 0
    assert result["repaired_export"]["video_duration_s"] == 0.5
    assert result["repaired_export"]["exact_cfr_packets"]
    assert all(result["verified"].values())


async def test_ingest_profile(tmp_path: Path) -> None:
    from benchmarks.profile_ingest import profile_ingest

    report = await profile_ingest(tmp_path / "profile", MediaProfile(width=96, height=64, fps=24), 6)
    assert report["frames"] == 6
    assert report["profiled_worker_s"] > 0
    assert report["db_registration_s"] >= 0
    assert report["functions"]["video_normalization_total"]["calls"] == 1
    assert report["functions"]["batch_encoding_and_publish"]["calls"] >= 1
    assert report["functions"]["streamed_encoder_write_and_wait"]["calls"] >= 1
    # One hash per decoded video occurrence and one per aligned audio chunk.
    assert report["functions"]["sha256_all_calls"]["calls"] == 12
    assert report["functions"]["frame_identity"]["calls"] == 0
    assert report["functions"]["frame_previews"]["calls"] == report["unique_video_frames"]
    assert len(report["fingerprints"]["manifest"]) == 64


def test_streamed_batch_matches_file_spool(tmp_path: Path) -> None:
    from benchmarks.compare_batch_io import compare_batch_io

    profile = MediaProfile(width=96, height=64, fps=30)
    result = compare_batch_io(tmp_path / "batch", profile, 3)
    assert result["stored_ts_and_jpeg_bytes_identical"]
    assert result["raw_spool_bytes_avoided"] == 3 * profile.rgb_bytes
