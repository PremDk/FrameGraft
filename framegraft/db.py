"""Async SQLite storage with transactional branch updates and scoped frame metadata."""
from __future__ import annotations

import hashlib
import json
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import AsyncIterator, Iterable, Sequence

import aiosqlite

from .cas import StoredFingerprint
from .config import MediaProfile, Settings
from .models import (BranchInfo, CommitInfo, ConflictError, FrameGraftError, FrameRef,
                     GenerationMetadata, RepositoryInfo)

FINGERPRINT_SCHEMA = """CREATE TABLE IF NOT EXISTS object_fingerprints (
  profile_key TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('frames','thumbs')),
  digest TEXT NOT NULL, stored_sha256 TEXT NOT NULL, size INTEGER NOT NULL CHECK(size > 0),
  PRIMARY KEY(profile_key, kind, digest)
)"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS repositories (
  repo_id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE,
  fps INTEGER NOT NULL, width INTEGER NOT NULL, height INTEGER NOT NULL,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS commits (
  commit_id TEXT PRIMARY KEY, repo_id TEXT NOT NULL REFERENCES repositories(repo_id),
  parent_commit_id TEXT REFERENCES commits(commit_id),
  second_parent_id TEXT REFERENCES commits(commit_id),
  author_agent TEXT NOT NULL, message TEXT NOT NULL,
  manifest_json TEXT NOT NULL, frame_count INTEGER NOT NULL,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS commits_repo ON commits(repo_id);
CREATE TABLE IF NOT EXISTS branches (
  repo_id TEXT NOT NULL REFERENCES repositories(repo_id), branch_name TEXT NOT NULL,
  head_commit_id TEXT NOT NULL REFERENCES commits(commit_id),
  PRIMARY KEY(repo_id, branch_name)
);
CREATE TABLE IF NOT EXISTS frame_metadata (
  repo_id TEXT NOT NULL REFERENCES repositories(repo_id),
  frame_hash TEXT NOT NULL, phash TEXT NOT NULL,
  storage_path TEXT NOT NULL, thumb_path TEXT NOT NULL,
  metadata_json TEXT NOT NULL, qa_score REAL, character_consistency_score REAL,
  artifact_flags_json TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY(repo_id, frame_hash)
);
""" + FINGERPRINT_SCHEMA + ";"

@dataclass(frozen=True, slots=True)
class Commit:
    commit_id: str
    repo_id: str
    parents: tuple[str, ...]
    author: str
    message: str
    frames: tuple[FrameRef, ...]

def canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)

def make_commit(repo_id: str, parents: Sequence[str], author: str, message: str,
                frames: Sequence[FrameRef]) -> Commit:
    # Identity includes parents and metadata; identical trees can have different history.
    payload = {"version": 1, "repo_id": repo_id, "parents": list(parents),
               "author": author, "message": message,
               "frames": [f.model_dump() for f in frames]}
    digest = hashlib.sha256(canonical_json(payload).encode()).hexdigest()
    return Commit(digest, repo_id, tuple(parents), author, message, tuple(frames))

