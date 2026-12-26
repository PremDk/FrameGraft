"""Human-friendly CLI using the same service as the MCP server."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Coroutine

import typer

from .config import MediaProfile
from .models import FrameGraftError, FrameRef, GenerationMetadata, PatchAudioPolicy
from .patches import read_patch_file
from .vcs import FrameGraft

app = typer.Typer(no_args_is_help=True, help="FrameGraft — local video version control.")

def _call(coro: Coroutine[Any, Any, Any]) -> Any:
    try:
        return asyncio.run(coro)
    except (FrameGraftError, ValueError, OSError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(1) from exc

def _dump(value: Any) -> None:
    if isinstance(value, list):
        value = [v.model_dump() if hasattr(v, "model_dump") else v for v in value]
    elif hasattr(value, "model_dump"):
        value = value.model_dump()
    typer.echo(json.dumps(value, indent=2))

@app.command()
def doctor(min_free_bytes: int | None = typer.Option(None, min=0)) -> None:
    """Check local installation and store without initializing or writing it."""
    report = _call(FrameGraft().doctor(min_free_bytes))
    _dump(report)
    if report.status != "ready":
        raise typer.Exit(1 if report.status == "error" else 2)

@app.command()
def init(name: str, fps: int = 24, width: int = 1280, height: int = 720) -> None:
    """Create an empty repository and print its ID."""
    _dump(_call(FrameGraft().init_repo(name, MediaProfile(fps=fps, width=width, height=height))))

@app.command()
def repositories() -> None:
    """List projects and their media profiles."""
    _dump(_call(FrameGraft().list_repositories()))

@app.command()
def branches(repo_id: str) -> None:
    """List branches and their current immutable commit IDs."""
    _dump(_call(FrameGraft().list_branches(repo_id)))

@app.command()
def fsck(repo_id: str, deep: bool = False) -> None:
    """Read-only integrity report; --deep also decodes each distinct video object."""
    report = _call(FrameGraft().fsck(repo_id, deep))
    _dump(report)
    if report.status != "ok":
        raise typer.Exit(1 if report.status == "corrupt" else 2)

@app.command()
def backup(destination: Path, quiescent: bool = False) -> None:
    """Back up the quiescent local store to a new directory (stop writers first)."""
    _dump(_call(FrameGraft().create_backup(str(destination), quiescent)))

@app.command()
def verify_backup(backup_path: Path) -> None:
    """Read-only verification of a backup directory."""
    _dump(_call(FrameGraft().verify_backup(str(backup_path))))

@app.command()
def recover_backup(backup_path: Path, destination: Path) -> None:
    """Recover a verified backup into a new directory; never overwrite."""
    _dump(_call(FrameGraft().recover_backup(str(backup_path), str(destination))))

@app.command()
def status(repo_id: str, ref: str = "main") -> None:
    """Display the commit ID, parents, frame count, duration and settings."""
    _dump(_call(FrameGraft().describe_ref(repo_id, ref)))

@app.command()
def log(repo_id: str, ref: str | None = None, limit: int = 50,
        cursor: str | None = None) -> None:
    """Read commit history; pass --cursor instead of --ref to continue a pinned page."""
    _dump(_call(FrameGraft().log_commits(repo_id, ref, limit, cursor)))

@app.command()
def manifest(repo_id: str, ref: str, start_idx: int, end_idx: int) -> None:
    """Print a stable snapshot of up to 1000 reusable frame references."""
    _dump(_call(FrameGraft().get_manifest_range(repo_id, ref, start_idx, end_idx)))

@app.command()
def ingest(repo_id: str, video_path: Path, output: Path | None = None,
           prompt: str | None = None, model: str | None = None, seed: int | None = None) -> None:
    """Ingest a clip and emit its manifest JSON, optionally to a file."""
    frames = _call(FrameGraft().ingest_clip(repo_id, str(video_path),
                   GenerationMetadata(prompt=prompt, generator_model=model, seed=seed)))
    if output:
        output.write_text(json.dumps([f.model_dump() for f in frames], indent=2), encoding="utf-8")
    else:
        _dump(frames)

@app.command()
def branch(repo_id: str, name: str, from_ref: str = "main") -> None:
    """Create a branch from a commit or branch."""
    _dump(_call(FrameGraft().create_branch(repo_id, name, from_ref)))

@app.command()
def edit(repo_id: str, branch_name: str, op: str, start_idx: int, end_idx: int,
         message: str, manifest: Path | None = None, preserve_audio: bool = True,
         expected_head: str | None = None) -> None:
    """Insert/replace/delete a range, optionally requiring a reviewed commit ID."""
    if op not in ("insert", "replace", "delete"):
        raise typer.BadParameter("op must be insert, replace, or delete")
    data = json.loads(manifest.read_text(encoding="utf-8")) if manifest else []
    if isinstance(data, dict):
        if "frames" not in data:
            raise typer.BadParameter("Manifest object must include frames")
        data = data["frames"]
    if not isinstance(data, list):
        raise typer.BadParameter("Manifest must contain a list of frame references")
    frames = [FrameRef.model_validate(f) for f in data]
    _dump(_call(FrameGraft().commit_range_edit(repo_id, branch_name, op, start_idx, end_idx,
                                            frames, message, preserve_audio=preserve_audio,
                                            expected_head=expected_head)))

@app.command()
def restore_snapshot(repo_id: str, branch_name: str, source_commit_id: str,
                     message: str, expected_head: str = typer.Option(...)) -> None:
    """Restore an exact snapshot, including audio, as a new commit on a reviewed head."""
    _dump(_call(FrameGraft().restore_snapshot(repo_id, branch_name, source_commit_id, expected_head, message)))

@app.command()
def restore_range(repo_id: str, branch_name: str, source_commit_id: str, source_start_idx: int,
                  source_end_idx: int, target_start_idx: int, target_end_idx: int,
                  message: str, expected_head: str = typer.Option(...)) -> None:
    """Restore an explicit half-open range from an immutable snapshot; at most 1000 frames per range."""
    _dump(_call(FrameGraft().restore_range(repo_id, branch_name, source_commit_id,
        source_start_idx, source_end_idx, target_start_idx, target_end_idx, expected_head, message)))

@app.command()
def revert_head(repo_id: str, branch_name: str, message: str, expected_head: str = typer.Option(...),
                parent_commit_id: str | None = None) -> None:
    """Restore the reviewed head's parent (select --parent-commit-id for a merge), without reset."""
    _dump(_call(FrameGraft().revert_head(repo_id, branch_name, expected_head, message,
                                      parent_commit_id=parent_commit_id)))

