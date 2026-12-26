# Local MCP client interoperability and reviewed repair

FrameGraft exposes deterministic local video-editing operations through standard **stdio MCP**, Python and CLI. No model, provider API key, internet request or image generation is required. A compatible host must be able to launch the installed Python process and expose user-approved local media paths. A web-only chat, remote MCP transport, or proprietary model-specific connector is not implied by this interface.

## Runnable two-stage example

Prerequisites: Python 3.11+, installed FrameGraft (including its MCP SDK dependency), and FFmpeg/ffprobe as described in [README](../README.md). From the source repository (activated virtual environment):

```sh
python examples/mcp_reviewed_repair.py prepare /absolute/path/to/new-demo
```

Use a new, nonexistent directory outside the source repo with an existing parent. On Windows supply an absolute Windows path. The script intentionally refuses an existing directory, runs a fresh server process with `FRAMEGRAFT_HOME` set to the demo's own `store/` directory, and does not touch the user's inherited store. It generates tiny original synthetic footage locally (64×64, 12 fps, 12 frames with a tone track) and a supplied silent three-frame alternate. It is a deterministic example, **not an AI quality evaluation or a realistic visual repair**.

The client initializes MCP, enumerates tools (including continuation pages), confirms required names, and uses only the public MCP calls (no FrameGraft engine import). It creates an empty repo, ingests/publishes original and alternate snapshots using reviewed expected heads, isolates `repair` at original main, requests native JPEG shot thumbnails and PNG boundary anchors, exports [4,7) and the alternate, and prepares a patch preserving the original audio. It validates without changing the repair branch. Output stdout is JSON; server diagnostics go to stderr.

Review the artifacts in the workspace:

| Artifact | Purpose |
| --- | --- |
| original-input.mp4, alternate-input.mp4 | Local synthetic input fixtures |
| original.mp4, shot-before.mp4, shot-alternate.mp4 | Canonical original and candidate preview exports for external review |
| shot-4.jpg through shot-6.jpg; anchor-3.png, anchor-7.png | Native MCP image content saved by the client |
| shot-metadata.json, anchor-metadata.json | Image-associated frame metadata |
| mcp-contract.json | Machine-readable negotiated initialize result and complete live tools/list schemas, generated directly from the running server |
| patch.json, validation.json | Versioned reference-only patch and read-only expected result |
| demo.json | Demo IDs and scope for the separate apply process; this is not approval |

Review the proposed source/target ranges, audio policy, exact duration and patch ID; inspect the preview files. Retain the full **reviewed patch ID independently** from the incoming manifest. If you decide to apply the synthetic edit, explicitly pass that ID; replace the uppercase placeholder with the actual reviewed 64-character ID:

```sh
python examples/mcp_reviewed_repair.py apply /absolute/path/to/new-demo --reviewed-patch-id REVIEWED_PATCH_ID
```

A new client/server process reads the prepared manifest, checks the explicitly supplied ID and scope, calls validate_patch and apply_patch, reads the result manifest, diff and history, verifies unchanged main/alternate heads, and exports repaired.mp4. It compares all encoded video packet hashes, complete audio-reference sequences and decoded PCM output; probes native stream dimensions, FPS, frame count and one-second A/V durations. result.json contains those checks, branch/commit IDs, diff and history. Nine of 12 video packets must remain identical, indices 4,5,6 change, all audio refs and decoded exported audio must match. These are deterministic media checks only, not approval of artistic continuity.

Preparation and application are separate commands: there is no auto-approve flag, no built-in visual scorer, and no automatic merge into main. Reject a wrong reviewed ID, missing argument, stale head, absent file/object or tool error; do not retry against a newer head. A successful branch update is independent of subsequent export/diagnostics. If export or a diagnostic fails after apply, inspect repair via describe_ref/status and log rather than replay; export the committed immutable ID explicitly to a new output path. The demo refuses existing result outputs. Generated files/stores are local, private, and should stay out of Git.

## CLI interoperability counterpart

Use a prepared workspace from the first command, but **before** applying; do not execute both apply methods. CLI and MCP can share the exact same local store. Example for a POSIX shell (the CLI commands themselves also work on Windows; set the environment variable appropriately):

```sh
WORKSPACE=/absolute/path/to/new-demo
export FRAMEGRAFT_HOME="$WORKSPACE/store"
# Set the actual IDs from demo.json / the prepare response:
REPO=REPO_ID
BASE=BASE_COMMIT_ID
SOURCE=SOURCE_COMMIT_ID

python -m framegraft.cli repositories
python -m framegraft.cli branches "$REPO"
python -m framegraft.cli status "$REPO" --ref repair
python -m framegraft.cli manifest "$REPO" "$BASE" 4 7
python -m framegraft.cli inspect "$REPO" "$BASE" 4 7
python -m framegraft.cli prepare-patch "$REPO" repair "$SOURCE" 0 3 4 7 \
  --expected-head "$BASE" --audio-policy preserve_target > "$WORKSPACE/cli-patch.json"
python -m framegraft.cli validate-patch "$REPO" repair "$WORKSPACE/patch.json"
```

