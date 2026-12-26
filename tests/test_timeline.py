"""Small source-timeline fixtures, independent of performance benchmarks."""
import hashlib
import json
import shutil
import struct
import subprocess
from fractions import Fraction
from pathlib import Path

import pytest

from framegraft.config import MediaProfile, Settings
from framegraft.media import MediaWorker
from framegraft.models import FrameGraftError, GenerationMetadata

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
                                reason="FFmpeg and ffprobe required")


def ffmpeg(*args: str) -> bytes:
    return subprocess.check_output(["ffmpeg", "-v", "error", "-y", *args])


def ffprobe(path: Path, *args: str) -> dict:
    return json.loads(subprocess.check_output(["ffprobe", "-v", "error",
                                               *args, "-of", "json", str(path)]))


def packet_hashes(path: Path) -> list[str]:
    data = ffprobe(path, "-select_streams", "v:0", "-show_packets", "-show_data_hash", "sha256")
    return [p["data_hash"] for p in data["packets"]]


def assert_cfr(path: Path, profile: MediaProfile, count: int, audio: bool) -> None:
    info = ffprobe(path, "-show_streams")
    streams = info["streams"]
    video = streams[0]
    duration = Fraction(count, profile.fps)
    assert (video["width"], video["height"]) == (profile.width, profile.height)
    # Raw RGB input to x264 may leave SAR unspecified (square by convention).
    assert video.get("sample_aspect_ratio", "1:1") in ("1:1", "N/A")
    assert Fraction(video["time_base"]) * int(video["duration_ts"]) == duration
    assert Fraction(video["avg_frame_rate"]) == profile.fps
    tb = Fraction(video["time_base"])
    packets = ffprobe(path, "-select_streams", "v:0", "-show_packets")["packets"]
    assert len(packets) == count
    assert [int(p["pts"]) * tb for p in packets] == [Fraction(i, profile.fps) for i in range(count)]
    assert all(int(p["dts"]) == int(p["pts"]) and int(p["duration"]) * tb == Fraction(1, profile.fps)
               for p in packets)
    if audio:
        stream = streams[1]
        assert stream["codec_type"] == "audio"
        assert int(stream["start_pts"]) == 0
        assert Fraction(stream["time_base"]) * int(stream["duration_ts"]) == duration
        assert int(stream["sample_rate"]) == 48000 and stream["channels"] == 2
    else:
        assert len(streams) == 1


@pytest.mark.parametrize(("audio_start", "audio_duration", "samples"), [
    ("0", "1.5", [6554, 9830, 13107, 16384]),  # Video starts after audio; trim both ends.
    ("0.5", "0.5", [0, 3277, 6554, 0]),    # Audio starts late and ends early; pad both ends.
])
def test_offset_audio_and_portrait_export(tmp_path: Path, audio_start: str,
                                          audio_duration: str, samples: list[int]) -> None:
    clip = tmp_path / "offset.mkv"
    # Lossless, per-quarter-second PCM steps expose allocation to the wrong frame,
    # even when the output audio duration happens to be exactly correct.
    ffmpeg("-itsoffset", "0.25", "-f", "lavfi", "-i", "testsrc2=s=64x96:r=4:d=1",
           "-itsoffset", audio_start, "-f", "lavfi", "-i",
           f"aevalsrc=0.1+0.1*floor(t*4)|0.1+0.1*floor(t*4):s=48000:d={audio_duration}",
           "-c:v", "ffv1", "-c:a", "pcm_s16le", str(clip))
    streams = ffprobe(clip, "-show_streams")["streams"]
    assert Fraction(streams[0]["start_time"]) == Fraction(1, 4)
    assert Fraction(streams[1]["start_time"]) == Fraction(audio_start)
    profile = MediaProfile(fps=4, width=96, height=64)
    worker = MediaWorker(Settings(tmp_path / "store"), profile)
    frames, _, _ = worker.ingest(clip, GenerationMetadata())
    assert len(frames) == 4
    for frame, sample in zip(frames, samples, strict=True):
        assert frame.audio_hash is not None
        pcm = worker.cas.read_audio(frame.audio_hash)
        assert pcm == struct.pack("<h", sample) * (profile.samples_per_frame * 2)
    output = worker.export(frames, tmp_path / "output.mp4")
    assert_cfr(output, profile, 4, audio=True)
    # Compare the first export's H.264 payloads against a direct stream-copy
    # extraction of its stored TS frames, normalized to Annex B.
    def annexb_hashes(path: Path) -> list[str]:
        raw = ffmpeg("-i", str(path), "-map", "0:v", "-c:v", "copy",
                     "-bsf:v", "h264_mp4toannexb", "-f", "framehash", "-")
        return [line.split(",")[-1].strip() for line in raw.decode().splitlines() if not line.startswith("#")]
    assert annexb_hashes(output) == [
        annexb_hashes(worker.cas.require("frames", f.frame_hash))[0] for f in frames]
    raw = ffmpeg("-i", str(output), "-map", "0:v:0", "-frames:v", "1",
                 "-f", "rawvideo", "-pix_fmt", "rgb24", "-")
    assert len(raw) == profile.rgb_bytes
    # 2:3 portrait fits into 96x64 at about 42x64; black pillars, no stretch.
    def columns(x: int) -> bytes:
        return b"".join(raw[y*96*3+x*3:y*96*3+x*3+3] for y in range(64))
    assert max(columns(10) + columns(85)) <= 8
    assert max(columns(48)) >= 100


