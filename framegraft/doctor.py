"""Local, non-mutating deployment diagnostics; no media or service calls."""
from __future__ import annotations

import asyncio
import importlib.metadata
import os
import platform
import re
import shutil
import sqlite3
import stat
import sys
from contextlib import closing
from pathlib import Path

from .config import Settings
from .models import DoctorCheck, DoctorReport

PROBE_TIMEOUT = 8.0
OUTPUT_LIMIT = 512 * 1024
# Canonical ingest, storage, preview, integrity and MP4 export—not every input codec.
CAPABILITIES = {
    "encoders": {"libx264", "aac", "rawvideo", "png", "pcm_s16le"},
    "decoders": {"h264", "aac", "rawvideo", "pcm_s16le"},
    "filters": {"setpts", "fps", "scale", "pad", "setsar", "format", "asetpts", "aresample"},
    "muxers": {"segment", "mpegts", "mp4", "rawvideo", "s16le", "image2pipe", "framehash"},
    "demuxers": {"rawvideo", "mpegts", "concat", "wav", "mov"},
    "bsfs": {"setts"},
    "protocols": {"file", "pipe"},
    "commands": {"-copyts", "-fps_mode"},
}
COLUMNS = {
    "repositories": "repo_id name fps width height created_at",
    "commits": "commit_id repo_id parent_commit_id second_parent_id author_agent message manifest_json frame_count created_at",
    "branches": "repo_id branch_name head_commit_id",
    "frame_metadata": "repo_id frame_hash phash storage_path thumb_path metadata_json qa_score character_consistency_score artifact_flags_json created_at",
    "object_fingerprints": "profile_key kind digest stored_sha256 size",
}


class ProbeError(Exception):
    pass


def _check(code, status, message, missing=()) -> DoctorCheck:
    return DoctorCheck(code=code, status=status, message=message, missing=sorted(missing))


class _ProbeProtocol(asyncio.SubprocessProtocol):
    def __init__(self, done: asyncio.Future[str]):
        self.done = done
        self.output = bytearray()
        self.transport: asyncio.SubprocessTransport | None = None

    def connection_made(self, transport):
        self.transport = transport

    def pipe_data_received(self, fd, data):
        if self.done.done():
            return
        if len(self.output) + len(data) > OUTPUT_LIMIT:
            self.done.set_exception(ProbeError("Probe output exceeded the safety limit"))
            assert self.transport is not None
            self.transport.close()
        else:
            self.output.extend(data)

    def connection_lost(self, exc):
        if self.done.done():
            return
        assert self.transport is not None
        if exc is not None or self.transport.get_returncode() != 0:
            self.done.set_exception(ProbeError(f"Probe failed (exit {self.transport.get_returncode()})"))
        else:
            self.done.set_result(self.output.decode("utf-8", errors="replace"))


async def _probe(path: str, *args: str) -> str:
    """Bound captured output and execution time; never use a shell."""
    loop = asyncio.get_running_loop()
    done = loop.create_future()
    try:
        transport, _ = await loop.subprocess_exec(
            lambda: _ProbeProtocol(done), path, *args,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT)
    except OSError as exc:
        raise ProbeError(f"Cannot launch executable: {exc}") from exc
    try:
        return await asyncio.wait_for(done, PROBE_TIMEOUT)
    except TimeoutError as exc:
        raise ProbeError("Probe timed out") from exc
    finally:
        # Public transport close terminates the process and closes inherited pipes.
        transport.close()


def _names(category: str, output: str) -> set[str]:
    if category == "commands":
        return set(re.findall(r"^\s*(-[a-zA-Z][a-zA-Z0-9_]*)", output, re.M))
    if category == "protocols":
        if "Input:" not in output or "Output:" not in output:
            return set()
        incoming, outgoing = output.split("Output:", 1)
        return {line.strip() for line in incoming.splitlines()} & {line.strip() for line in outgoing.splitlines()}
    if category == "bsfs":
        return {line.strip() for line in output.splitlines()}
    return {name for match in re.finditer(r"^\s*[A-Z.]{1,6}\s+(\S+)", output, re.M)
            for name in match.group(1).split(",")}