class Database:
    def __init__(self, settings: Settings):
        self.settings = settings

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[aiosqlite.Connection]:
        async with aiosqlite.connect(self.settings.database, timeout=30) as conn:
            conn.row_factory = aiosqlite.Row
            await conn.execute("PRAGMA foreign_keys=ON")
            await conn.execute("PRAGMA busy_timeout=30000")
            yield conn

    async def initialize(self) -> None:
        self.settings.root.mkdir(parents=True, exist_ok=True)
        async with self.connection() as conn:
            await conn.execute("PRAGMA journal_mode=WAL")
            await conn.executescript(SCHEMA)
            await conn.commit()

    @staticmethod
    async def _insert_commit(conn: aiosqlite.Connection, commit: Commit) -> None:
        await conn.execute(
            """INSERT OR IGNORE INTO commits
            (commit_id, repo_id, parent_commit_id, second_parent_id, author_agent, message,
             manifest_json, frame_count) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (commit.commit_id, commit.repo_id, commit.parents[0] if commit.parents else None,
             commit.parents[1] if len(commit.parents) == 2 else None, commit.author,
             commit.message, canonical_json([f.model_dump() for f in commit.frames]),
             len(commit.frames)),
        )

    async def init_repo(self, name: str, profile: MediaProfile) -> str:
        if not name.strip():
            raise FrameGraftError("Repository name cannot be empty")
        repo_id = uuid.uuid4().hex
        root = make_commit(repo_id, (), "system", "Initialize repository", ())
        async with self.connection() as conn:
            try:
                await conn.execute("INSERT INTO repositories(repo_id,name,fps,width,height) VALUES(?,?,?,?,?)",
                                   (repo_id, name, profile.fps, profile.width, profile.height))
                await self._insert_commit(conn, root)
                await conn.execute("INSERT INTO branches VALUES(?,?,?)", (repo_id, "main", root.commit_id))
                await conn.commit()
            except aiosqlite.IntegrityError as exc:
                raise FrameGraftError(f"Repository already exists: {name}") from exc
        return repo_id

    async def list_repositories(self) -> list[RepositoryInfo]:
        async with self.connection() as conn:
            async with conn.execute("SELECT * FROM repositories ORDER BY name, repo_id") as cur:
                rows = await cur.fetchall()
        return [RepositoryInfo(repo_id=r["repo_id"], name=r["name"],
                    profile=MediaProfile(fps=r["fps"], width=r["width"], height=r["height"]),
                    created_at=r["created_at"]) for r in rows]

    async def list_branches(self, repo_id: str) -> list[BranchInfo]:
        async with self.connection() as conn:
            async with conn.execute("""SELECT b.branch_name, b.head_commit_id, c.frame_count
                FROM branches b JOIN commits c ON b.head_commit_id=c.commit_id
                WHERE b.repo_id=? ORDER BY b.branch_name""", (repo_id,)) as cur:
                rows = await cur.fetchall()
        if not rows:
            raise FrameGraftError(f"Unknown repository: {repo_id}")
        return [BranchInfo(name=r["branch_name"], head=r["head_commit_id"],
                           frame_count=r["frame_count"]) for r in rows]

    async def describe_ref(self, repo_id: str, ref: str) -> CommitInfo:
        # The manifest itself is deliberately not loaded for a status query.
        async with self.connection() as conn:
            async with conn.execute("""SELECT c.commit_id, c.repo_id, c.parent_commit_id,
                c.second_parent_id, c.author_agent, c.message, c.frame_count, c.created_at,
                r.fps, r.width, r.height
                FROM commits c JOIN repositories r ON c.repo_id=r.repo_id
                WHERE c.repo_id=? AND c.commit_id=COALESCE(
                    (SELECT head_commit_id FROM branches WHERE repo_id=? AND branch_name=?),?)""",
                    (repo_id, repo_id, ref, ref)) as cur:
                row = await cur.fetchone()
        if row is None:
            raise FrameGraftError(f"Unknown commit or branch: {ref}")
        profile = MediaProfile(fps=row["fps"], width=row["width"], height=row["height"])
        return CommitInfo(commit_id=row["commit_id"], repo_id=row["repo_id"],
            parents=[p for p in (row["parent_commit_id"], row["second_parent_id"]) if p],
            author=row["author_agent"], message=row["message"], frame_count=row["frame_count"],
            created_at=row["created_at"], profile=profile,
            duration_seconds=row["frame_count"] / profile.fps)

    async def profile(self, repo_id: str) -> MediaProfile:
        async with self.connection() as conn:
            async with conn.execute("SELECT fps,width,height FROM repositories WHERE repo_id=?", (repo_id,)) as cur:
                row = await cur.fetchone()
        if row is None:
            raise FrameGraftError(f"Unknown repository: {repo_id}")
        return MediaProfile(**dict(row))

    @staticmethod
    def _decode(row: aiosqlite.Row) -> Commit:
        return Commit(row["commit_id"], row["repo_id"],
                      tuple(p for p in (row["parent_commit_id"], row["second_parent_id"]) if p),
                      row["author_agent"], row["message"],
                      tuple(FrameRef.model_validate(f) for f in json.loads(row["manifest_json"])))

    async def resolve(self, repo_id: str, ref: str) -> Commit:
        async with self.connection() as conn:
            async with conn.execute("""SELECT c.* FROM commits c WHERE c.repo_id=? AND
                c.commit_id=COALESCE((SELECT head_commit_id FROM branches WHERE repo_id=? AND branch_name=?),?)""",
                (repo_id, repo_id, ref, ref)) as cur:
                row = await cur.fetchone()
        if row is None:
            raise FrameGraftError(f"Unknown commit or branch: {ref}")
        return self._decode(row)

    async def resolve_commit_id(self, repo_id: str, commit_id: str) -> Commit:
        """Resolve only an exact repository-scoped ID, never a moving branch alias."""
        async with self.connection() as conn:
            async with conn.execute("SELECT * FROM commits WHERE repo_id=? AND commit_id=?",
                                    (repo_id, commit_id)) as cur:
                row = await cur.fetchone()
        if row is None:
            raise FrameGraftError(f"Unknown commit: {commit_id}")
        return self._decode(row)

    async def branch_head(self, repo_id: str, branch: str) -> str:
        async with self.connection() as conn:
            async with conn.execute("SELECT head_commit_id FROM branches WHERE repo_id=? AND branch_name=?",
                                    (repo_id, branch)) as cur:
                row = await cur.fetchone()
        if row is None:
            raise FrameGraftError(f"Unknown branch: {branch}")
        return str(row[0])

    async def create_branch(self, repo_id: str, name: str, ref: str) -> str:
        if not name.strip() or len(name) > 200 or any(c.isspace() for c in name):
            raise FrameGraftError("Invalid branch name")
        # Avoid ambiguity between branch names and full hexadecimal commit IDs.
        if len(name) == 64 and all(c in "0123456789abcdef" for c in name):
            raise FrameGraftError("Branch name cannot be a commit hash")
        async with self.connection() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            async with conn.execute("""SELECT commit_id FROM commits WHERE repo_id=? AND
                commit_id=COALESCE((SELECT head_commit_id FROM branches WHERE repo_id=? AND branch_name=?),?)""",
                (repo_id, repo_id, ref, ref)) as cursor:
                row = await cursor.fetchone()
            if row is None:
                raise FrameGraftError(f"Unknown commit or branch: {ref}")
            commit_id = str(row[0])
            try:
                await conn.execute("INSERT INTO branches VALUES(?,?,?)", (repo_id, name, commit_id))
                await conn.commit()
            except aiosqlite.IntegrityError as exc:
                raise FrameGraftError(f"Branch already exists: {name}") from exc
        return commit_id

    @staticmethod
    async def _check_source_head(conn: aiosqlite.Connection, repo_id: str,
                                 source_guard: tuple[str, str] | None) -> None:
        if source_guard is None:
            return
        branch, expected = source_guard
        async with conn.execute("SELECT head_commit_id FROM branches WHERE repo_id=? AND branch_name=?",
                                (repo_id, branch)) as cur:
            row = await cur.fetchone()
        if row is None or row[0] != expected:
            raise ConflictError("Source branch changed during merge: retry from the new head")

    async def advance(self, repo_id: str, branch: str, expected: str, commit: Commit,
                      source_guard: tuple[str, str] | None = None) -> str:
        if commit.repo_id != repo_id or not commit.parents or commit.parents[0] != expected:
            raise FrameGraftError("Invalid branch commit parent")
        async with self.connection() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            await self._check_source_head(conn, repo_id, source_guard)
            await self._insert_commit(conn, commit)
            cur = await conn.execute(
                "UPDATE branches SET head_commit_id=? WHERE repo_id=? AND branch_name=? AND head_commit_id=?",
                (commit.commit_id, repo_id, branch, expected))
            if cur.rowcount != 1:
                await conn.rollback()
                raise ConflictError("Branch changed: retry from the new head")
            await conn.commit()
        return commit.commit_id

    async def fast_forward(self, repo_id: str, branch: str, expected: str, new: str,
                           source_guard: tuple[str, str] | None = None) -> str:
        async with self.connection() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            await self._check_source_head(conn, repo_id, source_guard)
            cur = await conn.execute(
                "UPDATE branches SET head_commit_id=? WHERE repo_id=? AND branch_name=? AND head_commit_id=?",
                (new, repo_id, branch, expected))
            if cur.rowcount != 1:
                raise ConflictError("Branch changed: retry from the new head")
            await conn.commit()
        return new

    async def register_frames(self, repo_id: str,
                              rows: Sequence[tuple[str, str, str, str, GenerationMetadata]],
                              fingerprints: Sequence[StoredFingerprint] = ()) -> None:
        async with self.connection() as conn:
            await conn.executemany("""INSERT OR IGNORE INTO frame_metadata
                (repo_id, frame_hash, phash, storage_path, thumb_path, metadata_json) VALUES(?,?,?,?,?,?)""",
                [(repo_id, digest, phash, path, thumb, canonical_json(meta.model_dump()))
                 for digest, phash, path, thumb, meta in rows])
            if fingerprints:
                # Additive migration for pre-fingerprint stores; do not backfill by
                # trusting existing bytes. The original publisher supplies the hashes.
                await conn.execute(FINGERPRINT_SCHEMA)
                async with conn.execute("SELECT fps,width,height FROM repositories WHERE repo_id=?",
                                        (repo_id,)) as cur:
                    profile = MediaProfile(**dict(await cur.fetchone()))
                await conn.executemany("""INSERT OR IGNORE INTO object_fingerprints
                    (profile_key, kind, digest, stored_sha256, size) VALUES(?,?,?,?,?)""",
                    [(profile.key, f.kind, f.digest, f.stored_sha256, f.size) for f in fingerprints])
            await conn.commit()

    async def require_frames_registered(self, repo_id: str, digests: Iterable[str]) -> None:
        """Validate unique frame identities in bounded queries on one connection."""
        unique = sorted(set(digests))
        if not unique:
            return
        # Leave room for the repository parameter under older SQLite variable limits.
        async with self.connection() as conn:
            for start in range(0, len(unique), 500):
                chunk = unique[start:start + 500]
                placeholders = ",".join("?" for _ in chunk)
                async with conn.execute(
                    f"SELECT frame_hash FROM frame_metadata WHERE repo_id=? AND frame_hash IN ({placeholders})",
                    (repo_id, *chunk),
                ) as cur:
                    found = {str(row[0]) for row in await cur.fetchall()}
                missing = next((digest for digest in chunk if digest not in found), None)
                if missing is not None:
                    raise FrameGraftError(f"Frame is not registered in repository: {missing}")

    async def frame_metadata(self, repo_id: str, digest: str) -> dict[str, object]:
        async with self.connection() as conn:
            async with conn.execute("SELECT * FROM frame_metadata WHERE repo_id=? AND frame_hash=?",
                                    (repo_id, digest)) as cur:
                row = await cur.fetchone()
        if row is None:
            raise FrameGraftError(f"Frame is not registered in repository: {digest}")
        return dict(row)

    async def update_qa(self, repo_id: str, digest: str, qa: float, consistency: float,
                        flags: list[str]) -> None:
        if not (0 <= qa <= 1 and 0 <= consistency <= 1):
            raise FrameGraftError("QA scores must be between zero and one")
        async with self.connection() as conn:
            cur = await conn.execute("""UPDATE frame_metadata SET qa_score=?, character_consistency_score=?,
                artifact_flags_json=? WHERE repo_id=? AND frame_hash=?""",
                (qa, consistency, canonical_json(flags), repo_id, digest))
            if cur.rowcount != 1:
                raise FrameGraftError("Unknown frame")
            await conn.commit()