def test_vfr_frame_selection(tmp_path: Path) -> None:
    clip = tmp_path / "vfr.mkv"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=s=64x64:r=8:d=1",
           "-vf", r"select=eq(n\,0)+eq(n\,1)+eq(n\,4)+eq(n\,7)",
           "-fps_mode", "vfr", "-c:v", "ffv1", str(clip))
    pts = ffprobe(clip, "-select_streams", "v:0", "-show_packets")["packets"]
    assert [Fraction(p["pts_time"]) for p in pts] == [
        Fraction(0), Fraction(1, 8), Fraction(1, 2), Fraction(7, 8)]
    profile = MediaProfile(fps=8, width=64, height=64)
    # Decode the unresampled source directly: four distinct RGB reference frames.
    raw = ffmpeg("-i", str(clip), "-map", "0:v:0", "-fps_mode", "passthrough",
                 "-f", "rawvideo", "-pix_fmt", "rgb24", "-")
    assert len(raw) == 4 * profile.rgb_bytes
    hashes = [hashlib.sha256(raw[i:i+profile.rgb_bytes]).hexdigest()
              for i in range(0, len(raw), profile.rgb_bytes)]
    assert len(set(hashes)) == 4
    worker = MediaWorker(Settings(tmp_path / "store"), profile)
    frames, _, _ = worker.ingest(clip, GenerationMetadata())
    assert [f.frame_hash for f in frames] == [hashes[i] for i in [0, 1, 1, 1, 2, 2, 2, 3]]
    assert all(f.audio_hash is None for f in frames)
    output = worker.export(frames, tmp_path / "vfr-cfr.mp4")
    assert_cfr(output, profile, 8, audio=False)
    hashes = packet_hashes(output)
    assert hashes[1] == hashes[2] == hashes[3]
    assert hashes[4] == hashes[5] == hashes[6]


def test_reject_anamorphic_source(tmp_path: Path) -> None:
    clip = tmp_path / "anamorphic.mkv"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=s=64x64:r=4:d=0.25",
           "-vf", "setsar=2/1", "-c:v", "ffv1", str(clip))
    worker = MediaWorker(Settings(tmp_path / "store"), MediaProfile(width=64, height=64))
    with pytest.raises(FrameGraftError, match="Non-square source pixels"):
        worker.ingest(clip, GenerationMetadata())


def test_reject_video_without_start_timestamp() -> None:
    with pytest.raises(FrameGraftError, match="no usable start timestamp"):
        MediaWorker._video_origin([{"codec_type": "video", "time_base": "1/1000"}])
