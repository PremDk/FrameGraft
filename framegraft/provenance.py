"""Metadata-only occurrence receipt foundation; not yet wired to the store."""
from __future__ import annotations

import hashlib
from collections.abc import Sequence
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .db import Commit, canonical_json, make_commit
from .models import FrameGraftError, Digest, FrameRef

Index = Annotated[int, Field(strict=True, ge=0, le=2**63 - 1)]
Operation = Literal["insert", "replace", "delete", "restore_range", "restore_snapshot",
                    "revert_head", "apply_patch"]
AudioPolicy = Literal["supplied", "preserve_missing", "source", "preserve_target"]
MAX_PROVENANCE_RANGE = 1000


class ReceiptPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: Literal[1] = 1
    repo_id: str = Field(min_length=1, max_length=128)
    result_commit_id: Digest
    parent_commit_id: Digest
    operation: Operation
    target_start: Index
    target_end: Index
    replacement_count: Index
    source_commit_id: Digest | None = None
    source_start: Index | None = None
    audio_policy: AudioPolicy
    reviewed_patch_id: Digest | None = None

    @field_validator("schema_version", mode="before")
    @classmethod
    def integer_version(cls, value: object) -> object:
        if type(value) is not int:
            raise ValueError("schema_version must be integer 1")
        return value

    @model_validator(mode="after")
    def check_operation(self) -> ReceiptPayload:
        if self.result_commit_id in (self.parent_commit_id, self.source_commit_id):
            raise ValueError("Receipt cannot refer to its result as an immediate source")
        if self.target_end < self.target_start:
            raise ValueError("Reversed target range")
        changed = self.target_end - self.target_start
        added = self.replacement_count
        if self.operation in ("insert", "replace", "delete"):
            if self.source_commit_id is not None or self.source_start is not None or self.reviewed_patch_id is not None:
                raise ValueError("Direct edit has no pinned source occurrence or patch")
            if self.audio_policy not in ("supplied", "preserve_missing"):
                raise ValueError("Invalid direct-edit audio policy")
            if (self.operation == "insert" and (changed != 0 or added == 0)
                    or self.operation == "delete" and (changed == 0 or added != 0)
                    or self.operation == "replace" and (changed == 0 or added == 0)):
                raise ValueError("Invalid direct-edit extent")
            if self.audio_policy == "preserve_missing" and (self.operation != "replace" or added != changed):
                raise ValueError("Preserve-missing applies only to equal-length replacement")
        else:
            if self.source_commit_id is None or self.source_start is None:
                raise ValueError("Pinned source occurrence required")
            if self.operation == "apply_patch":
                if self.reviewed_patch_id is None or self.audio_policy not in ("source", "preserve_target"):
                    raise ValueError("Reviewed patch ID and valid audio policy required")
                if self.audio_policy == "preserve_target" and added != changed:
                    raise ValueError("Target audio policy requires equal lengths")
            elif self.reviewed_patch_id is not None or self.audio_policy != "source":
                raise ValueError("Restoration requires exact source refs without a patch ID")
            if self.operation in ("restore_range", "apply_patch") and max(changed, added) > 1000:
                raise ValueError("Bounded source/target selection exceeds 1000")
        return self


class SpliceReceipt(ReceiptPayload):
    receipt_id: Digest

    @model_validator(mode="after")
    def check_digest(self) -> SpliceReceipt:
        if self.receipt_id != _receipt_digest(self.model_dump(mode="json", exclude={"receipt_id"})):
            raise ValueError("Receipt checksum mismatch")
        return self


def _receipt_digest(payload: dict) -> str:
    return hashlib.sha256(canonical_json(payload).encode()).hexdigest()


def seal(payload: ReceiptPayload) -> SpliceReceipt:
    data = payload.model_dump(mode="json")
    return SpliceReceipt(**data, receipt_id=_receipt_digest(data))


