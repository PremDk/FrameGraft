"""Validated public data structures and domain exceptions."""
from __future__ import annotations

from typing import Annotated, Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .config import MediaProfile

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]

class FrameGraftError(Exception):
    """An invalid operation or unavailable media object."""

class ConflictError(FrameGraftError):
    """A concurrent update or unresolved merge conflict."""

class HistoryError(FrameGraftError):
    """History failure with a stable code shared by Python, CLI and MCP errors."""
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(f"{code}: {message}")

class RestoreError(FrameGraftError):
    """Invalid restore request or unavailable source media."""
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(f"{code}: {message}")

class RestoreConflictError(ConflictError):
    """The target no longer matches the explicitly reviewed head."""
    code = "restore_stale_head"

    def __init__(self, message: str):
        super().__init__(f"{self.code}: {message}")

class PatchError(FrameGraftError):
    """Invalid patch request, manifest or selected media."""
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(f"{code}: {message}")

class PatchConflictError(ConflictError):
    code = "patch_stale_head"

    def __init__(self, message: str):
        super().__init__(f"{self.code}: {message}")

class BackupError(FrameGraftError):
    """Invalid or unavailable backup/recovery artifact."""
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(f"{code}: {message}")

class BackupReport(BaseModel):
    schema_version: Literal[1] = 1
    operation: Literal["create", "verify", "recover"]
    backup_id: Digest
    path: str
    status: Literal["ok", "incomplete"]
    repositories: int
    commits: int
    branches: int
    media_objects: int
    legacy_objects: int
    payload_bytes: int

class FrameRef(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    frame_hash: Digest
    audio_hash: Digest | None = None

class GenerationMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")
    generator_model: str | None = None
    prompt: str | None = None
    seed: int | None = Field(default=None, ge=-(2**63), le=2**63-1)
    anchor_prev_hash: Digest | None = None
    anchor_next_hash: Digest | None = None

class FrameDetail(BaseModel):
    index: int
    frame: FrameRef
    phash: str
    thumbnail_path: str
    metadata: GenerationMetadata
    qa_score: float | None = None
    consistency_score: float | None = None
    flags: list[str] = Field(default_factory=list)

class DiffHunk(BaseModel):
    """Half-open index ranges; empty ranges are valid for insert/delete."""
    op: Literal["equal", "replace", "insert", "delete"]
    start_a: int
    end_a: int
    start_b: int
    end_b: int
    coarse: bool = False  # True only when the bounded sequence search fell back.


class RepositoryInfo(BaseModel):
    repo_id: str
    name: str
    profile: MediaProfile
    created_at: str

class BranchInfo(BaseModel):
    name: str
    head: Digest
    frame_count: int

class CommitInfo(BaseModel):
    commit_id: Digest
    repo_id: str
    parents: list[Digest]
    author: str
    message: str
    frame_count: int
    created_at: str
    profile: MediaProfile
    duration_seconds: float

class HistoryEntry(BaseModel):
    """Immutable commit summary; intentionally excludes its media manifest."""
    commit_id: Digest
    parents: list[Digest]
    author: str
    message: str
    frame_count: int = Field(ge=0)
    created_at: str

class HistoryPage(BaseModel):
    schema_version: Literal[1] = 1
    repo_id: str
    anchor_commit_id: Digest
    order: Literal["anchor_then_created_at_desc_commit_id_desc"] = "anchor_then_created_at_desc_commit_id_desc"
    commits: list[HistoryEntry]
    next_cursor: str | None = None

class RestoreResult(BaseModel):
    """Versioned result of a non-destructive, explicitly guarded restoration."""
    schema_version: Literal[1] = 1
    operation: Literal["restore_snapshot", "restore_range", "revert_head"]
    repo_id: str
    branch: str
    source_commit_id: Digest
    previous_head: Digest
    commit_id: Digest
    changed: bool
    source_start_idx: int
    source_end_idx: int
    target_start_idx: int
    target_end_idx: int
    frame_count: int = Field(ge=0)

PatchAudioPolicy = Literal["source", "preserve_target"]
MAX_PATCH_RANGE = 1000
PatchIndex = Annotated[int, Field(ge=0, strict=True)]

class PatchManifest(BaseModel):
    """Portable v1 metadata; bound to a single reviewed target in the same repository."""
    model_config = ConfigDict(frozen=True, extra="forbid")
    schema_version: Literal[1]
    patch_id: Digest
    repo_id: str = Field(min_length=1, max_length=128)
    branch: str = Field(min_length=1, max_length=200)
    profile_key: str = Field(min_length=1, max_length=128)
    fps: int = Field(gt=0, le=120, strict=True)
    source_commit_id: Digest
    expected_head: Digest
    source_start_idx: PatchIndex
    source_end_idx: PatchIndex
    target_start_idx: PatchIndex
    target_end_idx: PatchIndex
    audio_policy: PatchAudioPolicy
    frames: tuple[FrameRef, ...] = Field(max_length=MAX_PATCH_RANGE)
    result_frame_count: PatchIndex

    @field_validator("schema_version", mode="before")
    @classmethod
    def require_integer_version(cls, value: object) -> object:
        if type(value) is not int:
            raise ValueError("schema_version must be the integer 1")
        return value

class PatchValidation(BaseModel):
    schema_version: Literal[1] = 1
    patch_id: Digest
    repo_id: str
    branch: str
    expected_head: Digest
    result_frame_count: int = Field(ge=0)
    fps: int
    changed: bool

class PatchApplyResult(PatchValidation):
    commit_id: Digest

class ManifestRange(BaseModel):
    """Ordered frame references for a stable, explicitly identified snapshot."""
    commit_id: Digest
    start_idx: int
    end_idx: int
    total_frames: int
    frames: list[FrameRef]


class IntegrityIssue(BaseModel):
    severity: Literal["error", "warning"]
    code: str
    kind: Literal["repository", "branch", "commit", "metadata", "frames", "thumbs", "audio"]
    object_id: str
    detail: str


class IntegrityReport(BaseModel):
    """Versioned read-only fsck result; incomplete is not a clean bill of health."""
    schema_version: Literal[1] = 1
    repo_id: str
    status: Literal["ok", "incomplete", "corrupt"]
    deep: bool
    branches_checked: int
    commits_checked: int
    reachable_commits: int
    unique_frames: int
    unique_audio: int
    verified_fingerprints: int
    legacy_objects: int
    issue_counts: dict[str, int]
    omitted_issues: int
    issues: list[IntegrityIssue]


class DoctorCheck(BaseModel):
    code: str
    status: Literal["ok", "warning", "error"]
    message: str
    missing: list[str] = Field(default_factory=list)


class DoctorReport(BaseModel):
    """Versioned local preflight; ready is not an integrity or performance guarantee."""
    schema_version: Literal[1] = 1
    status: Literal["ready", "warning", "error"]
    package_version: str | None
    python_version: str
    sqlite_version: str
    mcp_version: str | None
    ffmpeg_version: str | None
    ffprobe_version: str | None
    ffmpeg_path: str | None
    ffprobe_path: str | None
    store_path: str
    store_state: Literal["uninitialized", "ready", "unverified", "invalid"]
    disk_checked_path: str | None
    free_bytes: int | None
    total_bytes: int | None
    min_free_bytes: int | None
    checks: list[DoctorCheck]
