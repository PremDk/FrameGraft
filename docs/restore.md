# Guarded restoration v1

Use a known-good immutable commit to recover footage without regenerating media or rewriting history. Python `FrameGraft`, the CLI and local MCP expose the same operations. The client reviews the source and target snapshots first with `describe_ref`, `log_commits`, `get_manifest_range` and/or previews, then explicitly requests a mutation.

## Operations

| Python / MCP | CLI | Semantics |
| --- | --- | --- |
| `restore_snapshot` | `restore-snapshot` | Replace the full reviewed target timeline with the exact source snapshot, including an empty snapshot. |
| `restore_range` | `restore-range` | Splice source [source_start_idx, source_end_idx) into target [target_start_idx, target_end_idx); retain all target prefix/suffix references in order. |
| `revert_head` | `revert-head` | Restore the full snapshot of a direct parent of the currently reviewed target head. A merge commit requires the explicit `parent_commit_id` of either parent. The initial commit has no parent and cannot be reverted this way. |

All operations require the repository ID, target branch, full lowercase 64-character `expected_head`, and nonblank message. Restore requests require a full `source_commit_id`, not a moving branch or abbreviated hash. The source must exist in the same repository; it need not be an ancestor of the target. The repository fixes the media profile. Revert selects its source from the actual reviewed head's parents. Optional Python/MCP author defaults to user/external-tool.

Ranges are zero-based and half-open against the two **original reviewed snapshots**, not an intermediate edited timeline. Each range spans at most 1,000 frames. Bounds are independent; different lengths shift the suffix, an empty target inserts, an empty source deletes, and both empty is a no-op. Full-snapshot restore and head revert are not subject to this range limit. All selected source references are copied exactly, including null audio (no original-audio preservation policy or crossfade). No source media is encoded or copied.

Before applying, verify repository-scoped frame registration and the presence of each distinct selected video TS, preview JPEG and referenced WAV in the correct profile's CAS. This is an existence/registration check, not a full hash/decode audit of the source or inherited target prefix/suffix. Use [fsck](integrity.md) for integrity diagnostics; assume a trusted store with immutable objects, not external concurrent deletion or tampering.

If the resulting ordered frame/audio references equal the reviewed target, return that head with `changed: false` and make no commit. Otherwise create a new commit with the reviewed target as its **sole** parent (even when restoring an unrelated branch or reverting a merge). The target update compares the captured head inside the write transaction; a conflicting update rolls back the proposed commit. On no-op the target head is checked again before returning. Like other head reads, a successful result is not a lock against subsequent edits. The immutable source is never a moving branch guard. Neither previous commits, other branches nor stored media are changed. New commits append a provenance line after the caller's message, e.g. `FrameGraft restore_range: source ID [4,8) -> target [12,16)`, replacing ID with the actual immutable source ID. This uses the existing version-1 commit identity and message; source provenance is not an additional DAG parent.

Head revert is deliberately **not** the Git operation of inverse-applying an arbitrary historical change onto a later tree. It restores a parent snapshot of the reviewed current head only. Reverting a revert can restore the preceding snapshot again. No hard reset, history deletion, automatic cherry-pick or inverse merge is provided.

## CLI

```sh
framegraft restore-snapshot REPO_ID main SOURCE_COMMIT "Restore approved cut" --expected-head REVIEWED_HEAD
framegraft restore-range REPO_ID main SOURCE_COMMIT 4 8 12 16 "Restore shot" --expected-head REVIEWED_HEAD
framegraft revert-head REPO_ID main "Undo latest edit" --expected-head REVIEWED_HEAD
framegraft revert-head REPO_ID main "Undo merge to chosen parent" --expected-head MERGE_HEAD --parent-commit-id PARENT_ID
```

The names in capitals are placeholders; supply full IDs. Python's async methods and MCP's tool names use underscores; pass the argument names shown in the table and above as keyword arguments, plus `repo_id`, `branch`, `expected_head`, `message`. All three require explicit reviewed IDs.

## Result and errors

The successful `RestoreResult` is a version-1 JSON object (Python typed model, CLI stdout, MCP structuredContent):

| Field | Meaning |
| --- | --- |
| schema_version | 1 |
| operation | restore_snapshot, restore_range or revert_head |
| repo_id, branch | Target repository and branch |
| source_commit_id | Full ID of the actual immutable source (selected parent for revert) |
| previous_head, commit_id | Reviewed old target and the resulting commit ID (equal on no-op) |
| changed | True only when a new commit is created |
| source_start_idx, source_end_idx | Copied source half-open range |
| target_start_idx, target_end_idx | Replaced target half-open range (before restoration) |
| frame_count | Resulting timeline length |

Errors use a stable code prefix in the message; Python exposes `.code` on `RestoreError` (a `FrameGraftError`) and `RestoreConflictError` (a `ConflictError`). Invalid domain requests return CLI exit 1 with stderr and MCP isError, without a success JSON body or a partial restoration. CLI argument parsing and MCP schema errors (such as a missing required argument) are handled by their respective frameworks.

| Code | Reason |
| --- | --- |
| restore_invalid_id | Source, reviewed head or selected parent is not a full lowercase commit ID |
| restore_invalid_target | Repository/branch target could not be resolved |
| restore_invalid_commit | Exact source/target/parent commit is unavailable in this repository or cannot be decoded |
| restore_invalid_metadata | Blank message or author |
| restore_invalid_range | Invalid or out-of-bounds source/target interval |
| restore_range_limit | Either interval spans more than 1,000 frames |
| restore_missing_object | Selected frame is not registered for this repository, or required profile/media object is missing |
| restore_invalid_parent | Root, missing merge-parent selection, or selected ID is not a direct parent |
| restore_stale_head | Current target differs from the reviewed head, including a concurrent write |

This contract operates on a local initialized store; transport failures, external filesystem/database damage and framework validation errors are not domain result objects. Full-snapshot operations load the manifests and perform distinct selected-object existence checks; no constant-memory or large-project latency guarantee. The range cap limits the selected splice, not the size of the stored manifest.
