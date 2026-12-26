"""Preflight is diagnostic-only, including on a WAL-backed store."""
import json
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from framegraft import doctor
from framegraft.cli import app
from framegraft.config import Settings
from framegraft.vcs import FrameGraft


def codes(report):
    return {c.code: c for c in report.checks}


@pytest.fixture
def fake_media(monkeypatch):
    async def probe(path, *args):
        if args == ("-version",):
            return f"{Path(path).name} version 7.1\n"
        if "-show_program_version" in args:
            return '{"program_version":{"version":"7.1"}}'
        category = "commands" if "-h" in args else args[-1][1:]
        required = doctor.CAPABILITIES[category]
        if category == "protocols":
            rows = "\n".join(required)
            return f"Input:\n{rows}\nOutput:\n{rows}\n"
        if category in ("commands", "bsfs"):
            return "\n".join(required)
        return "\n".join(f" V..... {value} Description" for value in required)
    monkeypatch.setattr(doctor.shutil, "which", lambda x: x)
    monkeypatch.setattr(doctor, "_probe", probe)
    return probe


async def test_uninitialized_and_budget(tmp_path, fake_media):
    root = tmp_path / "new" / "store"
    engine = FrameGraft(Settings(root))
    report = await engine.doctor()
    assert report.schema_version == 1 and report.status == "warning"
    assert report.store_state == "uninitialized" and report.disk_checked_path == str(tmp_path)
    assert report.free_bytes <= report.total_bytes and not root.parent.exists()
    assert codes(report)["ffmpeg_encoders"].status == "ok"
    report = await engine.doctor(report.total_bytes + 1)
    assert report.status == "error" and codes(report)["disk_space"].status == "error"
    with pytest.raises(ValueError):
        await engine.doctor(-1)
    with pytest.raises(ValueError):
        await engine.doctor(True)


async def test_missing_and_unsupported_media(tmp_path, fake_media, monkeypatch):
    async def partial(path, *args):
        if args[-1] == "-encoders":
            return " V..... notlibx264 libx264 is in this description only"
        if args[-1] == "-bsfs":
            raise doctor.ProbeError("Probe timed out")
        return await fake_media(path, *args)
    monkeypatch.setattr(doctor, "_probe", partial)
    monkeypatch.setattr(doctor.shutil, "which", lambda x: None if x == "ffprobe" else x)
    report = await FrameGraft(Settings(tmp_path / "fresh")).doctor()
    assert report.status == "error"
    assert "libx264" in codes(report)["ffmpeg_encoders"].missing
    assert codes(report)["ffmpeg_bsfs"].status == "error"
    assert codes(report)["ffprobe"].status == "error"
    assert report.ffprobe_version is None


async def test_probe_bounds(monkeypatch):
    monkeypatch.setattr(doctor, "OUTPUT_LIMIT", 64)
    with pytest.raises(doctor.ProbeError, match="output exceeded"):
        await doctor._probe(sys.executable, "-c", "print('x'*100000)")
    monkeypatch.setattr(doctor, "PROBE_TIMEOUT", 0.1)
    with pytest.raises(doctor.ProbeError, match="timed out"):
        await doctor._probe(sys.executable, "-c", "import time; time.sleep(5)")


async def test_store_schema_no_mutation_and_live_wal(tmp_path, fake_media):
    root = tmp_path / "store"
    engine = FrameGraft(Settings(root))
    await engine.init_repo("test")
    database = engine.settings.database
    def snapshot():
        return {p.name: p.read_bytes() for p in root.iterdir() if p.is_file()}
    before = snapshot()
    report = await engine.doctor()
    assert report.status == "ready" and report.store_state == "ready"
    assert snapshot() == before
    with sqlite3.connect(database) as writer:
        writer.execute("UPDATE repositories SET name='changed'")
        writer.commit()
        assert (root / (database.name + "-wal")).stat().st_size > 0
        before = snapshot()
        report = await engine.doctor()
        assert report.store_state == "unverified" and report.status == "warning"
        assert snapshot() == before
    writer.close()
    with sqlite3.connect(database) as writer:
        writer.execute("DROP TABLE object_fingerprints")
    writer.close()
    before = snapshot()
    report = await engine.doctor()
    assert report.store_state == "ready" and report.status == "warning"
    assert snapshot() == before
    with sqlite3.connect(database) as writer:
        writer.execute("DROP TABLE frame_metadata")
    writer.close()
    report = await engine.doctor()
    assert report.store_state == "invalid" and "frame_metadata.frame_hash" in codes(report)["store_schema"].missing


async def test_invalid_paths(tmp_path, fake_media):
    root = tmp_path / "collision"
    root.write_bytes(b"not a store")
    report = await FrameGraft(Settings(root)).doctor()
    assert report.store_state == "invalid" and root.read_bytes() == b"not a store"
    root.unlink()
    root.mkdir()
    db = Settings(root).database
    db.write_bytes(b"not SQLite")
    report = await FrameGraft(Settings(root)).doctor()
    assert report.store_state == "invalid" and report.status == "error"
    assert db.read_bytes() == b"not SQLite"


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg required")
def test_real_cli(tmp_path, monkeypatch):
    root = tmp_path / "store"
    monkeypatch.setenv("FRAMEGRAFT_HOME", str(root))
    runner = CliRunner()
    result = runner.invoke(app, ["doctor"])
    report = json.loads(result.stdout)
    assert result.exit_code == 2 and report["status"] == "warning"
    assert report["store_state"] == "uninitialized" and not root.exists()
    assert report["ffmpeg_version"] and report["ffprobe_version"]
    assert runner.invoke(app, ["init", "test"]).exit_code == 0
    result = runner.invoke(app, ["doctor"])
    assert result.exit_code == 0 and json.loads(result.stdout)["status"] == "ready"
