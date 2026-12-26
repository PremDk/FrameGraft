"""Two-stage, provider-neutral stdio MCP demo using only synthetic local media.

Requires the installed FrameGraft package, MCP SDK and FFmpeg; no engine imports,
API accounts or AI calls. The prepare phase creates a fresh isolated workspace.
The apply phase requires the ID independently retained after external review.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import CallToolResult, ImageContent, TextContent

FPS, WIDTH, HEIGHT = 12, 64, 64
TOTAL, START, END = 12, 4, 7
BRANCH = "repair"
REQUIRED_TOOLS = {
    "list_repositories", "init_repo", "list_branches", "describe_ref", "create_branch",
    "ingest_clip", "commit_range_edit", "get_manifest_range", "inspect_frames",
    "get_anchor_frames", "export_range", "export_video", "prepare_patch", "validate_patch",
    "apply_patch", "diff_commits", "log_commits",
}


class DemoError(RuntimeError):
    pass


def require(condition: bool, message: str) -> None:
    if not condition:
        raise DemoError(message)


def write_json(path: Path, data: Any) -> None:
    with path.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, indent=2, ensure_ascii=False)
        stream.write("\n")


def read_json(path: Path) -> dict[str, Any]:
    with path.open("rb") as stream:
        raw = stream.read(512 * 1024 + 1)
    require(len(raw) <= 512 * 1024, f"Unexpectedly large JSON: {path.name}")
    data = json.loads(raw)
    require(isinstance(data, dict), f"Expected a JSON object: {path.name}")
    return data


@asynccontextmanager
async def connect(workspace: Path, *, save_contract: bool = False) -> AsyncIterator[ClientSession]:
    # Do not inherit FRAMEGRAFT_HOME: each demo has its own explicit local store.
    server = StdioServerParameters(command=sys.executable, args=["-m", "framegraft.mcp_server"],
                                   env={**os.environ, "FRAMEGRAFT_HOME": str(workspace / "store")})
    async with stdio_client(server) as (read, write):
        async with ClientSession(read, write) as session:
            initialized = await session.initialize()
            page = await session.list_tools()
            tools = list(page.tools)
            while page.nextCursor:
                page = await session.list_tools(cursor=page.nextCursor)
                tools.extend(page.tools)
            missing = REQUIRED_TOOLS - {tool.name for tool in tools}
            require(not missing, f"Server lacks required tools: {sorted(missing)}")
            if save_contract:
                write_json(workspace / "mcp-contract.json", {
                    "initialize": initialized.model_dump(mode="json", by_alias=True, exclude_none=True),
                    "tools": [t.model_dump(mode="json", by_alias=True, exclude_none=True) for t in tools],
                })
            yield session


async def call(session: ClientSession, tool_name: str, **args: Any) -> CallToolResult:
    result = await session.call_tool(tool_name, args)
    if result.isError:
        detail = "; ".join(c.text for c in result.content if isinstance(c, TextContent))
        raise DemoError(f"{tool_name}: {detail or 'MCP tool error'}")
    return result


async def structured(session: ClientSession, tool_name: str, **args: Any) -> dict[str, Any]:
    result = await call(session, tool_name, **args)
    require(isinstance(result.structuredContent, dict), f"{tool_name}: structuredContent is required")
    return result.structuredContent


async def value(session: ClientSession, tool_name: str, **args: Any) -> Any:
    # MCP FastMCP wraps primitive and list return types under result.
    data = await structured(session, tool_name, **args)
    require("result" in data, f"{tool_name}: missing result wrapper")
    return data["result"]


async def save_images(session: ClientSession, workspace: Path, name: str, prefix: str,
                      mime: str, suffix: str, count: int, **args: Any) -> None:
    result = await call(session, name, **args)
    images = [c for c in result.content if isinstance(c, ImageContent)]
    metadata = [json.loads(c.text) for c in result.content if isinstance(c, TextContent)]
    require(len(images) == len(metadata) == count, f"{name}: unexpected content count")
    for item, img in zip(metadata, images, strict=True):
        require(img.mimeType == mime, f"{name}: unexpected image MIME type")
        with (workspace / f"{prefix}-{item['index']}.{suffix}").open("xb") as stream:
            stream.write(base64.b64decode(img.data, validate=True))
    write_json(workspace / f"{prefix}-metadata.json", metadata)


def ffmpeg(*args: str) -> None:
    subprocess.run([os.environ.get("FRAMEGRAFT_FFMPEG", "ffmpeg"), "-hide_banner", "-v", "error",
                    "-nostdin", *args], check=True, timeout=60)


def make_fixtures(workspace: Path) -> None:
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=64x64:rate=12:duration=1",
           "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=1",
           "-t", "1", "-c:v", "libx264", "-threads", "1", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-ac", "2", str(workspace / "original-input.mp4"))
    ffmpeg("-f", "lavfi", "-i", "color=red:size=64x64:rate=12:duration=0.25",
           "-frames:v", str(END-START), "-c:v", "libx264", "-threads", "1",
           "-pix_fmt", "yuv420p", "-an", str(workspace / "alternate-input.mp4"))


async def prepare(workspace: Path) -> dict[str, Any]:
    # Exclusive mkdir: do not overwrite even an existing empty workspace.
    workspace.mkdir(parents=False, exist_ok=False)
    make_fixtures(workspace)
    async with connect(workspace, save_contract=True) as session:
        require(await value(session, "list_repositories") == [], "Expected a new empty store")
        repo = await value(session, "init_repo", name="Synthetic reviewed repair", fps=FPS,
                           width=WIDTH, height=HEIGHT)
        root = (await structured(session, "describe_ref", repo_id=repo, ref="main"))["commit_id"]
        original = await value(session, "ingest_clip", repo_id=repo,
                               video_path=str(workspace / "original-input.mp4"))
        require(len(original) == TOTAL and all(f["audio_hash"] is not None for f in original),
                "Unexpected original frame/audio count")
        base = await value(session, "commit_range_edit", repo_id=repo, branch="main", op="insert",
                           start_idx=0, end_idx=0, frames=original, message="Publish synthetic base",
                           expected_head=root)
        await value(session, "create_branch", repo_id=repo, branch_name="alternate", from_ref=root)
        alternate = await value(session, "ingest_clip", repo_id=repo,
                                video_path=str(workspace / "alternate-input.mp4"))
        require(len(alternate) == END-START and all(f["audio_hash"] is None for f in alternate),
                "Unexpected alternate frame/audio count")
        source = await value(session, "commit_range_edit", repo_id=repo, branch="alternate",
                             op="insert", start_idx=0, end_idx=0, frames=alternate,
                             message="Publish supplied alternate", expected_head=root)
        await value(session, "create_branch", repo_id=repo, branch_name=BRANCH, from_ref=base)
        await save_images(session, workspace, "inspect_frames", "shot", "image/jpeg", "jpg", END-START,
                          repo_id=repo, ref=base, start_idx=START, end_idx=END)
        await save_images(session, workspace, "get_anchor_frames", "anchor", "image/png", "png", 2,
                          repo_id=repo, ref=base, indices=[START-1, END])
        await value(session, "export_range", repo_id=repo, ref=base, start_idx=START, end_idx=END,
                    output_path=str(workspace / "shot-before.mp4"))
        await value(session, "export_video", repo_id=repo, ref=source,
                    output_path=str(workspace / "shot-alternate.mp4"))
        await value(session, "export_video", repo_id=repo, ref=base,
                    output_path=str(workspace / "original.mp4"))

        patch = await structured(session, "prepare_patch", repo_id=repo, branch=BRANCH,
                                 source_commit_id=source, source_start_idx=0, source_end_idx=END-START,
                                 target_start_idx=START, target_end_idx=END, expected_head=base,
                                 audio_policy="preserve_target")
        expected = [{"frame_hash": f["frame_hash"], "audio_hash": old["audio_hash"]}
                    for f, old in zip(alternate, original[START:END], strict=True)]
        require(patch["frames"] == expected, "Prepared refs differ from selected video and original audio")
        validation = await structured(session, "validate_patch", repo_id=repo, branch=BRANCH, patch=patch)
        require(validation["changed"] and validation["result_frame_count"] == TOTAL,
                "Expected a changed equal-duration patch")
        heads = {b["name"]: b["head"] for b in await value(session, "list_branches", repo_id=repo)}
        require(heads == {"main": base, "alternate": source, BRANCH: base}, "Preparation advanced a branch")

    write_json(workspace / "patch.json", patch)
    write_json(workspace / "validation.json", validation)
    state = {"demo_version": 1, "repo_id": repo, "base": base, "source": source, "root": root,
             "branch": BRANCH, "patch_id": patch["patch_id"]}
    write_json(workspace / "demo.json", state)
    return {**state, "workspace": str(workspace), "status": "awaiting_external_review",
            "review_files": ["shot-before.mp4", "shot-alternate.mp4", "patch.json", "validation.json",
                             "shot-4.jpg", "shot-5.jpg", "shot-6.jpg", "anchor-3.png", "anchor-7.png"]}


def probe(path: Path, *args: str) -> dict[str, Any]:
    raw = subprocess.check_output([os.environ.get("FRAMEGRAFT_FFPROBE", "ffprobe"), "-v", "error",
                                   *args, "-of", "json", str(path)], timeout=60)
    return json.loads(raw)


def packet_hashes(path: Path) -> list[str]:
    return [p["data_hash"] for p in probe(path, "-select_streams", "v:0", "-show_packets",
                "-show_data_hash", "sha256", "-show_entries", "packet=data_hash")["packets"]]


def pcm_hash(path: Path) -> str:
    pcm = subprocess.check_output([os.environ.get("FRAMEGRAFT_FFMPEG", "ffmpeg"), "-v", "error",
                                   "-nostdin", "-i", str(path), "-map", "0:a:0", "-f", "s16le",
                                   "-acodec", "pcm_s16le", "-ar", "48000", "-ac", "2", "pipe:1"],
                                  timeout=60)
    require(bool(pcm), "Expected exported audio")
    return hashlib.sha256(pcm).hexdigest()


async def apply(workspace: Path, reviewed_patch_id: str) -> dict[str, Any]:
    require(re.fullmatch("[0-9a-f]{64}", reviewed_patch_id) is not None,
            "Supply the independently reviewed full patch ID")
    state, patch = read_json(workspace / "demo.json"), read_json(workspace / "patch.json")
    require(state.get("demo_version") == 1 and state.get("branch") == BRANCH
            and (workspace / "store" / "framegraft.sqlite3").is_file(),
            "Not a prepared demo workspace")
    repo, base, source = state["repo_id"], state["base"], state["source"]
    require(state["patch_id"] == patch.get("patch_id") == reviewed_patch_id,
            "Reviewed patch ID differs from the prepared demo; no change applied")
    require((patch["repo_id"], patch["branch"], patch["expected_head"], patch["source_commit_id"]) ==
            (repo, BRANCH, base, source), "Patch scope differs from demo")
    for name in ("repaired.mp4", "result.json"):
        require(not (workspace / name).exists(), f"Output already exists: {name}")

    async with connect(workspace) as session:
        validation = await structured(session, "validate_patch", repo_id=repo, branch=BRANCH, patch=patch)
        require(validation["patch_id"] == reviewed_patch_id and validation["changed"]
                and validation["result_frame_count"] == TOTAL, "Patch is not the expected reviewed repair")
        applied = await structured(session, "apply_patch", repo_id=repo, branch=BRANCH, patch=patch,
                                   reviewed_patch_id=reviewed_patch_id, message="Apply reviewed synthetic shot")
        head = applied["commit_id"]
        # Application is already committed. A later export/diagnostic failure must
        # be surfaced, not silently retried or rolled back.
        before = (await structured(session, "get_manifest_range", repo_id=repo, ref=base,
                                   start_idx=0, end_idx=TOTAL))["frames"]
        after = (await structured(session, "get_manifest_range", repo_id=repo, ref=head,
                                  start_idx=0, end_idx=TOTAL))["frames"]
        changed = [i for i, (a, b) in enumerate(zip(before, after, strict=True))
                   if a["frame_hash"] != b["frame_hash"]]
        require(changed == list(range(START, END)), "Unexpected changed video refs")
        require(after[START:END] == patch["frames"] and before[:START] == after[:START]
                and before[END:] == after[END:], "Patch changed untouched refs")
        require([f["audio_hash"] for f in before] == [f["audio_hash"] for f in after],
                "Patch changed audio refs")
        diff = await value(session, "diff_commits", repo_id=repo, ref_a=base, ref_b=head)
        history = await structured(session, "log_commits", repo_id=repo, ref=head)
        require(history["commits"][0]["commit_id"] == head and
                history["commits"][0]["parents"] == [base], "Expected a new single-parent commit")
        heads = {b["name"]: b["head"] for b in await value(session, "list_branches", repo_id=repo)}
        require(heads == {"main": base, "alternate": source, BRANCH: head}, "Branch isolation failed")
        await value(session, "export_video", repo_id=repo, ref=head, output_path=str(workspace / "repaired.mp4"))

    original, repaired = workspace / "original.mp4", workspace / "repaired.mp4"
    old_packets, new_packets = packet_hashes(original), packet_hashes(repaired)
    require(len(old_packets) == len(new_packets) == TOTAL, "Unexpected exported packet count")
    changed_packets = [i for i, (a, b) in enumerate(zip(old_packets, new_packets, strict=True)) if a != b]
    require(changed_packets == changed, "Encoded packet changes differ from reviewed range")
    audio_sha = pcm_hash(original)
    require(audio_sha == pcm_hash(repaired), "Decoded exported audio differs")
    streams = probe(repaired, "-show_streams")["streams"]
    video = next(s for s in streams if s["codec_type"] == "video")
    audio = next(s for s in streams if s["codec_type"] == "audio")
    require((video["codec_name"], video["width"], video["height"], video["avg_frame_rate"],
             int(video["nb_frames"])) == ("h264", WIDTH, HEIGHT, f"{FPS}/1", TOTAL),
            "Unexpected repaired video stream")
    require(float(video["duration"]) == float(audio["duration"]) == TOTAL/FPS,
            "Unexpected repaired video/audio duration")
    report = {"status": "applied", "workspace": str(workspace), "application": applied, "branches": heads,
              "changed_frame_indices": changed, "changed_video_packet_indices": changed_packets,
              "unchanged_video_packets": TOTAL-len(changed_packets), "audio_refs_preserved": True,
              "decoded_audio_sha256": audio_sha, "video_duration_seconds": TOTAL/FPS,
              "audio_duration_seconds": float(audio["duration"]), "diff": diff, "history": history}
    write_json(workspace / "result.json", report)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    prep = sub.add_parser("prepare", help="Create an isolated store and prepare a synthetic patch")
    prep.add_argument("workspace", type=Path, help="New, nonexistent directory with an existing parent")
    app = sub.add_parser("apply", help="Explicitly apply the reviewed patch to the demo repair branch")
    app.add_argument("workspace", type=Path)
    app.add_argument("--reviewed-patch-id", required=True, help="Full ID retained from external review")
    args = parser.parse_args()
    try:
        workspace = args.workspace.expanduser().resolve()
        result = (asyncio.run(prepare(workspace)) if args.command == "prepare" else
                  asyncio.run(apply(workspace, args.reviewed_patch_id)))
    except (DemoError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        print(f"Demo error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
