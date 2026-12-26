# Verified local whole-store backup and recovery v1

No cloud account, remote service, server subscription or AI provider is required. A backup is a local directory holding a self-contained SQLite snapshot, the complete canonical CAS media inventory and a versioned checksummed manifest. The user chooses storage (for example a separate disk). A backup on the same physical drive does not protect against drive failure.

## Operating procedure

1. **Stop all writers** to the selected store (other MCP clients, CLI edits/ingests, Python jobs, manual filesystem modifications). A backup is not a live continuous synchronization service. Read-only consumers may remain, but close them if they interfere with the filesystem or database.
2. Choose a new nonexistent destination directory outside the source store with an existing parent. Enough free space for one complete uncompressed copy plus the database is required. Paths must not traverse symlinks or Windows reparse points. Do not backup into the source tree or recover into an existing store.
3. Explicitly confirm quiescence and create the backup. Inspect the report; separately verify it when required. Keep the backup immutable while verifying or recovering.
4. Recover into a **new** store directory. Recovery verifies every payload file, database, graph and stored media before publication. The source store and backup are never deleted or overwritten. Check the reported status; point the CLI/MCP/Python client explicitly at the recovered location when ready.

```sh
# FRAMEGRAFT_HOME points to the local production store. Stop all writers first.
framegraft backup /approved/path/new-backup --quiescent
framegraft verify-backup /approved/path/new-backup
framegraft recover-backup /approved/path/new-backup /approved/path/new-recovered-store
# Set FRAMEGRAFT_HOME to the recovered location before subsequently using it.
```

The Python async methods and local MCP tools are:
- `create_backup(destination, quiescent)`: quiescent must be true; caller confirms all writers are stopped.
- `verify_backup(backup_path)`: read-only verification; does not need the original source store.
- `recover_backup(backup_path, destination)`: fresh verified recovery; does not automatically switch the current client to the recovered store.

MCP paths refer to user-approved local paths visible to the server process. This covers the **whole store**, including all projects; not selective project sharing. Only initiate large copies when the user has approved the source and destination and confirmed quiescence/space. No network upload or remote storage API is involved.

## What is preserved and verified

- Consistent SQLite online backup API snapshot (including committed WAL pages), converted to a standalone rollback-journal database file. Never copy only the live main DB. All repository IDs/profiles, branch heads, immutable commits/manifests, registered frame metadata, QA annotations and stored-byte fingerprints are preserved. Stored path strings remain intact; canonical runtime access derives paths from the new root/profile and object hash. Original SQLite physical layout/journal mode is not a byte-identical copy of the live source.
- All canonical files under objects/, including historical, shared, registered-but-uncommitted and unreferenced canonical objects (no garbage collection). Shared objects within a profile are stored once. Files copied with streaming 1 MiB reads, exact SHA-256 and byte size, and destination read-back comparison. No re-encoding/compression. Input clips, exports, arbitrary files elsewhere in the source directory, temporary files and credentials are not backed up; only database and canonical CAS. Noncanonical object paths/files (including abandoned temporary object files), symlinks and unsupported profile encodings fail closed. A registered but never committed ingest retains objects/metadata, not any external caller's unsaved ordered timeline.
- Whole SQLite integrity/foreign-key checks and known table set, no unexpected views/triggers; existing integrity graph checks for every repo (including nonreachable commits). All registrations, all historical video/audio refs, and recorded fingerprint entries must identify existing canonical files in the correct profile. Metadata validation includes ingested-but-uncommitted registrations. Distinct object checks cover all included media, including fingerprint checks for original TS/JPEG, TS framing, JPEG format/decode/dimensions, WAV profile/PCM hash.
- Legacy TS/JPEG with no original publication fingerprint may be archived if structurally valid. They count as `legacy_objects`, with status `incomplete`; archive checksum proves later byte preservation of those files, **not** prior correctness. Missing/corrupt media or graph rejects creation, verification or recovery. No fingerprint backfill, repair, or guarantee of full H.264 decode in this default audit. Use repository `fsck --deep` for optional strict decode checks.

