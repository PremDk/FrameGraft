"""Whole-store local backups: consistent SQLite snapshot, exact CAS bytes, fresh recovery."""
from __future__ import annotations

import asyncio
import ctypes
import errno
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
from contextlib import closing
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Literal

import aiosqlite
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .cas import CAS, Kind
from .config import MediaProfile, Settings
from .db import canonical_json
from .integrity import _Audit, _file, _metadata, _rows, _snapshot
from .models import BackupError, BackupReport, FrameGraftError, Digest

_DB = "framegraft.sqlite3"
_MANIFEST = "backup-manifest.json"
_REQUIRED_TABLES = {"repositories", "commits", "branches", "frame_metadata"}
_SUFFIX = {"frames": ".ts", "thumbs": ".jpg", "audio": ".wav"}
_CHUNK = 1024 * 1024


class _File(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    path: str
    size: int = Field(gt=0, strict=True)
    sha256: Digest


class _Summary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    repositories: int = Field(ge=0, strict=True)
    commits: int = Field(ge=0, strict=True)
    branches: int = Field(ge=0, strict=True)
    media_objects: int = Field(ge=0, strict=True)
    legacy_objects: int = Field(ge=0, strict=True)
    payload_bytes: int = Field(gt=0, strict=True)


class _Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: Literal[1]
    backup_id: Digest
    files: tuple[_File, ...]
    summary: _Summary

    @field_validator("schema_version", mode="before")
    @classmethod
    def integer_version(cls, value: object) -> object:
        if type(value) is not int:
            raise ValueError("schema_version must be integer 1")
        return value


def _fail(code: str, message: str) -> None:
    raise BackupError(code, message)


def _absolute(path: Path) -> Path:
    return Path(os.path.abspath(path.expanduser()))


def _mode(path: Path) -> int:
    info = path.lstat()
    # Also reject Windows junctions/reparse points.
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        _fail("backup_unsafe_path", f"Symlink or reparse point: {path}")
    return info.st_mode


def _directory(path: Path) -> None:
    for component in (*reversed(path.parents), path):
        if not stat.S_ISDIR(_mode(component)):
            _fail("backup_unsafe_path", f"Not a directory: {component}")


def _regular(path: Path) -> None:
    if not stat.S_ISREG(_mode(path)):
        _fail("backup_unsafe_path", f"Not a regular file: {path}")


def _fresh(path: Path, forbidden: Path) -> None:
    _directory(path.parent)
    if path.is_relative_to(forbidden):
        _fail("backup_unsafe_path", "Destination must be outside the source tree")
    if os.path.lexists(path):
        _fail("backup_destination_exists", f"Destination already exists: {path}")


def _publish(stage: Path, destination: Path) -> None:
    """Atomic directory no-replace publication, never check-then-overwrite rename."""
    if sys.platform == "win32":
        # Windows os.rename fails if the destination exists.
        os.rename(stage, destination)
        return
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        fn = libc.renameat2
        fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        fn.restype = ctypes.c_int
        result = fn(-100, os.fsencode(stage), -100, os.fsencode(destination), 1)  # RENAME_NOREPLACE
    elif sys.platform == "darwin" and hasattr(libc, "renamex_np"):
        fn = libc.renamex_np
        fn.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        fn.restype = ctypes.c_int
        result = fn(os.fsencode(stage), os.fsencode(destination), 4)  # RENAME_EXCL
    else:
        _fail("backup_unsupported_filesystem", "Atomic no-replace directory rename unavailable")
    if result != 0:
        err = ctypes.get_errno()
        if err in (errno.EEXIST, errno.ENOTEMPTY):
            _fail("backup_destination_exists", f"Destination already exists: {destination}")
        if err in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
            _fail("backup_unsupported_filesystem", "Filesystem lacks atomic no-replace directory rename")
        raise OSError(err, os.strerror(err), str(destination))


def _profile(key: str) -> MediaProfile:
    match = re.fullmatch(r"h264-intra-v1-(\d+)x(\d+)-(\d+)fps", key)
    if not match:
        _fail("backup_invalid_store", f"Unknown object profile: {key}")
    try:
        width, height, fps = map(int, match.groups())
        profile = MediaProfile(width=width, height=height, fps=fps)
    except ValueError as exc:
        raise BackupError("backup_invalid_store", "Invalid object profile") from exc
    if profile.key != key:
        _fail("backup_invalid_store", f"Noncanonical profile: {key}")
    return profile


def _object_path(relative: str) -> tuple[MediaProfile, Kind, str]:
    parts = PurePosixPath(relative).parts
    if len(parts) != 6 or parts[0] != "objects" or parts[2] not in _SUFFIX:
        _fail("backup_invalid_store", f"Unexpected object path: {relative}")
    _, key, kind, a, b, filename = parts
    suffix = _SUFFIX[kind]
    digest = filename[:-len(suffix)]
    if (not filename.endswith(suffix) or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or a != digest[:2] or b != digest[2:4]):
        _fail("backup_invalid_store", f"Invalid object shard/name: {relative}")
    return _profile(key), kind, digest


def _objects(root: Path) -> list[str]:
    objects = root / "objects"
    if not os.path.lexists(objects):
        return []
    if not stat.S_ISDIR(_mode(objects)):
        _fail("backup_unsafe_path", "objects is not a directory")
    found: list[str] = []
    pending = [objects]
    while pending:
        directory = pending.pop()
        for path in directory.iterdir():
            mode = _mode(path)
            if stat.S_ISDIR(mode):
                # Reject pathological nested trees, including unexpected empty directories.
                parts = path.relative_to(root).parts
                if (len(parts) > 5 or (len(parts) >= 3 and parts[2] not in _SUFFIX)
                        or any(not re.fullmatch(r"[0-9a-f]{2}", part) for part in parts[3:])):
                    _fail("backup_invalid_store", f"Unexpected object directory: {path}")
                _profile(parts[1])
                pending.append(path)
            elif stat.S_ISREG(mode):
                relative = path.relative_to(root).as_posix()
                _object_path(relative)
                found.append(relative)
            else:
                _fail("backup_unsafe_path", f"Unexpected object type: {path}")
    return sorted(found)


def _transfer(root: Path, relative: str, target: Path | None = None) -> _File:
    """Hash while reading/copying; paths are generated by our own safe inventory."""
    source = root / relative
    _regular(source)
    before = source.stat()
    digest = hashlib.sha256()
    size = 0
    with source.open("rb") as stream:
        if target is not None:
            output = target / relative
            output.parent.mkdir(parents=True, exist_ok=True)
            with output.open("xb") as dest:
                while block := stream.read(_CHUNK):
                    digest.update(block)
                    size += len(block)
                    dest.write(block)
        else:
            while block := stream.read(_CHUNK):
                digest.update(block)
                size += len(block)
        after = os.fstat(stream.fileno())
    if (size == 0 or size != before.st_size or
            (before.st_size, before.st_mtime_ns, before.st_ino) !=
            (after.st_size, after.st_mtime_ns, after.st_ino)):
        _fail("backup_source_changed", f"Empty or changed file: {relative}")
    entry = _File(path=relative, size=size, sha256=digest.hexdigest())
    if target is not None and _transfer(target, relative) != entry:
        _fail("backup_checksum_mismatch", f"Copied file differs: {relative}")
    return entry


def _package_paths(root: Path) -> list[str]:
    _directory(root)
    expected = {_DB, _MANIFEST, "objects"}
    if any(p.name not in expected for p in root.iterdir()):
        _fail("backup_invalid_package", "Unexpected backup root files (including SQLite sidecars)")
    _regular(root / _DB)
    _regular(root / _MANIFEST)
    return sorted([_DB, *_objects(root)])


def _payload_id(payload: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _read_manifest(root: Path) -> _Manifest:
    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, val in items:
            if key in out:
                raise ValueError("Duplicate key")
            out[key] = val
        return out
    _regular(root / _MANIFEST)
    try:
        with (root / _MANIFEST).open("r", encoding="utf-8") as stream:
            manifest = _Manifest.model_validate(json.load(stream, object_pairs_hook=pairs))
        if _payload_id(manifest.model_dump(mode="json", exclude={"backup_id"})) != manifest.backup_id:
            raise ValueError("Checksum does not match manifest")
    except (ValueError, TypeError, RecursionError) as exc:
        raise BackupError("backup_invalid_package", "Malformed or altered backup manifest") from exc
    return manifest


async def _audit_store(root: Path, files: list[_File]) -> _Summary:
    """Reuse existing graph/metadata/media checks against a self-contained snapshot."""
    settings = Settings(root)
    with (root / _DB).open("rb") as stream:
        header = stream.read(100)
    if header[:16] != b"SQLite format 3\x00" or header[18:20] != b"\x01\x01":
        _fail("backup_invalid_store", "Snapshot database must be self-contained rollback-journal SQLite")
    paths = {f.path for f in files}
    registrations: set[str] = set()
    fingerprints: dict[str, tuple[str, int]] = {}
    repos = commits = branches = 0
    media = [f for f in files if f.path != _DB]
    async with aiosqlite.connect((root / _DB).as_uri() + "?mode=ro&immutable=1", uri=True) as conn:
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA query_only=ON")
        await conn.execute("PRAGMA trusted_schema=OFF")
        if [r[0] for r in await _rows(conn, "PRAGMA integrity_check")] != ["ok"]:
            _fail("backup_invalid_store", "SQLite integrity check failed")
        if await _rows(conn, "PRAGMA foreign_key_check"):
            _fail("backup_invalid_store", "SQLite foreign key check failed")
        tables = {r[0] for r in await _rows(conn,
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        if (not _REQUIRED_TABLES <= tables <= _REQUIRED_TABLES | {"object_fingerprints"}
                or await _rows(conn, "SELECT name FROM sqlite_master WHERE type IN ('view','trigger')")):
            _fail("backup_invalid_store", "Unsupported FrameGraft database schema")
        for row in await _rows(conn, "SELECT repo_id FROM repositories ORDER BY repo_id"):
            repo = row["repo_id"]
            audit = _Audit(repo, False)
            cas, branch_count, commit_count, _, videos, audio, _ = await _snapshot(conn, audit, settings)
            if audit.errors:
                _fail("backup_invalid_store", f"Repository {repo} failed graph/metadata audit: {dict(audit.counts)}")
            repos += 1
            branches += branch_count
            commits += commit_count
            for digest in videos:
                for kind in ("frames", "thumbs"):
                    registrations.add(cas.path(kind, digest).relative_to(root).as_posix())
            for digest in audio:
                registrations.add(cas.path("audio", digest).relative_to(root).as_posix())
            # Preserve frame registrations before any commit as well as historical refs.
            async with conn.execute("SELECT * FROM frame_metadata WHERE repo_id=?", (repo,)) as cursor:
                async for metadata in cursor:
                    _metadata(audit, cas, metadata)
                    for kind in ("frames", "thumbs"):
                        registrations.add(cas.path(kind, metadata["frame_hash"]).relative_to(root).as_posix())
            if audit.errors:
                _fail("backup_invalid_store", f"Repository {repo} failed metadata audit: {dict(audit.counts)}")
        if "object_fingerprints" in tables:
            async with conn.execute("SELECT * FROM object_fingerprints") as cursor:
                async for row in cursor:
                    profile = _profile(row["profile_key"])
                    kind, digest = row["kind"], row["digest"]
                    if kind not in ("frames", "thumbs"):
                        _fail("backup_invalid_store", "Invalid stored fingerprint kind")
                    path = CAS(settings, profile).path(kind, digest).relative_to(root).as_posix()
                    fingerprints[path] = (row["stored_sha256"], row["size"])
    if not (registrations | set(fingerprints)) <= paths:
        _fail("backup_missing_object", "Database references missing media or checksum objects")
    # Audit each distinct profile-scoped object once, including uncommitted/orphan media.
    audit = _Audit("whole-store", False)
    for entry in media:
        profile, kind, digest = _object_path(entry.path)
        _file(audit, CAS(settings, profile), settings, kind, digest, fingerprints.get(entry.path))
    if audit.errors:
        _fail("backup_invalid_store", f"Media integrity audit failed: {dict(audit.counts)}")
    return _Summary(repositories=repos, commits=commits, branches=branches,
                    media_objects=len(media), legacy_objects=audit.legacy,
                    payload_bytes=sum(f.size for f in files))


def _report(operation: Literal["create", "verify", "recover"], path: Path,
            manifest: _Manifest) -> BackupReport:
    return BackupReport(operation=operation, path=str(path), backup_id=manifest.backup_id,
                        status="incomplete" if manifest.summary.legacy_objects else "ok",
                        **manifest.summary.model_dump())


def _verify_copy(package: Path, target: Path | None = None) -> _Manifest:
    paths = _package_paths(package)
    manifest = _read_manifest(package)
    files = [_transfer(package, relative, target) for relative in paths]
    if tuple(files) != manifest.files:
        _fail("backup_checksum_mismatch", "Backup has missing, additional or changed payload files")
    summary = asyncio.run(_audit_store(target or package, files))
    if summary != manifest.summary:
        _fail("backup_invalid_package", "Backup summary does not match its audited payload")
    return manifest


def _create(settings: Settings, destination: Path) -> BackupReport:
    source, destination = _absolute(settings.root), _absolute(destination)
    _directory(source)
    _regular(source / _DB)
    for sidecar in ("-wal", "-shm", "-journal"):
        path = source / (_DB + sidecar)
        if os.path.lexists(path):
            _regular(path)
    _fresh(destination, source)
    stage = Path(tempfile.mkdtemp(prefix=".framegraft-backup-", dir=destination.parent))
    published = False
    try:
        # The source may contain committed WAL pages; SQLite copies a consistent
        # database including those pages, not a raw copy of the live main file.
        with closing(sqlite3.connect((source / _DB).as_uri() + "?mode=ro", uri=True, timeout=30)) as db:
            version = db.execute("PRAGMA data_version").fetchone()[0]
            with closing(sqlite3.connect(stage / _DB)) as copy:
                db.backup(copy)
                copy.execute("PRAGMA journal_mode=DELETE")
            objects = _objects(source)
            files = sorted([_transfer(stage, _DB),
                            *(_transfer(source, path, stage) for path in objects)], key=lambda f: f.path)
            summary = asyncio.run(_audit_store(stage, files))
            if db.execute("PRAGMA data_version").fetchone()[0] != version or _objects(source) != objects:
                _fail("backup_source_changed", "Source changed during backup; stop writers and retry")
        payload = {"schema_version": 1, "files": [f.model_dump() for f in files],
                   "summary": summary.model_dump()}
        manifest = _Manifest.model_validate({**payload, "backup_id": _payload_id(payload)})
        with (stage / _MANIFEST).open("x", encoding="utf-8") as stream:
            stream.write(canonical_json(manifest.model_dump(mode="json")) + "\n")
        _publish(stage, destination)
        published = True
        return _report("create", destination, manifest)
    finally:
        if not published:
            shutil.rmtree(stage)


def _verify(package: Path) -> BackupReport:
    package = _absolute(package)
    return _report("verify", package, _verify_copy(package))


def _recover(settings: Settings, package: Path, destination: Path) -> BackupReport:
    package, destination = _absolute(package), _absolute(destination)
    _directory(package)
    _fresh(destination, package)
    active = _absolute(settings.root)
    if destination != active and destination.is_relative_to(active):
        _fail("backup_unsafe_path", "Do not recover inside the active media store")
    stage = Path(tempfile.mkdtemp(prefix=".framegraft-recover-", dir=destination.parent))
    published = False
    try:
        manifest = _verify_copy(package, stage)
        _publish(stage, destination)
        published = True
        return _report("recover", destination, manifest)
    finally:
        if not published:
            shutil.rmtree(stage)


def _guard(fn: Callable[..., BackupReport], *args: Any) -> BackupReport:
    try:
        return fn(*args)
    except BackupError:
        raise
    except FileExistsError as exc:
        raise BackupError("backup_destination_exists", str(exc)) from exc
    except (OSError, sqlite3.Error, FrameGraftError, ValueError, TypeError, KeyError) as exc:
        raise BackupError("backup_io_or_invalid_store", str(exc)) from exc


async def create_backup(settings: Settings, destination: Path, quiescent: bool) -> BackupReport:
    if quiescent is not True:
        _fail("backup_requires_quiescence", "Stop all store writers and explicitly confirm quiescence")
    return await asyncio.to_thread(_guard, _create, settings, destination)


async def verify_backup(package: Path) -> BackupReport:
    return await asyncio.to_thread(_guard, _verify, package)


async def recover_backup(settings: Settings, package: Path, destination: Path) -> BackupReport:
    return await asyncio.to_thread(_guard, _recover, settings, package, destination)