async def _media(name: str, configured: str):
    path = shutil.which(configured)
    if path is None:
        return None, None, [_check(name, "error", f"{name} not found or executable; check PATH or FRAMEGRAFT_{name.upper()}")]
    path = str(Path(path).absolute())
    try:
        output = await _probe(path, "-version")
        match = re.match(rf"{name} version (\S+)", output)
        if not match:
            raise ProbeError("Unexpected version banner")
        version = match[1][:160]
    except ProbeError as exc:
        return path, None, [_check(name, "error", str(exc))]
    checks = [_check(name, "ok", "Version probe succeeded")]

    async def capabilities(category, required):
        try:
            args = ("-h", "long") if category == "commands" else ("-" + category,)
            found = _names(category, await _probe(path, "-hide_banner", *args))
            missing = required - found
            return _check(f"ffmpeg_{category}", "error" if missing else "ok",
                          "Required capabilities missing" if missing else "Required capabilities listed", missing)
        except ProbeError as exc:
            return _check(f"ffmpeg_{category}", "error", str(exc))

    if name == "ffmpeg":
        checks += await asyncio.gather(*(capabilities(cat, required) for cat, required in CAPABILITIES.items()))
    else:
        try:
            import json
            data = json.loads(await _probe(path, "-v", "error", "-show_program_version", "-of", "json"))
            if not isinstance(data.get("program_version"), dict) or not data["program_version"].get("version"):
                raise ValueError("Expected program_version JSON")
            checks.append(_check("ffprobe_json", "ok", "JSON program-version command succeeded"))
        except (ProbeError, ValueError, AttributeError) as exc:
            checks.append(_check("ffprobe_json", "error", f"JSON command unsupported: {str(exc)[:200]}"))
    return path, version, checks


def _package(name: str, checks: list[DoctorCheck]) -> str | None:
    try:
        version = importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        checks.append(_check(name, "error", f"Install the {name} package in this environment"))
        return None
    checks.append(_check(name, "ok", "Installed package metadata found"))
    return version


def _sqlite_check() -> DoctorCheck:
    try:
        with closing(sqlite3.connect(":memory:")) as db, closing(sqlite3.connect(":memory:")) as copy:
            db.execute("PRAGMA foreign_keys=ON")
            if db.execute("PRAGMA foreign_keys").fetchone() != (1,):
                raise sqlite3.DatabaseError("Foreign keys unsupported")
            if db.execute("WITH RECURSIVE t(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM t WHERE n<2) SELECT max(n) FROM t").fetchone() != (2,):
                raise sqlite3.DatabaseError("Recursive CTE unsupported")
            db.backup(copy)
        return _check("sqlite", "ok", "In-memory foreign keys, recursive CTE and backup API available")
    except (sqlite3.Error, AttributeError) as exc:
        return _check("sqlite", "error", str(exc))