SQLite data_version and a second canonical object inventory check reject observed source commits/object-set changes during creation; individual file reads check stable size/mtime/inode. These are best-effort detection, **not a write lock** or a defense against arbitrary concurrent filesystem changes. Quiescence is mandatory, including against GC / direct edits. No GC is currently implemented. Verification/recovery require the package to remain unchanged during use.

Copies go into a private sibling staging directory. Only after all checks pass is the completed directory published with an atomic **no-replace** rename. A destination that appears concurrently is never clobbered; ordinary failures clean the application's own staging tree only. Linux renameat2(RENAME_NOREPLACE), Windows no-overwrite os.rename and macOS renamex_np(RENAME_EXCL) are used, failing closed where unavailable/unsupported. Tested on Linux; Windows/macOS and network filesystem behavior not yet certified. Use a filesystem supporting the required atomic rename; no portable unsafe fallback. Process crash/force-stop/power loss may leave a private staging directory and full crash-durable fsync semantics are not guaranteed. No automatic staging cleanup beyond the current operation; inspect/clean abandoned staging directories manually. No async job/progress/cancellation guarantee; operations run in a local worker thread, may take substantial time, and metadata memory grows with file count and manifests. Initial recovery compatibility is same supported schema/encoding and platform path conventions, not a universal migration or old/new version negotiation system.

## Directory and manifest contract

A v1 package contains:
```text
backup-manifest.json
framegraft.sqlite3
objects/<profile-key>/<kind>/<2hex>/<2hex>/<digest>.<ts|jpg|wav>
```

objects/ may be absent for a store without media. No WAL/SHM files or unrelated root files are allowed in the package. The manifest is strict JSON with schema_version integer 1, backup_id (lowercase SHA-256), sorted files array (each relative POSIX path, positive size in bytes, sha256 of stored bytes), and summary (repositories, commits, branches, media_objects, legacy_objects, payload_bytes). payload_bytes includes the standalone database and object files, not manifest overhead. backup_id is SHA-256 of UTF-8 canonical JSON of the validated payload excluding backup_id (recursively sorted keys, compact comma/colon separators, no ASCII escape or NaN/Infinity). Duplicate keys are rejected. A manifest's file paths are **never used to locate/extract files**; enumerate the actual regular canonical paths independently and require exact equality with the manifest. Recomputed checksums cannot bypass the graph/original stored fingerprint/media audit. The ID is not a signature or authentication; do not accept backup directories from untrusted parties. This is not an encrypted or compressed archive, so protect access to the directory like the production store.

BackupReport v1 is the same across interfaces: schema_version, operation (create/verify/recover), backup_id, path (published/verified directory), status (ok/incomplete), and summary fields as above. CLI emits JSON, MCP returns structuredContent. Incomplete is successful preservation with limited legacy provenance, not a clean bill of health. A domain failure returns no success report, CLI exit 1/stderr, MCP isError with code, Python BackupError.code.

| Code | Meaning |
| --- | --- |
| backup_requires_quiescence | Caller did not confirm stopped writers |
| backup_unsafe_path | Unsafe path type, symlink/reparse point, or destination inside source/current store |
| backup_destination_exists | Destination exists or appeared during publication |
| backup_unsupported_filesystem | Required atomic no-replace rename unavailable |
| backup_source_changed | Observed source write/inventory change, empty or changing payload during copy |
| backup_invalid_package | Invalid manifest/checksum/schema/summary or unexpected root files |
| backup_checksum_mismatch | Actual payload inventory differs from manifest or copy differs from original |
| backup_missing_object | Database references unavailable media |
| backup_invalid_store | Unsupported schema/profile, SQLite, media or graph/metadata integrity failure |
| backup_io_or_invalid_store | Other local I/O or corrupt database/model failure |

No destructive recovery-in-place, incremental/compression, cloud transfer, independent project import, remote synchronization, signing, encryption or automatic retention policy is implemented. This is a local-first production-reliability milestone, not an infrastructure service.