@app.command()
def prepare_patch(repo_id: str, branch_name: str, source_commit_id: str,
                  source_start_idx: int, source_end_idx: int, target_start_idx: int, target_end_idx: int,
                  expected_head: str = typer.Option(...),
                  audio_policy: PatchAudioPolicy = typer.Option(...)) -> None:
    """Print a reference-only patch JSON; never change the repository."""
    _dump(_call(FrameGraft().prepare_patch(repo_id, branch_name, source_commit_id,
        source_start_idx, source_end_idx, target_start_idx, target_end_idx, expected_head, audio_policy)))

@app.command()
def validate_patch(repo_id: str, branch_name: str, patch_file: Path) -> None:
    """Validate patch JSON, referenced objects and the reviewed target without applying."""
    try:
        patch = read_patch_file(patch_file)
    except FrameGraftError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(1) from exc
    _dump(_call(FrameGraft().validate_patch(repo_id, branch_name, patch)))

@app.command()
def apply_patch(repo_id: str, branch_name: str, patch_file: Path, message: str,
                reviewed_patch_id: str = typer.Option(...)) -> None:
    """Apply reviewed patch JSON; reject an altered patch or changed target head."""
    try:
        patch = read_patch_file(patch_file)
    except FrameGraftError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(1) from exc
    _dump(_call(FrameGraft().apply_patch(repo_id, branch_name, patch, reviewed_patch_id, message)))

@app.command()
def diff(repo_id: str, ref_a: str, ref_b: str) -> None:
    """Show manifest diff hunks; coarse=true marks a bounded-search fallback."""
    _dump(_call(FrameGraft().diff_commits(repo_id, ref_a, ref_b)))

@app.command()
def inspect(repo_id: str, ref: str, start_idx: int, end_idx: int, step: int = 1) -> None:
    """Show thumbnail paths, frame hashes and QA metadata."""
    _dump(_call(FrameGraft().inspect_frames(repo_id, ref, start_idx, end_idx, step)))

@app.command()
def merge(repo_id: str, source: str, target: str = "main",
          expected_source_head: str | None = None, expected_target_head: str | None = None) -> None:
    """Merge branches, optionally checking the reviewed source and target commit IDs."""
    _dump(_call(FrameGraft().merge_branch(repo_id, source, target,
        expected_source_head=expected_source_head, expected_target_head=expected_target_head)))

@app.command()
def export(repo_id: str, ref: str, output_path: Path) -> None:
    """Export a commit or branch as an MP4."""
    _dump(_call(FrameGraft().export_video(repo_id, ref, str(output_path))))

@app.command()
def export_range(repo_id: str, ref: str, start_idx: int, end_idx: int, output_path: Path) -> None:
    """Export a specific frame range without changing history."""
    _dump(_call(FrameGraft().export_range(repo_id, ref, start_idx, end_idx, str(output_path))))

if __name__ == "__main__":
    app()
