"""Exercise installed wheel entry points in a fresh, disposable local store.

Run this with the clean venv's Python from outside the source checkout.
No provider credentials, network service, or existing media/store required.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def installed_entry(name: str) -> str:
    suffix = ".exe" if os.name == "nt" else ""
    path = Path(sys.executable).parent / (name + suffix)
    if not path.is_file():
        raise RuntimeError(f"Installed console entry point missing: {path}")
    return str(path)


async def smoke(workspace: Path) -> dict:
    env = {**os.environ, "FRAMEGRAFT_HOME": str(workspace / "store")}
    env.pop("PYTHONPATH", None)
    cli = installed_entry("framegraft")
    server = installed_entry("framegraft-mcp")
    preflight = subprocess.run([cli, "doctor"], cwd=workspace, env=env,
                               capture_output=True, text=True, timeout=30)
    initial = json.loads(preflight.stdout)
    if preflight.returncode != 2 or initial["store_state"] != "uninitialized" or (workspace / "store").exists():
        raise RuntimeError(f"Unexpected fresh-store preflight: {initial}")
    clip = workspace / "source.mp4"
    subprocess.run([initial["ffmpeg_path"], "-v", "error", "-f", "lavfi", "-i",
                    "color=green:size=64x64:rate=12:duration=0.25", "-c:v", "libx264",
                    "-threads", "1", str(clip)], cwd=workspace, env=env, check=True, timeout=30)
    params = StdioServerParameters(command=server, env=env, cwd=workspace)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            negotiated = await session.initialize()
            tools = {tool.name for tool in (await session.list_tools()).tools}
            required = {"doctor", "init_repo", "describe_ref", "ingest_clip", "commit_range_edit", "export_video"}
            if not required <= tools:
                raise RuntimeError(f"Missing MCP tools: {required - tools}")

            async def call(name: str, args: dict):
                result = await session.call_tool(name, args)
                if result.isError or result.structuredContent is None:
                    raise RuntimeError(f"{name} failed: {result.content}")
                return result.structuredContent

            repo = (await call("init_repo", {"name": "wheel-smoke", "width": 64, "height": 64, "fps": 12}))["result"]
            report = await call("doctor", {})
            if report["status"] != "ready":
                raise RuntimeError(f"Initialized store not ready: {report}")
            head = (await call("describe_ref", {"repo_id": repo}))["commit_id"]
            frames = (await call("ingest_clip", {"repo_id": repo, "video_path": str(clip)}))["result"]
            if len(frames) != 3:
                raise RuntimeError("Unexpected frame count")
            commit = (await call("commit_range_edit", {"repo_id": repo, "branch": "main", "op": "insert",
                "start_idx": 0, "end_idx": 0, "frames": frames, "message": "wheel smoke", "expected_head": head}))["result"]
            output = workspace / "result.mp4"
            await call("export_video", {"repo_id": repo, "ref": "main", "output_path": str(output)})
            if not output.is_file() or output.stat().st_size == 0:
                raise RuntimeError("Installed server produced no export")
    status = subprocess.run([cli, "status", repo], cwd=workspace, env=env,
                            capture_output=True, text=True, check=True, timeout=30)
    actual = json.loads(status.stdout)
    if actual["commit_id"] != commit or actual["frame_count"] != 3:
        raise RuntimeError("CLI and MCP disagree on committed timeline")
    return {"status": "passed", "package_version": initial["package_version"],
            "python_version": initial["python_version"], "ffmpeg_version": initial["ffmpeg_version"],
            "mcp_version": initial["mcp_version"], "protocol_version": negotiated.protocolVersion,
            "tools_discovered": len(tools), "frame_count": actual["frame_count"],
            "exported_bytes": output.stat().st_size}


def main():
    spec = importlib.util.find_spec("framegraft")
    if sys.prefix == sys.base_prefix or spec is None or spec.origin is None:
        raise RuntimeError("Install the wheel in a clean virtual environment first")
    origin = Path(spec.origin).resolve()
    if not origin.is_relative_to(Path(sys.prefix).resolve()):
        raise RuntimeError(f"FrameGraft is imported outside the venv: {origin}")
    with tempfile.TemporaryDirectory(prefix="framegraft-wheel-smoke-") as tmp:
        report = asyncio.run(asyncio.wait_for(smoke(Path(tmp)), timeout=90))
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