The CLI-prepared manifest must have the exact same patch_id and canonical fields as the MCP manifest. The integration test does this without mutating the target. Review separately and apply via **either** the MCP example or the CLI:

```sh
# Only if you have reviewed and not yet applied the patch:
python -m framegraft.cli apply-patch "$REPO" repair "$WORKSPACE/patch.json" "Apply reviewed shot" \
  --reviewed-patch-id REVIEWED_PATCH_ID
# Set RESULT to the immutable commit_id returned by the apply operation.
RESULT=RESULT_COMMIT_ID
python -m framegraft.cli diff "$REPO" "$BASE" "$RESULT"
python -m framegraft.cli log "$REPO" --ref "$RESULT"
python -m framegraft.cli export "$REPO" "$RESULT" "$WORKSPACE/cli-repaired.mp4"
```

CLI alternative uses the same guarded core; the MCP example's automatic packet/audio diagnostic report is produced only by its apply stage. The original and alternate branch remain untouched. See [patch contract](patches.md) for exact manifest and reviewed-ID rules.

## Client compatibility contract

A generic client should:

1. Launch the process using the correct installed environment and absolute store path; set FRAMEGRAFT_FFMPEG/FRAMEGRAFT_FFPROBE if the executables are not on PATH. Do not launch from an untrusted executable or expose stdio to an unauthenticated remote client.
2. Negotiate protocol/version with initialize and send initialized (the SDK session handles the latter). Discover tools with tools/list and follow pagination; use each tool's inputSchema and outputSchema when present. Treat additions as additive; fail clearly if a required capability/schema is unavailable. The generated mcp-contract.json is a machine-readable example captured from the actual server; do not hard-code an entire tool schema in client code or hand-maintain a duplicate schema registry.
3. Before editing, discover and call [doctor](doctor.md) with an optional caller-selected disk budget. Report-level warning/error is a diagnostic outcome; an uninitialized store requires explicit initialization. Invoke tools/call with JSON arguments. Always check transport/protocol errors and `isError` **before** interpreting success. Typed object results are in structuredContent; FastMCP list/scalar results are in structuredContent.result. Examples: list_repositories returns a wrapped array, commit_range_edit returns a wrapped commit ID, describe_ref returns a structured CommitInfo object, and prepare_patch/validate_patch/apply_patch return versioned structured objects. The CLI prints equivalent values as JSON without MCP's outer result wrapper. Do not parse diagnostic text as a successful result.
4. Handle image-bearing tools separately: inspect_frames and get_anchor_frames return mixed native TextContent (JSON frame metadata) plus ImageContent (base64 JPEG/PNG, declared MIME type). For inspect_frames with include_images=false only metadata is returned. Associate images with their adjacent metadata and requested order, not a model's guessed visual label. If a host cannot consume native images it can instead use metadata and an authorized local preview export; no fallback visual analysis is automatic.
5. Resolve branches once and pin immutable commit IDs for all related reads (preview, diff, manifest, history). Frame ranges are zero-based half-open. get_manifest_range is capped at 1,000 selections; inspect_frames at 100 details/40 images; get_anchor_frames at 8; history pages at 100 summaries. Read bounded pages using the returned history cursor, not a moving ref.
6. Review edits externally. Always include expected_head for regular edits and both expected source/target heads for merges even though legacy tools accept omission. Restore/revert require the target's reviewed ID; portable patches additionally require the distinct reviewed patch ID and original target scope. On stale error, stop and re-review explicitly. An ingest stores objects and returns refs; it does not publish a timeline. Validation is not approval, and a committed result is not a lock against future changes.
7. Media paths are absolute/OS-local to the server process. JSON patches are references only; the same repo ID, profile, source/target commits, registration and stored media must already exist. Ingest normalizes footage to immutable supported integer-FPS frame dimensions/profile; export copies canonical H.264 packets with AAC audio assembled from exact frame-aligned PCM, not original pre-ingest raw/encoded bytes. No cross-store fetch/upload, remote auth, shared-user isolation or arbitrary host interoperability guarantee.
8. Decode domain errors with documented code prefixes where available (history, restore, patch), otherwise treat tool errors as failure (do not assume all legacy error messages are versioned). See [history](history.md), [restore](restore.md), [patches](patches.md), [diff/merge](diff-merge.md) and [integrity](integrity.md). For integrity a successful report can still have status incomplete/corrupt; inspect status, not only isError.

Current engine and MCP contracts are early v0.1.x; version-1 payloads explicitly include schema_version where documented. The local reference example and tests target the installed Python MCP SDK (tested with 1.29.0 locally, subject to the package's dependency range). It proves interoperability with a separate generic stdio client and CLI, not certification of every SDK version, vendor host, OS or remote deployment. Existing media performance benchmarks remain separate.
