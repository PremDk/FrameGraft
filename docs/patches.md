# Portable reference-only patches v1

A patch is a provider-neutral JSON document representing **one explicitly reviewed timeline splice**. It can be exchanged between external AI tools, CLI scripts and Python clients. It does not embed or transfer media, create repositories, or change branch history when prepared or validated.

The local store must already contain the source and target commits in the **same repository**, their media profile, referenced frame registrations and required media objects. It is not a patch that can be applied to an unrelated repository, even if the normalized footage is identical. For v1 the target branch is also bound into the manifest; prepare a new patch if the intended branch changes. A cloned/restored store would need the same repository identity, commit history, registrations and objects. Store transfer/import is not implemented by this feature.

## Review workflow

1. Resolve the source snapshot and target branch with `describe_ref`; inspect or export the relevant ranges and retain the full commit IDs.
2. **Prepare** using those IDs, source and target ranges, and an explicit audio policy. `prepare_patch` returns a self-contained reference manifest without changing the logical repository or CAS. It checks the target head, ranges, selected objects and computes the exact expected result.
3. **Review** the JSON and its `patch_id` independently. `validate_patch` reconstructs it from the immutable snapshots, checks checksum, profile/scope, selected media and target head, and reports the result frame count, fps and whether it would change the timeline. It does not constitute visual approval.
4. **Apply** only the reviewed manifest and independently retained `reviewed_patch_id`. `apply_patch` repeats all checks; it never trusts caller-supplied replacement hashes, duration or a prior validation response. The target pointer is compared in the write transaction, so validation cannot authorize a stale overwrite. If the target moved, inspect the new snapshot and prepare/review a new patch rather than retrying with a fabricated head.
5. Inspect the new commit, diff or export it; all previous commits and the source branch remain available.

The source and reviewed target are immutable full lowercase SHA-256 commit IDs. Ranges are zero-based half-open, each spanning at most 1,000 frames against its **original** snapshot. Unequal lengths shift subsequent target frames. An empty target inserts, an empty source deletes, and both empty is a no-op. Untouched target prefix/suffix refs are retained in order. Exact result duration is `result_frame_count / fps` seconds (rational, no rounded duration field).

Explicit audio policies:

- `source`: copy the exact ordered source FrameRefs, including null audio. Allows length changes.
- `preserve_target`: require equal source and target range lengths. Copy source video identities but use the corresponding target audio hashes exactly, including null, regardless of whether source has audio. Does **not** implicitly fill only silent frames. Audio policy must be supplied; there is no default.

Both policies require every distinct **effective replacement** video frame to be registered in the target repository and every selected TS/JPEG and effective non-null audio WAV to exist under the repository's fixed profile. Unused source audio under preserve_target and untouched target refs are not audited. No byte hashing/decoding/re-encoding or media writes occur; [fsck](integrity.md) is the separate integrity audit. Assume a trusted immutable store, not an adversary altering underlying database or CAS files concurrently.

## Manifest contract

`PatchManifest` is a strict versioned object (Python typed model, CLI JSON, MCP structuredContent). All top-level fields are required; unknown fields, unsupported versions, invalid hash syntax and non-integer indices/counts are rejected. `frames` has at most 1,000 entries and uses existing FrameRef JSON (`frame_hash`, `audio_hash` or null). Effective replacement refs and order must match reconstruction from the reviewed source, target and audio policy.

| Field | Meaning |
| --- | --- |
| schema_version | Integer 1 |
| patch_id | SHA-256 checksum of canonical manifest payload (below) |
| repo_id, branch | Bound target repository and branch |
| profile_key | Exact CAS namespace, including encoding version, dimensions, fps |
| fps | Integer canonical frame rate |
| source_commit_id | Immutable same-repo source commit |
| expected_head | Reviewed immutable target head |
| source_start_idx, source_end_idx | Selected source half-open interval |
| target_start_idx, target_end_idx | Selected target half-open interval before applying |
| audio_policy | source or preserve_target |
| frames | Ordered **effective replacement** FrameRefs |
| result_frame_count | Expected complete resulting timeline length |

