"""Bounded-memory ingest and stream-copy video export using the FFmpeg CLI."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import wave
from fractions import Fraction
from pathlib import Path
from typing import BinaryIO, Iterable, Sequence

from .cas import CAS, StoredFingerprint, frame_previews, sha256
from .config import CHANNELS, SAMPLE_RATE, SAMPLE_WIDTH, MediaProfile, Settings
from .models import FrameGraftError, FrameRef, GenerationMetadata

FrameRow = tuple[str, str, str, str, GenerationMetadata]

def _run(args: list[str]) -> bytes:
    try:
        result = subprocess.run(args, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except FileNotFoundError as exc:
        raise FrameGraftError(f"Executable not found: {args[0]}") from exc
    except subprocess.CalledProcessError as exc:
        raise FrameGraftError(f"Media command failed: {exc.stderr.decode(errors='replace').strip()}") from exc
    return result.stdout

def _run_streamed(args: list[str], chunks: Iterable[bytes]) -> None:
    """Feed bounded buffers directly to FFmpeg, without joining them or spooling RGB to disk."""
    with tempfile.TemporaryFile() as stderr:
        try:
            proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=stderr)
        except FileNotFoundError as exc:
            raise FrameGraftError(f"Executable not found: {args[0]}") from exc
        assert proc.stdin is not None
        try:
            broken_pipe = False
            try:
                for chunk in chunks:
                    proc.stdin.write(chunk)
                proc.stdin.close()
            except BrokenPipeError:
                broken_pipe = True
            if proc.wait() or broken_pipe:
                stderr.seek(0)
                detail = stderr.read().decode(errors="replace").strip()
                raise FrameGraftError(f"Media command failed: {detail or 'encoder closed its input early'}")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            if not proc.stdin.closed:
                try:
                    proc.stdin.close()
                except BrokenPipeError:
                    pass


def _read_exact(stream: BinaryIO, size: int) -> bytes:
    if size <= 0:
        return b""
    first = stream.read(size)
    # Buffered pipe/file reads normally fill the requested size. Return that
    # buffer directly instead of allocating a bytearray and another full bytes copy.
    if len(first) == size or not first:
        return first
    result = bytearray(first)
    while len(result) < size:
        chunk = stream.read(size - len(result))
        if not chunk:
            break
        result.extend(chunk)
    return bytes(result)

class MediaWorker:
    def __init__(self, settings: Settings, profile: MediaProfile):
        self.settings = settings
        self.profile = profile
        self.cas = CAS(settings, profile)

    def probe(self, path: Path) -> dict:
        return json.loads(_run([self.settings.ffprobe, "-v", "error", "-show_streams",
                                "-show_format", "-of", "json", str(path)]))

    def _ffmpeg(self, *args: str) -> list[str]:
        return [self.settings.ffmpeg, "-hide_banner", "-loglevel", "error",
                "-nostdin", "-y", *args]

    def _batch_command(self, input_source: str, segment_dir: Path) -> list[str]:
        p = self.profile
        # Keep the existing batch boundaries, parameters and independent IDR packets.
        return self._ffmpeg("-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{p.width}x{p.height}",
                          "-r", str(p.fps), "-i", input_source, "-an",
                          "-c:v", "libx264", "-preset", "fast", "-crf", "18",
                          "-pix_fmt", "yuv420p", "-profile:v", "high", "-g", "1",
                          "-keyint_min", "1", "-bf", "0", "-x264-params",
                          "repeat-headers=1:scenecut=0:open-gop=0",
                          "-threads", "1", "-f", "segment", "-segment_format", "mpegts",
                          "-segment_time", f"{1/p.fps:.9f}",
                          "-segment_time_delta", f"{0.5/p.fps:.9f}",
                          "-reset_timestamps", "1", str(segment_dir / "%06d.ts"))

    def _publish_batch(self, batch: dict[str, tuple[bytes, str, bytes]],
                       segment_dir: Path) -> list[StoredFingerprint]:
        segments = sorted(segment_dir.glob("*.ts"))
        if len(segments) != len(batch):
            raise FrameGraftError(f"Expected {len(batch)} one-frame segments, got {len(segments)}")
        fingerprints: list[StoredFingerprint] = []
        for (digest, (_, _, thumb)), segment in zip(batch.items(), segments, strict=True):
            for item in (self.cas.put_fingerprinted("frames", digest, segment.read_bytes()),
                         self.cas.put_fingerprinted("thumbs", digest, thumb)):
                if item is not None:
                    fingerprints.append(item)
            segment.unlink()
        return fingerprints

    def _encode_batch(self, batch: dict[str, tuple[bytes, str, bytes]], work: Path) -> list[StoredFingerprint]:
        if not batch:
            return []
        segment_dir = work / "segments"
        segment_dir.mkdir(exist_ok=True)
        _run_streamed(self._batch_command("pipe:0", segment_dir),
                      (rgb for rgb, _, _ in batch.values()))
        return self._publish_batch(batch, segment_dir)

    @staticmethod
    def _video_origin(streams: list[dict]) -> Fraction:
        """Use the selected video stream's declared start on the source clock."""
        video = next((s for s in streams if s["codec_type"] == "video"), None)
        if video is None or video.get("disposition", {}).get("attached_pic"):
            raise FrameGraftError("Input must contain a timed video stream as its first video")
        sar = video.get("sample_aspect_ratio")
        if sar not in (None, "N/A", "0:1", "1:1"):
            raise FrameGraftError("Non-square source pixels are unsupported; convert to square pixels first")
        try:
            time_base = Fraction(video["time_base"])
            if time_base <= 0:
                raise ValueError("Invalid time base")
            return int(video["start_pts"]) * time_base
        except (KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
            raise FrameGraftError("Selected video stream has no usable start timestamp; remux to a timed container") from exc

    @staticmethod
    def _relative_pts(origin: Fraction) -> str:
        # Both filters see preserved source timestamps (-copyts). Use rational
        # seconds rather than rounded ffprobe start_time or per-stream STARTPTS.
        return f"PTS-round(({origin.numerator}/{origin.denominator})/TB)"

    def _video(self, input_path: Path, meta: GenerationMetadata,
               work: Path, origin: Fraction) -> tuple[list[str], list[FrameRow], list[StoredFingerprint]]:
        p = self.profile
        # Scale to fit and pad (no stretching); normalized RGB24 defines exact identity.
        vf = (f"setpts={self._relative_pts(origin)},fps={p.fps}:start_time=0,"
              f"scale={p.width}:{p.height}:force_original_aspect_ratio=decrease:"
              f"force_divisible_by=2,pad={p.width}:{p.height}:(ow-iw)/2:(oh-ih)/2,"
              "setsar=1,format=rgb24")
        cmd = self._ffmpeg("-copyts", "-i", str(input_path), "-map", "0:v:0", "-an", "-sn", "-dn",
                           "-vf", vf, "-threads", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1")
        digests: list[str] = []
        rows: dict[str, FrameRow] = {}
        batch: dict[str, tuple[bytes, str, bytes]] = {}
        fingerprints: list[StoredFingerprint] = []
        # Bound the RGB batch to ~64 MiB or one native frame, whichever is larger.
        batch_limit = max(1, min(32, (64 * 1024 * 1024) // p.rgb_bytes))
        with tempfile.TemporaryFile() as stderr:
            try:
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=stderr)
            except FileNotFoundError as exc:
                raise FrameGraftError(f"Executable not found: {cmd[0]}") from exc
            assert proc.stdout is not None
            try:
                while rgb := _read_exact(proc.stdout, p.rgb_bytes):
                    if len(rgb) != p.rgb_bytes:
                        raise FrameGraftError("FFmpeg returned a truncated RGB frame")
                    digest = sha256(rgb)
                    digests.append(digest)
                    if digest in rows:
                        continue
                    phash, thumb = frame_previews(rgb, p)
                    frame_path = self.cas.path("frames", digest)
                    thumb_path = self.cas.path("thumbs", digest)
                    rows[digest] = (digest, phash, str(frame_path), str(thumb_path), meta)
                    if not frame_path.is_file() or not thumb_path.is_file():
                        batch[digest] = (rgb, phash, thumb)
                    if len(batch) >= batch_limit:
                        fingerprints.extend(self._encode_batch(batch, work))
                        batch.clear()
                if proc.wait():
                    stderr.seek(0)
                    raise FrameGraftError(f"Video decode failed: {stderr.read().decode(errors='replace')}")
                fingerprints.extend(self._encode_batch(batch, work))
            finally:
                proc.stdout.close()
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
        if not digests:
            raise FrameGraftError("Input has no video frames after normalization")
        return digests, list(rows.values()), fingerprints

    def _audio(self, input_path: Path, count: int, work: Path,
               origin: Fraction, has_audio: bool) -> list[str | None]:
        if not has_audio:
            return [None] * count
        p = self.profile
        raw_path = work / "audio.pcm"
        # Align to the video clock, trimming preceding audio, filling a delayed
        # start with silence and bounding the output to the normalized video.
        _run(self._ffmpeg("-copyts", "-i", str(input_path), "-map", "0:a:0", "-vn",
                          "-af", f"asetpts={self._relative_pts(origin)},aresample=async=1:first_pts=0",
                          "-ac", str(CHANNELS), "-ar", str(SAMPLE_RATE),
                          "-t", f"{count / p.fps:.9f}", "-f", "s16le", str(raw_path)))
        chunks: list[str | None] = []
        with raw_path.open("rb") as source:
            for _ in range(count):
                pcm = _read_exact(source, p.audio_bytes).ljust(p.audio_bytes, b"\0")
                chunks.append(self.cas.put_audio(pcm))
        return chunks

    def ingest(self, input_path: Path, metadata: GenerationMetadata
               ) -> tuple[list[FrameRef], list[FrameRow], list[StoredFingerprint]]:
        input_path = input_path.expanduser().resolve(strict=True)
        if not input_path.is_file():
            raise FrameGraftError("Input must be a local video file")
        streams = self.probe(input_path)["streams"]
        origin = self._video_origin(streams)
        has_audio = any(s["codec_type"] == "audio" for s in streams)
        self.settings.root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="ingest-", dir=self.settings.root) as directory:
            work = Path(directory)
            frames, rows, fingerprints = self._video(input_path, metadata, work, origin)
            audio = self._audio(input_path, len(frames), work, origin, has_audio)
        return [FrameRef(frame_hash=f, audio_hash=a) for f, a in zip(frames, audio, strict=True)], rows, fingerprints

    @staticmethod
    def _concat_path(path: Path) -> str:
        value = path.resolve().as_posix()
        if "\n" in value or "\r" in value:
            raise FrameGraftError("Media paths cannot contain newlines")
        return "'" + value.replace("'", "'\\''") + "'"

    def export(self, frames: Sequence[FrameRef], output_path: Path) -> Path:
        if not frames:
            raise FrameGraftError("Cannot export an empty commit")
        p = self.profile
        output = output_path.expanduser().resolve()
        if output.suffix.lower() != ".mp4":
            raise FrameGraftError("Export path must end in .mp4")
        if output.is_relative_to(self.settings.root.resolve()):
            raise FrameGraftError("Export outside the internal FrameGraft storage directory")
        output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="export-", dir=self.settings.root) as directory:
            work = Path(directory)
            script = work / "frames.ffconcat"
            with script.open("w", encoding="utf-8", newline="\n") as f:
                f.write("ffconcat version 1.0\n")
                for frame in frames:
                    path = self.cas.require("frames", frame.frame_hash)
                    f.write(f"file {self._concat_path(path)}\nduration {1/p.fps:.9f}\n")
            args = ["-f", "concat", "-safe", "0", "-i", str(script)]
            has_audio = any(frame.audio_hash is not None for frame in frames)
            if has_audio:
                audio_path = work / "audio.wav"
                with wave.open(str(audio_path), "wb") as audio:
                    audio.setnchannels(CHANNELS)
                    audio.setsampwidth(SAMPLE_WIDTH)
                    audio.setframerate(SAMPLE_RATE)
                    for frame in frames:
                        pcm = self.cas.read_audio(frame.audio_hash) if frame.audio_hash else bytes(p.audio_bytes)
                        audio.writeframesraw(pcm)
                args += ["-i", str(audio_path)]
            # Rebuild exact CFR packet timestamps to avoid concat duration rounding drift.
            # setts touches timestamps only; the encoded H.264 payload is stream-copied.
            args += ["-map", "0:v:0", "-c:v", "copy", "-video_track_timescale", str(p.fps * 1000),
                     "-bsf:v", f"setts=pts=round(N/({p.fps}*TB)):dts=round(N/({p.fps}*TB)):duration=round(1/({p.fps}*TB))"]
            if has_audio:
                args += ["-map", "1:a:0", "-c:a", "aac", "-b:a", "192k"]
            else:
                args += ["-an"]
            # Atomic publication: previous export is untouched on failure.
            fd, name = tempfile.mkstemp(dir=output.parent, suffix=".mp4", prefix=".framegraft-")
            os.close(fd)
            staged = Path(name)
            try:
                _run(self._ffmpeg(*args, "-movflags", "+faststart", str(staged)))
                os.replace(staged, output)
            finally:
                staged.unlink(missing_ok=True)
        return output