class OccurrenceSpan(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    output_start: Index
    output_end: Index
    kind: Literal["inherited", "copied", "supplied"]
    source_commit_id: Digest | None = None
    source_start: Index | None = None


def _require_identity(commit: Commit) -> None:
    if make_commit(commit.repo_id, commit.parents, commit.author, commit.message, commit.frames).commit_id != commit.commit_id:
        raise FrameGraftError("Provenance requires canonical commit identities")


def verify(receipt: SpliceReceipt, parent: Commit, result: Commit,
           source: Commit | None = None) -> None:
    """Verify the asserted one-step mapping against supplied immutable snapshots.

    Supplied replacement refs have no known source occurrence. This cannot
    certify external clip origin or prove which operation happened historically.
    """
    receipt = SpliceReceipt.model_validate(receipt.model_dump())
    for commit in (parent, result, *(() if source is None else (source,))):
        _require_identity(commit)
        if commit.repo_id != receipt.repo_id:
            raise FrameGraftError("Receipt commit belongs to a different repository")
    if (receipt.parent_commit_id != parent.commit_id or receipt.result_commit_id != result.commit_id
            or result.parents != (parent.commit_id,)):
        raise FrameGraftError("Receipt does not bind the result and its sole parent")
    start, end, n = receipt.target_start, receipt.target_end, receipt.replacement_count
    if end > len(parent.frames) or len(result.frames) != len(parent.frames) - (end - start) + n:
        raise FrameGraftError("Receipt range or result count differs from immutable snapshots")
    if result.frames == parent.frames:
        raise FrameGraftError("Unchanged snapshots do not create occurrence receipts")
    replacement = result.frames[start:start + n]
    if (parent.frames[:start] != result.frames[:start]
            or parent.frames[end:] != result.frames[start + n:]):
        raise FrameGraftError("Receipt would change untouched prefix or suffix")
    if receipt.source_commit_id is None:
        if source is not None:
            raise FrameGraftError("Direct edit receipt cannot claim a source snapshot")
        return
    if source is None or source.commit_id != receipt.source_commit_id or receipt.source_start is None:
        raise FrameGraftError("Receipt requires its exact pinned source snapshot")
    ss = receipt.source_start
    if ss + n > len(source.frames):
        raise FrameGraftError("Receipt source range outside immutable snapshot")
    if receipt.operation in ("restore_snapshot", "revert_head"):
        if (start, end, ss, n) != (0, len(parent.frames), 0, len(source.frames)):
            raise FrameGraftError("Whole snapshot restoration must select complete timelines")
        if receipt.operation == "revert_head" and source.commit_id not in parent.parents:
            raise FrameGraftError("Revert must select a direct parent")
    selected = source.frames[ss:ss + n]
    if receipt.audio_policy == "preserve_target":
        selected = tuple(FrameRef(frame_hash=f.frame_hash, audio_hash=old.audio_hash)
                         for f, old in zip(selected, parent.frames[start:end], strict=True))
    if replacement != selected:
        raise FrameGraftError("Receipt replacement differs from the explicit source/audio policy")


def project(receipt: SpliceReceipt, parent_count: int, result_count: int,
            start: int, end: int) -> list[OccurrenceSpan]:
    """Project a verified receipt into at most three immediate video-source spans.

    Persistence must verify the receipt before publishing it; read-time counts
    and receipt digest are checked separately. No manifest or CAS access here.
    """
    receipt = SpliceReceipt.model_validate(receipt.model_dump())
    if (any(type(value) is not int or not 0 <= value <= 2**63 - 1 for value in (parent_count, result_count, start, end))
            or not 0 <= start <= end <= result_count or end - start > MAX_PROVENANCE_RANGE):
        raise FrameGraftError("Invalid or oversized occurrence range")
    a, b, n = receipt.target_start, receipt.target_end, receipt.replacement_count
    if b > parent_count or result_count != parent_count - (b - a) + n:
        raise FrameGraftError("Receipt count inconsistent with stored summaries")
    spans: list[OccurrenceSpan] = []

    def emit(lo: int, hi: int, kind: Literal["inherited", "copied", "supplied"],
             source_id: str | None, source_index: int | None) -> None:
        clipped_lo, clipped_hi = max(lo, start), min(hi, end)
        if clipped_lo < clipped_hi:
            spans.append(OccurrenceSpan(output_start=clipped_lo, output_end=clipped_hi, kind=kind,
                source_commit_id=source_id,
                source_start=None if source_index is None else source_index + clipped_lo - lo))

    emit(0, a, "inherited", receipt.parent_commit_id, 0)
    if receipt.source_commit_id is None:
        emit(a, a + n, "supplied", None, None)
    else:
        emit(a, a + n, "copied", receipt.source_commit_id, receipt.source_start)
    emit(a + n, result_count, "inherited", receipt.parent_commit_id, b)
    return spans


class ReceiptChoice(BaseModel):
    status: Literal["recorded", "untracked", "ambiguous"]
    receipt: SpliceReceipt | None = None


def choose_receipt(repo_id: str, result_commit_id: str,
                   candidates: Sequence[SpliceReceipt]) -> ReceiptChoice:
    """Select only unique evidence from an indexed, at-most-two-row lookup.

    A caller-selected receipt must be queried by its exact ID before calling
    this helper. Multiple distinct receipts never produce a preferred mapping.
    """
    if len(candidates) > 2:
        raise FrameGraftError("Expected at most two receipt candidates")
    unique = {}
    for item in candidates:
        item = SpliceReceipt.model_validate(item.model_dump())
        if (item.repo_id, item.result_commit_id) != (repo_id, result_commit_id):
            raise FrameGraftError("Receipt candidate belongs to a different snapshot")
        unique[item.receipt_id] = item
    if not unique:
        return ReceiptChoice(status="untracked")
    if len(unique) > 1:
        return ReceiptChoice(status="ambiguous")
    return ReceiptChoice(status="recorded", receipt=next(iter(unique.values())))