The `patch_id` is SHA-256 of UTF-8 canonical JSON of the entire validated object **excluding patch_id**: recursively sort object keys, retain array order, compact separators comma and colon, no ASCII escaping for Unicode, no NaN/Infinity. FrameRef absent audio normalizes to JSON null. The checksum is independent of file whitespace and object key order. It uses the same canonical JSON convention as commit IDs, but it is not a commit ID or an authentication signature. Recomputing the checksum on manipulated data does not bypass reconstruction; a different *valid* selection has a different patch ID and requires new explicit review. Clients must retain the reviewed ID, not blindly pass whatever ID a newly received file includes.

## Interfaces

CLI (redirect stdout to a caller-owned JSON file):

```sh
framegraft prepare-patch REPO_ID main SOURCE_COMMIT 4 8 12 16 \
  --expected-head REVIEWED_HEAD --audio-policy preserve_target > patch.json
framegraft validate-patch REPO_ID main patch.json
framegraft apply-patch REPO_ID main patch.json "Apply reviewed shot" --reviewed-patch-id REVIEWED_PATCH_ID
```

CLI file reads accept up to 512 KiB of UTF-8 JSON and reject duplicate keys. MCP/Python accept manifest objects rather than server-side file paths. The range/ref cap applies in all interfaces, not a global transport payload-size limit for MCP/Python.

The async Python service and MCP expose `prepare_patch(repo_id, branch, source_commit_id, source_start_idx, source_end_idx, target_start_idx, target_end_idx, expected_head, audio_policy)`, `validate_patch(repo_id, branch, patch)` and `apply_patch(repo_id, branch, patch, reviewed_patch_id, message, author=...)`. Optional author defaults to user for Python and external-tool for MCP. CLI and MCP expose the same operations; Python validate/apply also accept a plain manifest dictionary. Prepare returns PatchManifest. Validation returns PatchValidation; apply returns PatchApplyResult.

Both result models have `schema_version: 1`, `patch_id`, `repo_id`, `branch`, `expected_head`, `result_frame_count`, `fps`, and `changed`. Apply also returns `commit_id`: if the ordered replacement equals the selected target refs, return the same head with changed false, with no new commit (still validate and recheck head). Otherwise create a commit with reviewed target as its sole parent. The immutable commit message appends the patch ID, source ID, source/target ranges and audio policy; no new schema or identity format. Replaying a changed patch on its now-advanced target rejects it. A successful result does not lock the branch against subsequent edits.

## Errors

Python errors are PatchError (a FrameGraftError) or PatchConflictError (a ConflictError) with `.code`; CLI exits 1 on domain errors, stderr includes the code, MCP sets isError and includes the code. Schema/argument parsing may also be rejected by the CLI/MCP framework before the domain call. No partial commit or media writes on failure. Error ordering is not a security guarantee.

| Code | Meaning |
| --- | --- |
| patch_invalid_manifest | Invalid schema/version, unreadable/oversized/duplicate-key file JSON |
| patch_invalid_id | Invalid full source, expected head or review ID |
| patch_invalid_target | Missing local database or unknown branch/repository |
| patch_invalid_commit | Missing, foreign or invalid exact commit |
| patch_invalid_range | Bounds invalid for the reviewed snapshots |
| patch_range_limit | Either range spans more than 1,000 frames |
| patch_invalid_audio_policy | Unknown policy or unequal ranges with preserve_target |
| patch_scope_mismatch | Manifest bound to another repo or branch |
| patch_checksum_mismatch | ID does not match canonical manifest content |
| patch_profile_mismatch | Profile key or fps differs from the repository |
| patch_manifest_mismatch | Reconstructed effective refs or expected duration differs from manifest |
| patch_missing_object | Missing selected frame registration or required profile-scoped object |
| patch_review_mismatch | Explicit reviewed_patch_id differs from manifest patch_id |
| patch_invalid_metadata | Blank commit message or author |
| patch_stale_head | Target changed before or during application/validation |

This is a deliberately bounded, single-splice, local reference contract. No multi-hunk patch, patch rebasing/automatic conflict application, independent cross-store media import, cryptographic authorization or general Git cherry-pick is implied. Preparing and validating currently load the two full manifests; selected-range bounds do not guarantee constant memory or large-project latency.