def _stat(path: Path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _signature(path: Path):
    info = _stat(path)
    return None if info is None else (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns)


def _store(settings: Settings, checks: list[DoctorCheck], minimum: int | None):
    root = settings.root.absolute()
    database = root / settings.database.name
    objects = root / settings.objects.name
    disk_path = free = total = None
    state = "invalid"
    try:
        ancestor = root
        while _stat(ancestor) is None:
            ancestor = ancestor.parent
        if not ancestor.is_dir() or ancestor.is_symlink():
            raise ValueError("Store or nearest existing ancestor must be a real directory")
        disk_path = str(ancestor)
        usage = shutil.disk_usage(ancestor)
        free, total = usage.free, usage.total
        insufficient = minimum is not None and free < minimum
        checks.append(_check("disk_space", "error" if insufficient else "ok",
                             "Available space below requested budget" if insufficient else "Capacity measured; no implicit media budget"))
        if not os.access(ancestor, os.R_OK | os.W_OK | os.X_OK):
            raise ValueError("Store/ancestor needs read, write and search access")
        info = _stat(objects)
        if info is not None and (not stat.S_ISDIR(info.st_mode) or
                                 not os.access(objects, os.R_OK | os.W_OK | os.X_OK)):
            raise ValueError("Objects path must be a real accessible directory")
        sidecars = [database.with_name(database.name + suffix) for suffix in ("-wal", "-shm", "-journal")]
        paths = [database, *sidecars]
        before = tuple(_signature(path) for path in paths)
        if any(sig is not None and not stat.S_ISREG(sig[2]) for sig in before):
            raise ValueError("Database and any sidecars must be regular files")
        if before[0] is not None and not os.access(database, os.R_OK | os.W_OK):
            raise ValueError("Database needs read and write access")
        if before[0] is None and any(before[1:]):
            raise ValueError("Database missing but sidecar files exist")
        checks.append(_check("store_access", "ok", "Path and advisory access checks passed; no write attempted"))
        if before[0] is None:
            state = "uninitialized"
            checks.append(_check("store_schema", "warning", "No database yet; initialize explicitly when ready"))
        elif any(before[i] is not None and before[i][3] > 0 for i in (1, 3)):
            state = "unverified"
            checks.append(_check("store_schema", "warning", "WAL/journal contains data; stop writers and close connections before retrying"))
        else:
            # immutable=1 never creates SQLite sidecars. It ignores a live WAL, so
            # never use it to certify a live store. Detect observable concurrent changes.
            try:
                with database.open("rb") as f:
                    if f.read(16) != b"SQLite format 3\x00":
                        raise ValueError("Not a SQLite database")
                with closing(sqlite3.connect(database.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    legacy = "object_fingerprints" not in tables
                    missing = set()
                    for table, columns in COLUMNS.items():
                        if table == "object_fingerprints" and legacy:
                            continue
                        actual = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
                        missing.update(f"{table}.{col}" for col in set(columns.split()) - actual)
                if tuple(_signature(path) for path in paths) != before:
                    state = "unverified"
                    checks.append(_check("store_schema", "warning", "Store changed during preflight; stop writers and retry"))
                elif missing:
                    checks.append(_check("store_schema", "error", "Required schema columns missing", missing))
                else:
                    state = "ready"
                    checks.append(_check("store_schema", "warning" if legacy else "ok",
                        "Legacy fingerprint table absent; normal initialization migrates it, fsck may be incomplete" if legacy
                        else "Required schema columns present in main database snapshot"))
            except (sqlite3.Error, ValueError) as exc:
                if tuple(_signature(path) for path in paths) != before:
                    state = "unverified"
                    checks.append(_check("store_schema", "warning", "Store changed during preflight; stop writers and retry"))
                else:
                    checks.append(_check("store_schema", "error", str(exc)[:200]))
    except (OSError, ValueError) as exc:
        checks.append(_check("store_access", "error", str(exc)[:200]))
    return str(root), state, disk_path, free, total


async def diagnose(settings: Settings, min_free_bytes: int | None = None) -> DoctorReport:
    if min_free_bytes is not None and (type(min_free_bytes) is not int or min_free_bytes < 0):
        raise ValueError("min_free_bytes must be a nonnegative integer")
    checks: list[DoctorCheck] = []
    package_version = _package("framegraft", checks)
    mcp_version = _package("mcp", checks)
    checks.append(_check("python", "ok" if sys.version_info >= (3, 11) else "error", "Python 3.11+ required"))
    checks.append(_sqlite_check())
    root, state, disk_path, free, total = await asyncio.to_thread(_store, settings, checks, min_free_bytes)
    (ffmpeg_path, ffmpeg_version, ffmpeg), (ffprobe_path, ffprobe_version, ffprobe) = await asyncio.gather(
        _media("ffmpeg", settings.ffmpeg), _media("ffprobe", settings.ffprobe))
    checks += ffmpeg + ffprobe
    status = "error" if any(c.status == "error" for c in checks) else (
        "warning" if any(c.status == "warning" for c in checks) else "ready")
    return DoctorReport(status=status, package_version=package_version, python_version=platform.python_version(),
        sqlite_version=sqlite3.sqlite_version, mcp_version=mcp_version,
        ffmpeg_path=ffmpeg_path, ffmpeg_version=ffmpeg_version, ffprobe_path=ffprobe_path,
        ffprobe_version=ffprobe_version, store_path=root, store_state=state,
        disk_checked_path=disk_path, free_bytes=free, total_bytes=total, min_free_bytes=min_free_bytes, checks=checks)
