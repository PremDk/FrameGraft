# FrameGraft roadmap

FrameGraft is a provider-independent video editing and version-control engine. External AI tools are the only initial product clients, using MCP, CLI or Python for programmatic access. The product itself does not contain AI generation, vision scoring or orchestration. No human-facing UI is planned for now. See [product scope and scenarios](product-scope.md).

## M0 — local vertical slice (implemented)
- Canonical profile and async SQLite schema
- RGB hash/pHash, immutable CAS, FFmpeg ingest and stream-copy export
- Branch, range edit, diff, merge and conflict protection
- CLI, Python service and MCP tools; inspect thumbnails, get anchors, store optional caller-supplied metadata
- Discover projects, branches and immutable commit summaries; retrieve reusable frame ranges and export specific ranges
- Reviewed commit-ID guards for edits and merges
- Synthetic fixture-based end-to-end and MCP-client tests

## M1 — media correctness and performance (in progress)
- M1.1: [synthetic HD/UHD harness and profile](media-benchmarks.md). Four short HD cases and one-minute 720p24 (tmpfs) and 1080p30 (ext4) passed locally. Removed duplicate RGB hash and full-read copies with identical stored object/manifest fingerprints; no overall speedup established. Stream bounded RGB encoder batches without intermediate raw spool (byte-identical TS/JPEG in targeted HD and 8K comparisons; mixed elapsed times); scoped batched frame validation improved metadata-only 1,800-frame commits from 5.257 s to 0.08459 s. Profile remaining bottlenecks; repeat disk-backed HD when needed for a concrete performance decision, not repetitive PR verification.
- Establish disk use, ingest throughput, export throughput and dedup ratios.
- M1.2: **4K UHD (3840×2160) and 8K UHD (7680×4320)** six-frame native 24 fps ingest/repair/export smoke fixtures passed locally, including exact timing, decoded audio/packet identity, decode and separate parent/waited-child RSS plus allocated bytes. This is not sustained throughput or cross-platform decoder coverage. Run opt-in longer UHD/30 fps workloads on suitable hardware, measure process-tree peak RAM, scratch/disk I/O, timestamp/audio accuracy, encoded payload identity and decoder compatibility; report failures and limits. Avoid processing/downscaling the stored full-resolution media to create inspection previews. Evaluate supported high-resolution codec profiles and optional hardware acceleration only after measurement. HDR, 10-bit and 8K cinema-width formats are separate extensions, not promised by the current 8-bit H.264 pipeline.
- M1.3: video-origin A/V alignment, simple VFR-to-CFR selection, portrait padding and audio length fixtures; exact PCM and output timeline checks. Explicitly reject missing video start PTS / non-square input pixels. Further fixture coverage for discontinuities, unusual edit lists, rotation, multi-stream and color spaces is still needed.
- M1.4 [read-only integrity audit v1](integrity.md); commit DAG and scoped media validation, stored-byte checksum registration for new objects, legacy incomplete status, CLI/Python/MCP. Later: history traversal, safe reference-aware garbage collection, backup/restore.
- M1.5 [bounded sequence diff and merge](diff-merge.md); exact Myers search within budget, explicit coarse fallback, full-sequence alignment uniqueness proof, conservative ambiguity rejection and transactional source/target head guards.
- M1.6: [occurrence provenance v1 design and executable foundation](occurrence-provenance.md) implemented. Independent receipt identity, strict exact splice validation, bounded immediate video-source ranges and ambiguous repeated-frame evidence. No on-disk migration or runtime recording in this phase.

## M2 — Git-inspired editing and AI-tool interoperability
- M2.1: [history/log v1](history.md), with pinned continuation, bounded metadata pages and explicit cursor errors across CLI/Python/MCP. 
- M2.2: [guarded restore and revert v1](restore.md); immutable source and mandatory reviewed target, exact frame/audio splice, single-parent append-only history, explicit merge-parent selection, typed results/errors. 
- Define stable, versioned CLI JSON, Python SDK and MCP contracts with clear error semantics and discoverability.
- M2.3: [reviewed portable patches v1](patches.md): bounded single-splice JSON in the same local repository; explicit source/target IDs, audio policy, profile, effective refs, exact duration in frames/fps, content ID and separate reviewed ID. Read-only preparation/validation and transactional apply. Independent store/media transfer and multi-hunk patches remain future work.
- Support reusable range/shot assembly, non-destructive trimming, exact-timeline review exports and Git-inspired history traversal, restore/revert and portable selective patch application (cherry-pick analogue). Prioritize useful video semantics, not a complete Git clone.
- Improve bounded pagination, batch operations, cancellation, progress and large-project handling.
- M2.4: [provider-neutral MCP/CLI workflow and compatibility contract](mcp-compatibility.md); fresh synthetic workspace, negotiated live tool schemas, separate prepare/review/apply processes, exact cross-interface patch identity, native previews and packet/audio/branch evidence. No AI providers, inference or credentials.
- M3.1: [local verified backup/recovery v1](backup.md). Explicit quiescence, SQLite backup API, all canonical CAS, versioned checksums/whole-store graph/media checks, atomic no-replace staged publication, fresh recovery, CLI/Python/MCP. No cloud infrastructure or destructive overwrite; legacy provenance incomplete.
- Evaluate a documented local/remote API when there is a concrete client need; remote access must be authorized.

## M3 — headless delivery and deployment
- M3.2: [local deployment preflight v1 and clean wheel smoke](doctor.md). Machine-readable Python/CLI/MCP versions, FFmpeg capability checks with bounded capture/timeouts, SQLite schema/access and nearest-volume capacity without writes; explicit fresh-store and live-journal warnings. Clean install SDK/CLI smoke with tiny synthetic media.
- Next: transactional optional receipt persistence and bounded Python/CLI/MCP read, with backward compatibility/legacy ambiguity and audit/backup coverage. Then measured large-project handling, independent project transfer and resumable jobs based on actual pilot needs.
- Evaluate authenticated service/remote sync, storage abstraction, S3-compatible CAS and optional Postgres only after local correctness and a concrete AI-client need are established.
- No desktop/web editor unless explicitly requested later. No AI providers or embedded AI features.

No timeline or performance promise until representative benchmarks are collected.
