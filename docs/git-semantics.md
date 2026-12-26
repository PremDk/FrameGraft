# Git semantics in FrameGraft

FrameGraft is Git-inspired, not Git-compatible. Git stores objects and trees of file paths; FrameGraft stores canonical frame/audio objects and ordered timeline manifests, using SQLite for commit DAG and branch references. Git itself is used for the FrameGraft source; a *FrameGraft media repository* is separate and is not stored in that Git source repository.

| Git concept | FrameGraft analogue | Current status / difference |
| --- | --- | --- |
| init | init_repo | Implemented; immutable media profile and initial empty main commit |
| blob | profile-scoped CAS frame/audio object | Implemented; frame identity SHA-256 of normalized RGB, audio sample hash; pHash for similarity only |
| tree | ordered manifest of frame/audio references | Implemented; positional timeline instead of hierarchical file paths |
| add | ingest_clip | Similar; stores objects and returns refs, does not create a Git staging area |
| commit | commit_range_edit | Implemented; immutable snapshot with parent IDs, author/message; insert/replace/delete |
| branch | create_branch, list_branches | Implemented; no media duplication |
| status / show | describe_ref, get_manifest_range | Snapshot metadata and bounded refs implemented; no working-tree or index status |
| diff | diff_commits | Exact frame/audio-reference comparisons; positional for equal length; bounded Myers for different lengths, explicit coarse fallback |
| merge | merge_branch | Fast-forward or conservative three-way with unique common ancestor; unique-alignment proof for length changes, ambiguous/coarse alignments and overlaps reject; transactional source/target guards |
| log | log_commits / CLI log | [History v1](history.md); anchored metadata-only reachable DAG pages, both merge parents |
| checkout | select ref for inspect/export or branch | Similar; no mutable working tree |
| restore / revert | restore_snapshot, restore_range, revert_head | [Restore v1](restore.md); exact immutable source refs and reviewed target, append new commit; revert current head to chosen parent snapshot, not inverse-applying older edits |
| cherry-pick / format-patch / apply | prepare_patch, validate_patch, apply_patch | [Portable patch v1](patches.md); explicitly selected splice of pinned snapshots, same-repo reference-only JSON, reviewed checksum and target guard; not historical commit inverse/rebase or cross-store transfer |
| tags | named version labels | Not implemented; consider stable approved-version names if needed |
| clone / push / pull | whole-store local backup / recovery, remote transfer/sync | [Local backup v1](backup.md); verified fresh-copy recovery, not independent project imports or remote sync; source Git remote unrelated |
| fsck / gc | integrity check / reference-aware object reclamation | Read-only [fsck v1](integrity.md); GC still planned, unreferenced objects retained |
| rebase / stash / index | no direct need in current headless editing flow | Not planned unless justified by a concrete video workflow |

## Video-specific invariants
- A repo fixes its normalization profile; preserve exact stored compressed video packet payloads outside the edited range where export supports stream copy. Initial normalization is lossy and audio is encoded as AAC on export.
- Zero-based half-open ranges; same-length repair preserves timeline positions. Insert/delete can shift timing and require conflict-aware reconciliation.
- Audio is tracked per frame; caller chooses the intended policy and a silent equal-length patch preserves original audio by default.
- Use immutable commit IDs for reproducible reads/previews; pass reviewed expected-head IDs to edits and merges. External AI tools decide what to change and inspect/approve the result. FrameGraft neither generates nor judges footage.
- Per-occurrence provenance is a [staged design and pure receipt prototype](occurrence-provenance.md), not persistent lineage yet. Identical-content edits can share a v1 commit ID; no arbitrary selection or structural merge guess.
- Do not invent "visual merges": overlapping repairs or ambiguous structural alignments require an explicit caller decision. See [diff/merge contract](diff-merge.md). Exact frame identity is not the same as visual quality or semantic similarity.

## Priority
First establish correctness and throughput on realistic media (M1). Then improve history, restore and portable/selective patches (M2) with a stable machine-readable interface. A complete implementation of every Git command is not a product goal.
