"""Reproducible synthetic media repair benchmark; python -m benchmarks.media --help."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import shutil
import subprocess
import tempfile
from fractions import Fraction
from pathlib import Path
from time import perf_counter
from typing import Any

try:
    import resource
except ImportError:  # e.g. Windows
    resource = None  # type: ignore[assignment]

from framegraft.config import MediaProfile, Settings, SAMPLE_RATE
from framegraft.media import MediaWorker
from framegraft.vcs import FrameGraft

HD_SIZES = {"720p": (1280, 720), "1080p": (1920, 1080)}
UHD_SIZES = {"4k": (3840, 2160), "8k": (7680, 4320)}
RESOLUTIONS = HD_SIZES | UHD_SIZES


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def run(*args: str) -> bytes:
    return subprocess.run(args, check=True, stdout=subprocess.PIPE).stdout


def fixture(settings: Settings, profile: MediaProfile, path: Path, frames: int,
            *, patch: bool = False) -> None:
    """Motion + tone for originals, repeated solid red frames and no audio for patches."""
    duration = f"{frames/profile.fps:.9f}"
    size_rate = f"size={profile.width}x{profile.height}:rate={profile.fps}:duration={duration}"
    source = f"color=red:{size_rate}" if patch else f"testsrc2={size_rate}"
    args = [settings.ffmpeg, "-v", "error", "-nostdin", "-y", "-f", "lavfi", "-i", source]
    if not patch:
        args += ["-f", "lavfi", "-i", f"sine=frequency=997:sample_rate={SAMPLE_RATE}:duration={duration}",
                 "-c:a", "aac", "-b:a", "192k"]
    args += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
             "-threads", "1", str(path)]
    run(*args)


def packet_hashes(settings: Settings, path: Path) -> list[str]:
    # Normalize MP4 encapsulation to Annex B before comparing encoded video payloads.
    raw = run(settings.ffmpeg, "-v", "error", "-i", str(path), "-map", "0:v:0", "-c:v", "copy",
              "-bsf:v", "h264_mp4toannexb", "-f", "framehash", "-hash", "sha256", "-")
    return [line.split(",")[-1].strip() for line in raw.decode().splitlines()
            if line and not line.startswith("#")]


def audio_hash(settings: Settings, path: Path) -> str:
    # Hash decoded AAC, not container bytes or source PCM (AAC is lossy).
    return run(settings.ffmpeg, "-v", "error", "-i", str(path), "-map", "0:a:0",
               "-c:a", "pcm_s16le", "-f", "hash", "-hash", "sha256", "-").decode().strip()


def probe_output(settings: Settings, profile: MediaProfile, path: Path, count: int) -> dict[str, Any]:
    streams = MediaWorker(settings, profile).probe(path)["streams"]
    video = next(s for s in streams if s["codec_type"] == "video")
    audio = next(s for s in streams if s["codec_type"] == "audio")
    expected = Fraction(count, profile.fps)
    require((video["width"], video["height"]) == (profile.width, profile.height), "Wrong output dimensions")
    require(video["codec_name"] == "h264" and audio["codec_name"] == "aac", "Wrong output codecs")
    require(Fraction(video["avg_frame_rate"]) == profile.fps, "Wrong output FPS")
    require(int(video["nb_frames"]) == count, "Wrong output frame count")
    require(int(audio["sample_rate"]) == SAMPLE_RATE and int(audio["channels"]) == 2, "Wrong audio format")
    time_base = Fraction(video["time_base"])
    packets = json.loads(run(settings.ffprobe, "-v", "error", "-select_streams", "v:0", "-show_packets",
                             "-show_entries", "packet=pts,dts,duration", "-of", "json", str(path)))["packets"]
    require(len(packets) == count, "Wrong video packet count")
    for i, packet in enumerate(packets):
        require(int(packet["pts"]) * time_base == int(packet["dts"]) * time_base == Fraction(i, profile.fps),
                f"Incorrect CFR packet timestamp at frame {i}")
        require(int(packet["duration"]) * time_base == Fraction(1, profile.fps),
                f"Incorrect packet duration at frame {i}")
    v_start, a_start = Fraction(video["start_time"]), Fraction(audio["start_time"])
    v_duration = int(video["duration_ts"]) * time_base
    a_duration = int(audio["duration_ts"]) * Fraction(audio["time_base"])
    tolerance = Fraction(1024, SAMPLE_RATE)  # one AAC frame; stream metadata, not perceptual lip sync
    end_skew = a_start + a_duration - v_start - v_duration
    require(v_start == 0 and v_duration == expected, "Wrong video start or duration")
    require(abs(a_start - v_start) <= tolerance and abs(end_skew) <= tolerance,
            "Audio/video stream timing differs by more than one AAC frame")
    # A valid packet table alone does not prove the payload decodes.
    run(settings.ffmpeg, "-v", "error", "-xerror", "-i", str(path), "-map", "0:v:0", "-map", "0:a:0",
        "-f", "null", "-")
    return {"frames": count, "width": video["width"], "height": video["height"],
            "fps": profile.fps, "video_start_s": float(v_start), "video_duration_s": float(v_duration),
            "audio_start_s": float(a_start), "audio_duration_s": float(a_duration),
            "av_start_skew_s": float(a_start - v_start), "av_end_skew_s": float(end_skew),
            "first_video_pts_s": 0.0, "last_video_pts_s": float(Fraction(count-1, profile.fps)),
            "file_bytes": path.stat().st_size, "exact_cfr_packets": True, "decoded_ok": True}


def cas_usage(settings: Settings, profile: MediaProfile) -> tuple[dict[str, int], dict[str, int] | None]:
    """Sum logical file lengths and (where supported) allocated file blocks; not directory overhead."""
    root = settings.objects / profile.key
    logical: dict[str, int] = {}
    allocated: dict[str, int] = {}
    supports_blocks = hasattr(root.stat(), "st_blocks")
    for kind in ("frames", "thumbs", "audio"):
        stats = [p.stat() for p in (root / kind).rglob("*") if p.is_file()]
        logical[kind] = sum(st.st_size for st in stats)
        if supports_blocks:
            allocated[kind] = sum(st.st_blocks * 512 for st in stats)
    return (logical | {"total": sum(logical.values())},
            allocated | {"total": sum(allocated.values())} if supports_blocks else None)


def resource_snapshot() -> dict[str, int] | None:
    """OS lifetime high-water marks and counters, not simultaneous process-tree usage."""
    if resource is None or platform.system() not in ("Linux", "Darwin"):
        return None
    parent = resource.getrusage(resource.RUSAGE_SELF)
    children = resource.getrusage(resource.RUSAGE_CHILDREN)
    rss_scale = 1024 if platform.system() == "Linux" else 1
    return {"parent_high_water_rss_bytes": parent.ru_maxrss * rss_scale,
            "waited_children_high_water_rss_bytes": children.ru_maxrss * rss_scale,
            "parent_input_block_ops": parent.ru_inblock, "parent_output_block_ops": parent.ru_oublock,
            "children_input_block_ops": children.ru_inblock, "children_output_block_ops": children.ru_oublock}


def resource_report(before: dict[str, int] | None, after: dict[str, int] | None) -> dict[str, Any] | None:
    if before is None or after is None:
        return None
    return {"parent_high_water_rss_bytes": after["parent_high_water_rss_bytes"],
            "waited_children_high_water_rss_bytes": after["waited_children_high_water_rss_bytes"],
            "high_water_scope": "process lifetime; cumulative across cases, not combined process-tree RSS",
            "block_ops_scope": "case delta including fixture generation and validation; OS counters, not bytes",
            **{k: after[k] - before[k] for k in after if k.endswith("_block_ops")}}


def machine_info(settings: Settings) -> dict[str, Any]:
    cpu = platform.processor() or platform.machine()
    cpuinfo = Path("/proc/cpuinfo")
    if cpuinfo.is_file():
        cpu = next((line.split(":", 1)[1].strip() for line in cpuinfo.read_text().splitlines()
                    if line.startswith("model name")), cpu)
    cpu_quota = Path("/sys/fs/cgroup/cpu.max")
    memory_limit = Path("/sys/fs/cgroup/memory.max")
    return {"platform": platform.platform(), "python": platform.python_version(), "cpu": cpu,
            "logical_cpus": os.cpu_count(),
            "affinity_cpus": len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else None,
            "cgroup_cpu_max": cpu_quota.read_text().strip() if cpu_quota.is_file() else None,
            "cgroup_memory_max": memory_limit.read_text().strip() if memory_limit.is_file() else None,
            "ffmpeg": run(settings.ffmpeg, "-version").decode().splitlines()[0],
            "ffprobe": run(settings.ffprobe, "-version").decode().splitlines()[0]}


async def benchmark(work: Path, profile: MediaProfile, count: int) -> dict[str, Any]:
    """Run on a fresh store; timings exclude fixture generation and validation probes."""
    require(count >= 6, "At least six frames are needed for a middle patch")
    work.mkdir(parents=True, exist_ok=False)
    settings = Settings(work / "store")
    resources_before = resource_snapshot()
    disk = shutil.disk_usage(work)
    source, patch = work / "source.mp4", work / "patch.mp4"
    before, after = work / "before.mp4", work / "after.mp4"
    patch_count = min(max(2, round(profile.fps / 4)), count - 2)
    start = (count - patch_count) // 2
    end = start + patch_count
    fixture(settings, profile, source, count)
    fixture(settings, profile, patch, patch_count, patch=True)
    source_info = MediaWorker(settings, profile).probe(source)["streams"]
    original_video = next(s for s in source_info if s["codec_type"] == "video")
    original_audio = next(s for s in source_info if s["codec_type"] == "audio")
    require(int(original_video["nb_frames"]) == count, "Fixture frame count is wrong")
    graph = FrameGraft(settings)
    repo = await graph.init_repo("benchmark", profile)
    t = perf_counter()
    original = await graph.ingest_clip(repo, str(source))
    ingest_s = perf_counter() - t
    require(len(original) == count and all(f.audio_hash for f in original), "Original ingest lost frames or audio")
    unique = len({f.frame_hash for f in original})
    require(unique > 1, "Motion fixture unexpectedly has only one frame identity")
    original_sizes, original_allocated = cas_usage(settings, profile)
    t = perf_counter()
    base = await graph.commit_range_edit(repo, "main", "insert", 0, 0, original, "synthetic original")
    original_commit_s = perf_counter() - t
    await graph.create_branch(repo, "repair", base)
    t = perf_counter()
    await graph.export_video(repo, base, str(before))
    export_s = perf_counter() - t
    t = perf_counter()
    replacement = await graph.ingest_clip(repo, str(patch))
    patch_ingest_s = perf_counter() - t
    require(len(replacement) == patch_count and all(f.audio_hash is None for f in replacement),
            "Patch must have the expected number of silent frames")
    require(len({f.frame_hash for f in replacement}) == 1, "Repeated patch frames failed to deduplicate")
    t = perf_counter()
    repaired = await graph.commit_range_edit(repo, "repair", "replace", start, end, replacement,
                                             "synthetic repair", expected_head=base)
    repair_commit_s = perf_counter() - t
    manifest = (await graph.db.resolve(repo, repaired)).frames
    require(manifest[:start] == tuple(original[:start]) and manifest[end:] == tuple(original[end:]),
            "Unchanged frame references differ")
    require([f.audio_hash for f in manifest] == [f.audio_hash for f in original], "Original audio refs changed")
    require((await graph.db.resolve(repo, "main")).commit_id == base, "Repair changed main")
    t = perf_counter()
    await graph.export_video(repo, repaired, str(after))
    repair_export_s = perf_counter() - t
    before_info = probe_output(settings, profile, before, count)
    after_info = probe_output(settings, profile, after, count)
    old_packets, new_packets = packet_hashes(settings, before), packet_hashes(settings, after)
    require(len(old_packets) == len(new_packets) == count, "Wrong number of hashed packets")
    require(old_packets[:start] == new_packets[:start] and old_packets[end:] == new_packets[end:],
            "Encoded video payload changed outside the patch")
    require(all(a != b for a, b in zip(old_packets[start:end], new_packets[start:end], strict=True)),
            "Not all intended patch packets changed")
    require(audio_hash(settings, before) == audio_hash(settings, after), "Decoded exported audio changed")
    patched_sizes, patched_allocated = cas_usage(settings, profile)
    return {"input": {"width": profile.width, "height": profile.height, "fps": profile.fps,
                      "frames": count, "expected_duration_s": count / profile.fps,
                      "source_video_duration_s": float(original_video["duration"]),
                      "source_audio_duration_s": float(original_audio["duration"]),
                      "source_file_bytes": source.stat().st_size, "unique_video_frames": unique,
                      "unique_audio_chunks": len({f.audio_hash for f in original}),
                      "unique_video_ratio": unique/count},
            "patch": {"start_frame": start, "end_frame_exclusive": end, "frames": patch_count,
                      "unique_video_frames": 1, "unchanged_packets_verified": count-patch_count},
            "cas_logical_bytes_original": original_sizes,
            "cas_logical_bytes_after_patch": patched_sizes,
            "cas_allocated_bytes_original": original_allocated,
            "cas_allocated_bytes_after_patch": patched_allocated,
            "scratch_volume": {"total_bytes": disk.total, "free_bytes_at_start": disk.free},
            "resources": resource_report(resources_before, resource_snapshot()),
            "seconds": {"ingest": ingest_s, "original_export": export_s,
                        "patch_ingest": patch_ingest_s, "repaired_export": repair_export_s,
                        "original_commit": original_commit_s, "repair_commit": repair_commit_s},
            "throughput_frames_per_s": {"ingest": count/ingest_s, "original_export": count/export_s,
                                        "repaired_export": count/repair_export_s},
            "original_export": before_info, "repaired_export": after_info,
            "verified": {"unchanged_video_packet_identity": True, "changed_patch_packets": True,
                         "original_audio_refs_preserved": True, "decoded_export_audio_identical": True,
                         "main_unchanged": True}}


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--resolution", choices=(*RESOLUTIONS, "all"), default="all",
                        help="all = HD only; 4k/8k must be explicitly selected")
    parser.add_argument("--fps", choices=("24", "30", "all"), default="all")
    duration = parser.add_mutually_exclusive_group()
    duration.add_argument("--seconds", type=int, default=1, help="Per case; use 60–300 for opt-in longer runs")
    duration.add_argument("--frames", type=int, help="Exact frame count (6+) for short native-resolution smoke tests")
    parser.add_argument("--work-dir", type=Path, default=None, help="Parent for automatically removed temporary data")
    args = parser.parse_args()
    if args.seconds < 1:
        parser.error("--seconds must be positive")
    if args.frames is not None and args.frames < 6:
        parser.error("--frames must be at least 6")
    selected = HD_SIZES if args.resolution == "all" else {args.resolution: RESOLUTIONS[args.resolution]}
    rates = (24, 30) if args.fps == "all" else (int(args.fps),)
    environment = machine_info(Settings(Path(".")))
    for name, (width, height) in selected.items():
        for fps in rates:
            # Each completed case releases its media before the next long workload.
            with tempfile.TemporaryDirectory(prefix=f"framegraft-{name}-{fps}-", dir=args.work_dir) as temp:
                report = await benchmark(Path(temp) / "case", MediaProfile(width=width, height=height, fps=fps),
                                         args.frames if args.frames is not None else args.seconds * fps)
            print(json.dumps({"environment": environment, **report}, sort_keys=True), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
