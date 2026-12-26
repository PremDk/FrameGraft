# FrameGraft — Git for video

**FrameGraft is an open-source, frame-level version control engine and Model Context Protocol (MCP) server for AI video editing.** Creators and AI agents can branch a long video, compare versions with a frame-by-frame diff, and patch specific frames without re-rendering the entire video. Use it with [Claude Desktop or ChatGPT](#external-ai-tools-via-mcp) through a compatible connection, or run it locally with Python and FFmpeg.

**How do I fix a few bad frames in an AI-generated video?** Suppose a mug disappears for one second in an otherwise usable 24 fps shot. Supply 24 corrected frames, try them on a branch, check the diff and export the result. The original version stays available. FrameGraft handles the edit and history. You or an external tool identify the defect and supply the replacement.

[Install](#install) · [Try the demo](#try-a-repair-without-your-own-footage) · [Use your own video](#repair-three-frames-in-your-own-video) · [Connect an AI assistant](#external-ai-tools-via-mcp) · [MIT license](LICENSE)

## What gets re-encoded?

FrameGraft normalizes footage to a project profile during import. This first pass takes time and disk space. Branches share stored media. An edit changes frame and audio references, and MP4 export copies the stored H.264 video packets and encodes aligned AAC audio. Export still writes a complete file. Unchanged frames retain their imported identities, which can differ from the original camera or generator output.

Local-first Python MVP (v0.1.0). The engine exposes MCP, a CLI and a Python API. It runs without a model subscription, API key or graphical editor. External AI clients have their own requirements. See the [product scope](docs/product-scope.md), [implementation details](docs/implementation.md) and [roadmap](docs/roadmap.md).

## Install

Install [Git](https://git-scm.com/downloads), [Python 3.11 or newer](https://www.python.org/downloads/) and [FFmpeg](https://ffmpeg.org/download.html) including `ffprobe`. Put the executables on PATH. Use a build with libx264, AAC and the setts bitstream filter. FFmpeg 7.1 has been tested.

Install FFmpeg separately on the machine running FrameGraft. The Python package calls the local `ffmpeg` and `ffprobe` programs and does not include either executable. If they are outside PATH, set `FRAMEGRAFT_FFMPEG` and `FRAMEGRAFT_FFPROBE` to their absolute paths.

```sh
git clone https://github.com/PremDk/FrameGraft.git
cd FrameGraft
ffmpeg -version
ffprobe -version
```

**Windows PowerShell** (use `python` if the `py` launcher is unavailable)

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
$env:FRAMEGRAFT_HOME = Join-Path $HOME "FrameGraftMedia"
```

**macOS or Linux**

```sh
python3 -m venv .venv
. .venv/bin/activate
export FRAMEGRAFT_HOME="$HOME/FrameGraftMedia"
```

**All platforms** — run these from the cloned folder with the environment active.

```sh
python --version
python -m pip install .
framegraft --help
framegraft doctor
```

Confirm Python is 3.11+. On a first run, `doctor` can return **exit 2** because no database exists. If that is the only warning, proceed. **Exit 1** means a blocking problem. Fix the reported checks first. **Exit 0** means ready. See [diagnostics](docs/doctor.md) and the [installed wheel check](docs/doctor.md#clean-wheel-smoke).

### Try a repair without your own footage

The bundled example starts a local MCP server and creates synthetic footage. Use a new directory name for each run. It keeps its own store separate from your projects.

```sh
python examples/mcp_reviewed_repair.py prepare ../framegraft-demo
```

Expect `awaiting_external_review`. Open `shot-before.mp4` and `shot-alternate.mp4` in `../framegraft-demo`, inspect `patch.json` and `validation.json`, and keep the printed `patch_id` separately. If you approve, replace `REVIEWED_PATCH_ID` below with that 64-character value.

```sh
python examples/mcp_reviewed_repair.py apply ../framegraft-demo --reviewed-patch-id REVIEWED_PATCH_ID
```

Compare `original.mp4` with `repaired.mp4` in the demo folder. In `result.json`, look for `applied`, changed frame indices `[4, 5, 6]` and preserved audio. The demo checks unchanged video packets and decoded audio. See the [MCP client walkthrough](docs/mcp-compatibility.md).

### Setup troubleshooting

- **Command missing** — reactivate the virtual environment in each new terminal and set the same absolute `FRAMEGRAFT_HOME`. Without it the default is `.framegraft/` in the working directory. Run `framegraft repositories` to find existing IDs.
- **PowerShell blocks activation** — use `.\.venv\Scripts\python.exe` and `.\.venv\Scripts\framegraft.exe` in place of `python` and `framegraft` without changing execution policy.
- **FFmpeg missing in a desktop app** — restart the app after updating PATH or configure absolute `FRAMEGRAFT_FFMPEG` and `FRAMEGRAFT_FFPROBE` paths in its server environment.
- **Large project** — check free disk with `framegraft doctor` and test a representative short clip first. Keep stores, generated media and credentials out of Git.

## Repair three frames in your own video

Use a fresh working folder containing `input.mp4` (at least nine frames) and a silent three-frame `patch.mp4` at 24 fps. The example uses a 1280 × 720 profile. Adjust the profile to your footage before importing. Ranges are zero-based with an exclusive end, so `5 8` selects frames 5, 6 and 7.

Create a project and copy the printed ID without JSON quotes. Substitute it for `REPO_ID` throughout.

```sh
framegraft init "Anime episode 1" --fps 24 --width 1280 --height 720
framegraft doctor
framegraft ingest REPO_ID input.mp4 --output original.json
framegraft edit REPO_ID main insert 0 0 "Initial footage" --manifest original.json
framegraft branch REPO_ID fix/sword
framegraft ingest REPO_ID patch.mp4 --output patch.json --prompt "Repair sword continuity"
framegraft edit REPO_ID fix/sword replace 5 8 "Repair frames 5 through 7" --manifest patch.json
framegraft diff REPO_ID main fix/sword
framegraft inspect REPO_ID fix/sword 4 9
framegraft export REPO_ID fix/sword repaired.mp4
```

Review `repaired.mp4` alongside the input. Leave `main` untouched while testing. To accept the reviewed branch in this single-user example, run `framegraft merge REPO_ID fix/sword`. For concurrent work, use [reviewed patches](#reviewed-portable-patches) to guard against stale edits.

The patch in this example must contain exactly three normalized frames to keep the original timeline length. If a same-length replacement clip has no audio, original audio is preserved by default; disable with `--no-preserve-audio` on edit. If the patch has audio, its audio replaces the old range. For longer/shorter patches, duration changes; unvoiced frames remain silent.

## External AI tools via MCP

### Claude Desktop

In [Claude Desktop settings](https://modelcontextprotocol.io/docs/develop/connect-local-servers), open **Developer → Edit Config**. Merge the `framegraft` entry into any existing `mcpServers` object. Replace both example paths below. Run `python -c "import sys; print(sys.executable)"` in the activated environment to find the command path. Save, fully quit and reopen Claude Desktop.

The client can start the local stdio server using the CLI entry point `framegraft-mcp`, or `python -m framegraft.mcp_server`. Configure a compatible MCP client to launch the Python executable inside the virtual environment. Use an **absolute** store path so CLI and MCP share a repository:

```json
{
  "mcpServers": {
    "framegraft": {
      "command": "/absolute/path/to/.venv/bin/python",
      "args": ["-m", "framegraft.mcp_server"],
      "env": {"FRAMEGRAFT_HOME": "/absolute/path/to/media-store"}
    }
  }
}
```

On Windows use the corresponding absolute `.venv\\Scripts\\python.exe` path (escape backslashes in JSON). This is a local, trusted-client server, not an authenticated HTTP service exposed to the internet. The server may access media paths available to the running OS user. Only connect trusted MCP clients and approve media paths.

### ChatGPT

A GitHub link alone does not connect ChatGPT to your local files. If your workspace supports custom MCP servers and you have tunnel permissions, use the [OpenAI Secure MCP Tunnel guide](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels).

1. Follow the guide to create a tunnel and configure the tunnel client with its runtime key. Keep credentials out of chat and Git.
2. Use the local stdio profile with the absolute virtual environment executable `/absolute/path/to/.venv/bin/framegraft-mcp` (Windows uses `.venv\\Scripts\\framegraft-mcp.exe`). Ensure the launched process has the same `FRAMEGRAFT_HOME` and FFmpeg paths as the CLI. Run the tunnel client's diagnostics and start the profile.
3. Follow [Connect from ChatGPT](https://developers.openai.com/apps-sdk/deploy/connect-chatgpt) to add a custom MCP server, choose the tunnel and review the available tools. Restrict access to trusted users. FrameGraft ships a local stdio server and has no built-in public endpoint or authentication.

If your account lacks these features, a coding agent with terminal access to a checkout and local media can use the CLI. The [local demo](#try-a-repair-without-your-own-footage) works independently of either vendor.

### Verify the connection

Try this prompt in your connected client first.

> Use FrameGraft's doctor tool. Report the store path, status and any warnings. Do not create a project or edit files.

For your first real edit, use absolute paths accessible **on the machine running FrameGraft**. Replace the paths and project ID in this prompt after importing your source.

> Use FrameGraft to inspect frames 4 through 8 of main in REPO_ID. Create a repair branch from the inspected commit. Try replacing frames 5 through 7 with the silent clip /media/patch.mp4 only if it has three frames at the project rate. Keep the original audio. Show me the diff and export the branch to a new file /media/review.mp4. Stop before merging.

### MCP tool reference

| Tool | Purpose |
|---|---|
| doctor | Non-mutating local deployment preflight and actionable warnings/errors |
| list_repositories | Discover projects and their media profiles |
| list_branches | Discover branches and current commit IDs |
| log_commits | Read bounded commit history with a pinned continuation cursor |
| describe_ref | Resolve a branch or commit to immutable snapshot metadata |
| get_manifest_range | Retrieve reusable references from an existing timeline |
| init_repo | Create repository with canonical profile |
| ingest_clip | Normalize media and return frame/audio references |
| fsck | Read-only versioned repository integrity audit |
| create_backup | Back up the quiescent whole local store to a new directory |
| verify_backup | Read-only verify archived database/history and media checksums |
| recover_backup | Verify and recover into a fresh local store, never overwrite |
| create_branch | Isolate edits without media duplication |
| commit_range_edit | Insert, replace or delete ranges |
| restore_snapshot | Restore an exact immutable snapshot as a new guarded commit |
| restore_range | Restore selected frame/audio refs into an explicitly reviewed range |
| revert_head | Restore the reviewed current head's selected parent snapshot |
| prepare_patch | Read-only pinned reference-only patch JSON with explicit audio policy |
| validate_patch | Verify patch identity, expected result, media presence and reviewed target |
| apply_patch | Apply only an explicitly reviewed patch ID; reject stale target |
| diff_commits | Compare frame/audio identity; coarse=true marks bounded-search fallback |
| inspect_frames | Receive metadata and actual JPEG thumbnails |
| get_anchor_frames | Retrieve full-resolution decoded PNG boundary frames |
| update_frame_qa | Record agent-provided QA scores and flags |
| merge_branch | Fast-forward or combine compatible edits; report conflicts |
| export_video | Stream-copy video and mux aligned AAC audio |
| export_range | Export a selected segment without changing history |

The external AI client supplies corrected footage from any source (including an existing alternate take or a separately generated or manually prepared clip). FrameGraft does not generate, analyze or repair the footage itself; it applies the requested edit to the video timeline and tracks versions.

### Existing projects and safe partial edits

Use the same capabilities from the CLI:

```sh
framegraft repositories
framegraft branches REPO_ID
framegraft status REPO_ID --ref main
framegraft export-range REPO_ID main 480 552 segment.mp4
framegraft manifest REPO_ID OLD_COMMIT_ID 480 552 > old-shot.json
```

The CLI and MCP support reusable frame-reference pages of up to 1,000 frames from immutable commits. The manifest JSON can be used as an edit input without re-ingest; use the same repository. Pass `--expected-head REVIEWED_COMMIT_ID` to `framegraft edit` or `expected_head` to the MCP edit tool to reject stale changes. Merge optionally accepts the reviewed source and target commit IDs. Use resolved commit IDs instead of moving branch names for reproducible previews and comparisons.

A compatible MCP host or local scripting environment is required; FrameGraft cannot independently make every external AI application support MCP or local files. See [product scenarios](docs/product-scope.md).

## Architecture

```text
CLI / MCP -> FrameGraft service -> SQLite (repositories, branches, commits, metadata)
                |
                +-> FFmpeg media worker -> profile-sharded CAS (TS, JPEG, WAV)
                |
                +-> diff / range edit / three-way merge
```

## Commit history

```sh
framegraft log REPO_ID --ref main --limit 20
framegraft log REPO_ID --cursor NEXT_CURSOR --limit 20
```

The Python and MCP `log_commits` operation returns metadata for reachable commits, including both merge parents, in a deterministic order. Use the returned immutable `anchor_commit_id` and `next_cursor` to continue even if the branch advances. Each page contains at most 100 summaries; no media or manifest loading. See [history v1](docs/history.md) for ordering, cursor details and errors.

## Non-destructive restore and revert

```sh
framegraft restore-snapshot REPO_ID main SOURCE_COMMIT "Restore approved cut" --expected-head REVIEWED_HEAD
framegraft restore-range REPO_ID main SOURCE_COMMIT 4 8 12 16 "Restore shot" --expected-head REVIEWED_HEAD
framegraft revert-head REPO_ID main "Undo latest edit" --expected-head REVIEWED_HEAD
```

The equivalent Python and MCP operations require a reviewed target head and immutable source commit ID (or a direct parent for revert). The exact source video and audio hashes, including null audio, are restored; other refs and history remain unchanged. A changed timeline creates a new single-parent commit, not a reset. A merge head requires explicit parent selection. See the [restore v1 contract](docs/restore.md) for bounds, typed results and errors.

## Reviewed portable patches

```sh
framegraft prepare-patch REPO_ID main SOURCE_COMMIT 4 8 12 16 --expected-head REVIEWED_HEAD --audio-policy preserve_target > patch.json
framegraft validate-patch REPO_ID main patch.json
framegraft apply-patch REPO_ID main patch.json "Apply reviewed shot" --reviewed-patch-id REVIEWED_PATCH_ID
```

Prepare and validate are read-only. Exchange the version-1 JSON between tools, review its exact frame/audio selection and retain its patch ID separately before applying. `source` copies source audio (including null); `preserve_target` copies target audio exactly for equal-length ranges. Apply revalidates the manifest and requires its reviewed checksum and original target head. The patch is bound to an existing same-repository branch/profile and contains references, not media files; it does not transfer media between independent stores. See the [portable patch contract](docs/patches.md).

## Diff and merge safety

Equal-duration snapshots are compared positionally; different lengths use a bounded Myers sequence diff over complete frame/audio references. A hunk with `coarse: true` is an exact but potentially nonminimal fallback. For a two-sided divergent merge, the engine rejects ambiguous length-changing alignments (including repeated frames), budget exhaustion, overlapping edits and touching insertion boundaries. Both captured branch heads are checked in the target write transaction. Use explicitly reviewed range edits when an automatic merge is rejected. See the [diff/merge contract](docs/diff-merge.md).

## Local backup and recovery

Stop all store writers before creating a backup. Supply fresh, user-approved paths outside the source store:

```sh
framegraft backup /approved/path/new-backup --quiescent
framegraft verify-backup /approved/path/new-backup
framegraft recover-backup /approved/path/new-backup /approved/path/new-recovered-store
```

The backup contains a coherent SQLite snapshot (including committed WAL data), all canonical media and full history, verified SHA-256 manifest, and original stored integrity checks. Recovery is non-destructive and publishes only a complete verified new store; configure FRAMEGRAFT_HOME explicitly to use it afterward. Legacy encoded files without original checksum evidence remain incomplete. No cloud or infrastructure requirements beyond adequate local disk space and filesystem support. See [backup v1](docs/backup.md) for quiescence, reports, platform limits and storage requirements.

## Repository integrity (fsck)

Run a read-only audit before sharing or archiving a project:

```sh
framegraft fsck REPO_ID
framegraft fsck REPO_ID --deep
```

The Python service `await graph.fsck(repo_id, deep=False)` and MCP `fsck` tool return the same version-1 JSON model. The command checks branch/commit identity and parent links, repository-scoped registration and metadata, and distinct video, thumbnail and audio objects referenced by all stored commits in the selected repository, including historical snapshots. It reads the original stored-byte checksums for newly published video/preview objects and verifies WAV PCM hashes. The default checks TS packet framing and JPEG decoding; `--deep` additionally decodes each distinct TS and verifies one native-size frame. It can be slow for large projects.

| Status | CLI exit | Meaning |
| --- | --- | --- |
| `ok` | 0 | All requested checks passed |
| `corrupt` | 1 | At least one integrity error |
| `incomplete` | 2 | No detected errors, but original encoded-byte checksums absent for legacy/interrupted-ingest objects |

Operational failures also exit 1. Issue counts cover all findings; up to 100 details are returned (errors prioritized). Existing objects are not automatically fingerprinted from potentially corrupted bytes. The audit neither repairs, deletes, nor rewrites anything; it does not check uncommitted media, the entire SQLite store, or detect coordinated tampering with files and the checksum database. Run on a quiescent store for the most reliable result. See [integrity contract](docs/integrity.md).

## Input media normalization

The first timed video stream defines frame zero. Variable-frame-rate input is sampled onto the repository's integer FPS using FFmpeg; frame count after normalization determines duration. A selected audio stream is aligned to the video start, trimmed or zero-padded to its duration (missing audio remains absent). Portrait and other square-pixel inputs fit within the repository dimensions with black bars rather than stretching. Inputs without a usable video start timestamp or with non-square pixels must be remuxed/converted first; unusual timestamp discontinuities, edit lists, rotation and HDR are not broadly validated. See [implementation decisions](docs/implementation.md).

## Media correctness benchmarks

Run `python -m benchmarks.media` from a source checkout for generated 720p/1080p at 24/30 FPS. Longer workloads, the ingest profiler and native 4K/8K smoke fixtures are opt-in; see [fixture recipes, validation and measurements](docs/media-benchmarks.md). No private footage or AI service is needed.

## License

FrameGraft is released under the [MIT License](LICENSE). Third-party software and footage remain subject to their own terms.

## Development

For an editable development install, run `python -m pip install -e ".[dev]"` and `python -m pytest -q`. See the [Git semantics map](docs/git-semantics.md).

See [AGENTS.md](AGENTS.md) for contribution guidance.
