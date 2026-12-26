# Commit history v1

The read-only history endpoint is available as `FrameGraft.log_commits(repo_id, ref=None, limit=50, cursor=None)`, CLI `framegraft log REPO_ID`, and MCP `log_commits`. It lists commit summaries without opening encoded media, reading manifest JSON, or changing repository data.

## First page and continuation

- With no cursor, resolve the repository-scoped branch or full commit ID exactly once (default branch `main`). The page returns its immutable `anchor_commit_id`. All listed commits are reachable through either of the anchor's parent links; shared ancestors appear once. Unrelated branches/commits are excluded.
- Order the anchor first, then by stored `created_at` descending and full commit ID descending to break ties. This is a deterministic date order, **not** a topological order or proof of real creation chronology. Use parent IDs to reconstruct ancestry. Timestamps are the existing SQLite commit metadata (normally UTC).
- `limit` is an integer from 1 to 100, default 50. The result's `commits` is bounded by this number; `next_cursor` is null at the end. You can change the page size on continuation.
- To continue, pass the returned opaque cursor with the same repo ID and **omit ref**. Do not resolve a branch again. Even if the branch advances or another branch appears, normal immutable commit history keeps the same anchor, reachability and ordering. The cursor contains the version, repo ID, anchor and last commit ID, not media or a visited-ID list. It is locally validated but not signed or an authorization credential.

```sh
framegraft log REPO_ID --ref main --limit 20
framegraft log REPO_ID --cursor NEXT_CURSOR --limit 20
```

MCP first: `{"repo_id":"REPO_ID","ref":"main","limit":20}`; continue: `{"repo_id":"REPO_ID","cursor":"NEXT_CURSOR","limit":20}`. Python uses the same named parameters.

## Response

Version 1 carries `schema_version`, `repo_id`, `anchor_commit_id`, `order: "anchor_then_created_at_desc_commit_id_desc"`, `commits` and `next_cursor`. Each entry has `commit_id`, ordered `parents` (zero, one or two), `author`, `message`, `frame_count` and `created_at`. Use `describe_ref`, `get_manifest_range` and `export_range` on a returned ID for details/footage; do not substitute the moving branch name on review.

## Error contract

Python raises `HistoryError` (a `FrameGraftError`) with the `code` attribute and descriptive text. CLI exits 1 with the code-prefixed message on stderr; MCP returns a tool error with that same code in its message. No partial page on a detected failure. Current codes:

| Code | Meaning |
| --- | --- |
| history_invalid_limit | Outside 1–100 or non-integer |
| history_ref_cursor_conflict | Ref and cursor supplied together |
| history_invalid_cursor | Malformed, oversized or unsupported cursor |
| history_cursor_scope | Cursor belongs to another repository |
| history_missing_database | Store database not present (not created) |
| history_unknown_ref | Unknown commit or branch in this repository |
| history_cursor_anchor | Cursor anchor missing or outside this repository |
| history_cursor_boundary | Boundary is not reachable from the anchor |
| history_invalid_graph | Missing/cross-repo parent, invalid anchor/parent order detected |
| history_read_error | SQLite or invalid summary data |

## Implementation and scale

One read-only SQLite transaction per request. A recursive CTE uses UNION on IDs to deduplicate the ancestor graph and enforce repository scope; a keyset comparison over the immutable ordering tuple selects the next page with one lookahead record. Only the returned page's metadata crosses the DB/Python boundary; no deserialization of large timeline manifests, no per-commit Python SQL round trips, no persisted cursor state. SQL re-evaluates reachable IDs and their ordering on each page (including beyond the current boundary); it is not an incremental traversal cache and full reachability/sort work scales with history size even when the page is small. Page size limits the number of summaries, not total metadata bytes.

This is not an integrity audit: duplicate ancestors and corrupt cycles terminate via deduplication, but cycles and damaged manifests are not diagnosed by log. Missing/cross-repo ancestor links are explicitly rejected; use `fsck` to verify the DAG and media. Manual modification or deletion of immutable data, restore to a different database, or future reachability GC can invalidate a cursor. No auth is implied. Tested on synthetic merged/branched histories, tied timestamps, branch movement, invalid/cross-repo cursors/parents, 1,000 linear commits and metadata-only reads. There is no large-production-history latency guarantee.
