# Repository integrity audit v1

## What is checked

`FrameGraft.fsck(repo_id, deep=False)`, CLI `framegraft fsck REPO_ID [--deep]`, and MCP `fsck` share the same read-only contract. The result has `schema_version: 1`, repository ID, deep mode, status, branch/commit/reachable/unique media counts, verified stored-byte fingerprint count, legacy count, counts by diagnostic code, and up to 100 detailed issues. Errors take priority over warnings in the bounded details; `omitted_issues` counts the remainder.

- A read-only SQLite transaction captures the selected repository's branches and all its stored commits (including unreachable but still addressable snapshots). Check canonical commit IDs, frame counts, manifest shape, initial root, parent ordering, duplicates, missing or cross-repository links, cycles and branch targets. Reachable count is from the captured branch heads. This is not a global SQLite PRAGMA integrity check.
- Collect unique frame and audio references across that history. Check scoped frame registration, pHash syntax, annotation and QA structure and canonical path suffixes; never open DB-provided absolute media paths. This does not judge provenance or visual quality. Uncommitted ingested frames and unrelated projects are not audited.
- Resolve media from the immutable repo profile and reference hash. Verify file existence, basic TS framing, JPEG decodability and preview size bounds. With `deep=true`, FFmpeg decodes every distinct video TS using strict error mode and checks exactly one native-size video frame. The default avoids one FFmpeg subprocess per unique frame; neither mode proves all codec/decoder invariants or image equivalence. Audio WAV parameters, sample count and lossless PCM hash are checked for every unique referenced audio hash, including legacy objects.

## Identity versus stored-byte integrity

A frame key is SHA-256 of normalized raw RGB24 **before** lossy H.264/JPEG encoding. Neither decoding the TS nor hashing the JPEG should be expected to reproduce the raw RGB key. A PCM key, however, hashes the lossless sample bytes.

New ingestion records separate SHA-256 and byte length for each TS or JPEG whose writer actually won atomic no-clobber publication. The additive `object_fingerprints` table is keyed by (profile_key, kind, digest), shared across repositories like the CAS. Records are inserted with frame registration, with no overwrite of an earlier record. No extra per-object sidecar files or per-object DB connections; there is still added hashing/metadata storage. No changes to existing CAS names, encoded media, PCM, manifests, commit IDs or profile key. Standalone lower-level CAS writes or an interrupted ingest may leave an untracked object. Never compute and insert a new "original" checksum for a file simply because it already exists: that could bless preexisting corruption.

For older databases the audit does not initialize or migrate the schema. A later ingestion of a new object creates the table if necessary. A missing checksum is a warning with `unverified_legacy_object`, not evidence of corruption and not a verified result. Structural checks/deep decode can detect some legacy damage but cannot prove encoded bytes match the original. An existing recorded fingerprint stays fixed even if a missing file is subsequently restored; different bytes will produce a mismatch. Fingerprint metadata is an accidental corruption check, not signed tamper evidence against coordinated modification of both SQL and media.

## Status and diagnostic semantics

| Status | CLI exit | Interpretation |
| --- | --- | --- |
| ok | 0 | No detected errors and every checked TS/JPEG has matching recorded bytes |
| incomplete | 2 | No detected errors, but at least one existing TS/JPEG lacks a recorded fingerprint |
| corrupt | 1 | One or more integrity errors, even if legacy warnings are also present |

Operational errors (missing database/repo, unreadable database/profile, missing FFmpeg for deep mode) raise a domain error and CLI exit 1. MCP returns structured status for a completed audit, including corrupt or incomplete; the caller decides what to do. Example codes: `invalid_branch_head`, `invalid_parent`, `commit_cycle`, `invalid_root`, `commit_hash_mismatch`, `frame_count_mismatch`, `invalid_manifest`, `unregistered_frame`, `invalid_frame_metadata`, `missing_object`, `invalid_media`, `invalid_fingerprint`, `stored_hash_mismatch`, `unverified_legacy_object`. Two checks may report separate findings on the same damaged object. `verified_fingerprints` counts matching byte checksums, not proof of media decodability.

Read-only means no changes to repository data, CAS, commits, refs or checksums, no automatic repair/backfill or GC. SQLite may manage ordinary read-lock/WAL shared-memory artifacts. The DB snapshot and filesystem reads cannot form a single atomic transaction; concurrent ingest, restoration or manual modifications can yield transitional findings. Prefer a quiescent store; backup database and objects together. Audit cost is proportional to all checked manifest references and unique object bytes, plus per-TS decoder startups in deep mode. The bounded detailed report does not bound total scan work or the number of distinct references retained in memory. Cancellation/progress, orphan enumeration, explicit trusted-backup checksum migration, signed integrity and safe GC are future work.
