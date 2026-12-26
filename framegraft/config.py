"""Canonical media settings and local storage configuration."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, model_validator

SAMPLE_RATE = 48_000
CHANNELS = 2
SAMPLE_WIDTH = 2
ENCODING_VERSION = "h264-intra-v1"

class MediaProfile(BaseModel):
    """A repository's immutable encoding contract; integer frame rates only."""
    model_config = ConfigDict(frozen=True, extra="forbid")
    fps: int = Field(default=24, gt=0, le=120, strict=True)
    width: int = Field(default=1280, ge=16, le=7680, strict=True)
    height: int = Field(default=720, ge=16, le=4320, strict=True)

    @model_validator(mode="after")
    def validate_media(self) -> MediaProfile:
        if self.width % 2 or self.height % 2:
            raise ValueError("yuv420p requires even dimensions")
        if SAMPLE_RATE % self.fps:
            raise ValueError("FPS must divide 48000 for exact audio alignment")
        return self

    @property
    def samples_per_frame(self) -> int:
        return SAMPLE_RATE // self.fps

    @property
    def rgb_bytes(self) -> int:
        return self.width * self.height * 3

    @property
    def audio_bytes(self) -> int:
        return self.samples_per_frame * CHANNELS * SAMPLE_WIDTH

    @property
    def key(self) -> str:
        return f"{ENCODING_VERSION}-{self.width}x{self.height}-{self.fps}fps"

@dataclass(frozen=True, slots=True)
class Settings:
    root: Path
    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"

    @classmethod
    def from_env(cls) -> Settings:
        return cls(
            Path(os.environ.get("FRAMEGRAFT_HOME", ".framegraft")).expanduser().resolve(),
            os.environ.get("FRAMEGRAFT_FFMPEG", "ffmpeg"),
            os.environ.get("FRAMEGRAFT_FFPROBE", "ffprobe"),
        )

    @property
    def database(self) -> Path:
        return self.root / "framegraft.sqlite3"

    @property
    def objects(self) -> Path:
        return self.root / "objects"
