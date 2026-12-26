"""Immutable sharded file storage, normalized RGB identity and perceptual hashes."""
from __future__ import annotations

import hashlib
import io
import os
import re
import tempfile
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import imagehash
from PIL import Image

from .config import CHANNELS, SAMPLE_RATE, SAMPLE_WIDTH, MediaProfile, Settings
from .models import FrameGraftError

Kind = Literal["frames", "thumbs", "audio"]
_SUFFIX = {"frames": ".ts", "thumbs": ".jpg", "audio": ".wav"}

@dataclass(frozen=True, slots=True)
class StoredFingerprint:
    """Checksum of the published encoded bytes, not the normalized RGB identity."""
    kind: Literal["frames", "thumbs"]
    digest: str
    stored_sha256: str
    size: int

def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()

def frame_previews(rgb: bytes, profile: MediaProfile) -> tuple[str, bytes]:
    """Compute canonical pHash and JPEG preview without re-hashing already identified RGB."""
    if len(rgb) != profile.rgb_bytes:
        raise FrameGraftError("Invalid RGB24 frame size")
    img = Image.frombytes("RGB", (profile.width, profile.height), rgb)
    perceptual = str(imagehash.phash(img, hash_size=8))
    img.thumbnail((512, 512), Image.Resampling.LANCZOS)
    thumb = io.BytesIO()
    img.save(thumb, "JPEG", quality=88, optimize=False)
    return perceptual, thumb.getvalue()

def frame_identity(rgb: bytes, profile: MediaProfile) -> tuple[str, str, bytes]:
    """Return exact normalized source identity and its unchanged preview metadata."""
    perceptual, thumb = frame_previews(rgb, profile)
    return sha256(rgb), perceptual, thumb

def wav_bytes(pcm: bytes, profile: MediaProfile) -> bytes:
    if len(pcm) != profile.audio_bytes:
        raise FrameGraftError("Invalid frame-aligned PCM chunk size")
    out = io.BytesIO()
    with wave.open(out, "wb") as audio:
        audio.setnchannels(CHANNELS)
        audio.setsampwidth(SAMPLE_WIDTH)
        audio.setframerate(SAMPLE_RATE)
        audio.writeframes(pcm)
    return out.getvalue()

class CAS:
    def __init__(self, settings: Settings, profile: MediaProfile):
        self.root = settings.objects / profile.key
        self.profile = profile

    def path(self, kind: Kind, digest: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise FrameGraftError("Invalid SHA-256 digest")
        return self.root / kind / digest[:2] / digest[2:4] / (digest + _SUFFIX[kind])

    def put(self, kind: Kind, digest: str, data: bytes) -> Path:
        """Publish complete files atomically; concurrent identical writes are safe."""
        return self.publish(kind, digest, data)[0]

    def publish(self, kind: Kind, digest: str, data: bytes) -> tuple[Path, bool]:
        """Return the object path and whether this writer won the atomic publication."""
        if not data:
            raise FrameGraftError("Cannot store empty media object")
        target = self.path(kind, digest)
        if target.is_file():
            return target, False
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(dir=target.parent, prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
            # Atomic no-clobber publication on the same filesystem.
            try:
                os.link(temp, target)
            except FileExistsError:
                return target, False
        finally:
            Path(temp).unlink(missing_ok=True)
        return target, True

    def put_fingerprinted(self, kind: Literal["frames", "thumbs"], digest: str,
                          data: bytes) -> StoredFingerprint | None:
        # Never hash an already existing file and bless it as an original.
        _, published = self.publish(kind, digest, data)
        if published:
            return StoredFingerprint(kind, digest, hashlib.sha256(data).hexdigest(), len(data))
        return None

    def require(self, kind: Kind, digest: str) -> Path:
        target = self.path(kind, digest)
        if not target.is_file():
            raise FrameGraftError(f"Missing {kind} object {digest}")
        return target

    def put_audio(self, pcm: bytes) -> str:
        digest = sha256(pcm)
        self.put("audio", digest, wav_bytes(pcm, self.profile))
        return digest

    def read_audio(self, digest: str) -> bytes:
        with wave.open(str(self.require("audio", digest)), "rb") as audio:
            if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate(),
                audio.getnframes()) != (CHANNELS, SAMPLE_WIDTH, SAMPLE_RATE, self.profile.samples_per_frame):
                raise FrameGraftError(f"Invalid audio object {digest}")
            pcm = audio.readframes(audio.getnframes())
        if sha256(pcm) != digest:
            raise FrameGraftError(f"Corrupt audio object {digest}")
        return pcm
