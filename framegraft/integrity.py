"""Repository-scoped, non-mutating integrity audit (report schema v1)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import shutil
import struct
import wave
from collections import Counter, defaultdict, deque
from pathlib import Path
from typing import Literal

import aiosqlite
from PIL import Image

from .cas import CAS, Kind
from .config import MediaProfile, Settings
from .db import make_commit
from .media import _run
from .models import FrameGraftError, FrameRef, GenerationMetadata, IntegrityIssue, IntegrityReport

IssueKind = Literal["repository", "branch", "commit", "metadata", "frames", "thumbs", "audio"]
Fingerprint = tuple[str, int]


class _Audit:
    def __init__(self, repo_id: str, deep: bool):
        self.repo_id = repo_id
        self.deep = deep
        self.issues: list[IntegrityIssue] = []
        self.counts: Counter[str] = Counter()
        self.errors = 0
        self.legacy = 0
        self.verified = 0

    def add(self, code: str, kind: IssueKind, identity: str, detail: str,
            severity: Literal["error", "warning"] = "error") -> None:
        self.counts[code] += 1
        self.errors += severity == "error"
        # Keep the machine-readable response bounded even for large damaged stores.
        issue = IntegrityIssue(severity=severity, code=code, kind=kind,
                               object_id=identity, detail=detail)
        if len(self.issues) < 100:
            self.issues.append(issue)
        elif severity == "error":
            # Prioritize actual corruption over legacy warnings in the bounded list.
            warning = next((i for i in range(len(self.issues)-1, -1, -1)
                            if self.issues[i].severity == "warning"), None)
            if warning is not None:
                self.issues[warning] = issue

    def report(self, branches: int, commits: int, reachable: int,
               frames: int, audio: int) -> IntegrityReport:
        return IntegrityReport(repo_id=self.repo_id, deep=self.deep,
            status="corrupt" if self.errors else "incomplete" if self.legacy else "ok",
            branches_checked=branches, commits_checked=commits, reachable_commits=reachable,
            unique_frames=frames, unique_audio=audio, verified_fingerprints=self.verified,
            legacy_objects=self.legacy, issue_counts=dict(sorted(self.counts.items())),
            omitted_issues=sum(self.counts.values()) - len(self.issues), issues=self.issues)


async def _rows(conn: aiosqlite.Connection, query: str, params: tuple = ()) -> list[aiosqlite.Row]:
    async with conn.execute(query, params) as cursor:
        return await cursor.fetchall()


def _graph_checks(audit: _Audit, parents: dict[str, tuple[str, ...]],
                  branches: list[aiosqlite.Row]) -> int:
    if not any(b["branch_name"] == "main" for b in branches):
        audit.add("missing_main", "repository", audit.repo_id, "Repository has no main branch")
    pending: list[str] = []
    for branch in branches:
        head = branch["head_commit_id"]
        if head not in parents:
            audit.add("invalid_branch_head", "branch", branch["branch_name"],
                      "Head does not identify a commit in this repository")
        else:
            pending.append(head)
    children: dict[str, list[str]] = defaultdict(list)
    indegree = dict.fromkeys(parents, 0)
    roots = []
    for commit, links in parents.items():
        if not links:
            roots.append(commit)
        if len(links) != len(set(links)):
            audit.add("duplicate_parent", "commit", commit, "Commit has duplicate parent links")
        for parent in set(links):
            if parent not in parents:
                audit.add("invalid_parent", "commit", commit, f"Parent {parent} is absent from this repository")
            else:
                children[parent].append(commit)
                indegree[commit] += 1
    expected_root = make_commit(audit.repo_id, (), "system", "Initialize repository", ()).commit_id
    if roots != [expected_root]:
        audit.add("invalid_root", "repository", audit.repo_id, "Expected exactly the canonical initial commit")
    ready = deque(c for c, count in indegree.items() if count == 0)
    processed = 0
    while ready:
        commit = ready.popleft()
        processed += 1
        for child in children[commit]:
            indegree[child] -= 1
            if indegree[child] == 0:
                ready.append(child)
    if processed != len(parents):
        audit.add("commit_cycle", "repository", audit.repo_id, "Commit parent graph contains a cycle")
    reachable: set[str] = set()
    while pending:
        commit = pending.pop()
        if commit in reachable or commit not in parents:
            continue
        reachable.add(commit)
        pending.extend(parents[commit])
    return len(reachable)


def _metadata(audit: _Audit, cas: CAS, row: aiosqlite.Row) -> None:
    digest = row["frame_hash"]
    try:
        if not re.fullmatch(r"[0-9a-f]{16}", row["phash"]):
            raise ValueError("invalid perceptual hash")
        GenerationMetadata.model_validate_json(row["metadata_json"])
        flags = json.loads(row["artifact_flags_json"])
        if not isinstance(flags, list) or not all(isinstance(f, str) for f in flags):
            raise ValueError("invalid artifact flags")
        for score in (row["qa_score"], row["character_consistency_score"]):
            if score is not None and not 0 <= score <= 1:
                raise ValueError("invalid QA score")
        for column, kind in (("storage_path", "frames"), ("thumb_path", "thumbs")):
            # Stored absolute paths may predate moving/restoring the whole store.
            # Compare only the profile/kind/shard/name, and never open these paths.
            if Path(row[column]).parts[-5:] != cas.path(kind, digest).parts[-5:]:
                raise ValueError("invalid stored object path")
    except (ValueError, TypeError, FrameGraftError) as exc:
        audit.add("invalid_frame_metadata", "metadata", digest, str(exc))


async def _snapshot(conn: aiosqlite.Connection, audit: _Audit, settings: Settings
                    ) -> tuple[CAS, int, int, int, set[str], set[str], dict[tuple[str, str], Fingerprint]]:
    repo = await _rows(conn, "SELECT fps,width,height FROM repositories WHERE repo_id=?", (audit.repo_id,))
    if not repo:
        raise FrameGraftError(f"Unknown repository: {audit.repo_id}")
    cas = CAS(settings, MediaProfile(**dict(repo[0])))
    branches = await _rows(conn, "SELECT branch_name,head_commit_id FROM branches WHERE repo_id=? ORDER BY branch_name",
                           (audit.repo_id,))
    parents: dict[str, tuple[str, ...]] = {}
    videos: set[str] = set()
    audio: set[str] = set()
    # Read one manifest at a time from a consistent SQLite read transaction.
    async with conn.execute("SELECT * FROM commits WHERE repo_id=? ORDER BY commit_id",
                            (audit.repo_id,)) as cursor:
        async for row in cursor:
            identity = row["commit_id"]
            links = tuple(p for p in (row["parent_commit_id"], row["second_parent_id"]) if p is not None)
            parents[identity] = links
            if row["parent_commit_id"] is None and row["second_parent_id"] is not None:
                audit.add("invalid_parent_order", "commit", identity, "Second parent without first parent")
            try:
                manifest = json.loads(row["manifest_json"])
                if not isinstance(manifest, list):
                    raise ValueError("manifest must be a list")
                frames = [FrameRef.model_validate(ref) for ref in manifest]
                if row["frame_count"] != len(frames):
                    audit.add("frame_count_mismatch", "commit", identity, "Stored frame count differs from manifest")
                calculated = make_commit(audit.repo_id, links, row["author_agent"], row["message"], frames)
                if calculated.commit_id != identity:
                    audit.add("commit_hash_mismatch", "commit", identity, "Canonical commit hash differs from its ID")
                videos.update(f.frame_hash for f in frames)
                audio.update(f.audio_hash for f in frames if f.audio_hash is not None)
            except (ValueError, TypeError):
                audit.add("invalid_manifest", "commit", identity, "Manifest cannot be parsed as frame references")
    reachable = _graph_checks(audit, parents, branches)
    fingerprints: dict[tuple[str, str], Fingerprint] = {}
    has_fingerprints = bool(await _rows(conn,
        "SELECT name FROM sqlite_master WHERE type='table' AND name='object_fingerprints'"))
    hashes = sorted(videos)
    for offset in range(0, len(hashes), 500):
        chunk = hashes[offset:offset+500]
        marks = ",".join("?" for _ in chunk)
        rows = await _rows(conn, f"SELECT * FROM frame_metadata WHERE repo_id=? AND frame_hash IN ({marks})",
                           (audit.repo_id, *chunk))
        found = {r["frame_hash"] for r in rows}
        for missing in sorted(set(chunk) - found):
            audit.add("unregistered_frame", "metadata", missing, "Frame is not registered in this repository")
        for row in rows:
            _metadata(audit, cas, row)
        if has_fingerprints:
            for row in await _rows(conn, f"""SELECT kind,digest,stored_sha256,size FROM object_fingerprints
              WHERE profile_key=? AND digest IN ({marks})""", (cas.profile.key, *chunk)):
                fingerprints[(row["kind"], row["digest"])] = (row["stored_sha256"], row["size"])
    return cas, len(branches), len(parents), reachable, videos, audio, fingerprints


def _file(audit: _Audit, cas: CAS, settings: Settings, kind: Kind, digest: str,
          fingerprint: Fingerprint | None) -> None:
    path = cas.path(kind, digest)
    try:
        if path.is_symlink() or not path.resolve().is_relative_to(settings.root.resolve()):
            audit.add("unsafe_object_path", kind, digest, "Object path is a symlink or outside storage")
            return
        if not path.is_file():
            audit.add("missing_object", kind, digest, "Object file is missing or not a regular file")
            return
        if kind == "audio":
            # WAV header/profile and exact PCM hash can be verified even for legacy audio.
            cas.read_audio(digest)
            return
        if fingerprint is None:
            audit.legacy += 1
            audit.add("unverified_legacy_object", kind, digest,
                      "No original encoded-byte checksum is recorded", "warning")
        else:
            expected, size = fingerprint
            if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected) or not isinstance(size, int) or size <= 0:
                audit.add("invalid_fingerprint", kind, digest, "Stored checksum record is invalid")
            else:
                with path.open("rb") as stream:
                    actual = hashlib.file_digest(stream, "sha256").hexdigest()
                if actual != expected or path.stat().st_size != size:
                    audit.add("stored_hash_mismatch", kind, digest, "File bytes differ from original publication")
                else:
                    audit.verified += 1
        if kind == "thumbs":
            with Image.open(path) as image:
                if image.format != "JPEG" or not (0 < image.width <= min(512, cas.profile.width)
                                                and 0 < image.height <= min(512, cas.profile.height)):
                    raise ValueError("Invalid JPEG preview format or dimensions")
                image.load()
        elif kind == "frames":
            # Cheap TS framing check; this is not H.264 decoding.
            if path.stat().st_size == 0 or path.stat().st_size % 188:
                raise ValueError("Invalid MPEG-TS packet length")
            with path.open("rb") as stream:
                while chunk := stream.read(188 * 4096):
                    if any(byte != 0x47 for byte in chunk[::188]):
                        raise ValueError("Invalid MPEG-TS sync byte")
            if audit.deep:
                # Strict decode, one native-size frame; no temp media or re-encoding.
                output = _run([settings.ffmpeg, "-v", "error", "-xerror", "-err_detect", "explode",
                    "-threads", "1", "-i", str(path), "-map", "0:v:0", "-an", "-sn", "-dn",
                    "-fps_mode", "passthrough", "-threads", "1", "-f", "framehash", "-"]).decode()
                dimensions = f"#dimensions 0: {cas.profile.width}x{cas.profile.height}"
                lines = output.splitlines()
                if dimensions not in lines or len([line for line in lines if not line.startswith("#")]) != 1:
                    raise ValueError("Expected exactly one decoded frame at canonical dimensions")
    except (OSError, RuntimeError, ValueError, EOFError, struct.error, wave.Error,
            FrameGraftError, Image.DecompressionBombError) as exc:
        audit.add("invalid_media", kind, digest, str(exc))


def _media(audit: _Audit, cas: CAS, settings: Settings, videos: set[str], audio: set[str],
           fingerprints: dict[tuple[str, str], Fingerprint]) -> None:
    for digest in sorted(videos):
        for kind in ("frames", "thumbs"):
            _file(audit, cas, settings, kind, digest, fingerprints.get((kind, digest)))
    for digest in sorted(audio):
        _file(audit, cas, settings, "audio", digest, None)


async def check_integrity(settings: Settings, repo_id: str, deep: bool = False) -> IntegrityReport:
    """Audit all commits in one repository, including history not on a branch."""
    if not settings.database.is_file():
        raise FrameGraftError("FrameGraft database does not exist")
    if deep and not shutil.which(settings.ffmpeg):
        raise FrameGraftError("FFmpeg is required for deep integrity checks")
    audit = _Audit(repo_id, deep)
    try:
        # Explicit read-only connection, no schema initialization/migration.
        async with aiosqlite.connect(settings.database.resolve().as_uri() + "?mode=ro",
                                     uri=True, timeout=30) as conn:
            conn.row_factory = aiosqlite.Row
            await conn.execute("PRAGMA query_only=ON")
            await conn.execute("BEGIN")
            cas, branches, commits, reachable, videos, audio, fingerprints = await _snapshot(conn, audit, settings)
    except (aiosqlite.Error, ValueError) as exc:
        raise FrameGraftError(f"Cannot read repository integrity snapshot: {exc}") from exc
    await asyncio.to_thread(_media, audit, cas, settings, videos, audio, fingerprints)
    return audit.report(branches, commits, reachable, len(videos), len(audio))
