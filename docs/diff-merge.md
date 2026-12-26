# Sequence diff and conservative merge contract

## Exact references and two comparison modes

A timeline consists of ordered full frame references (normalized RGB SHA-256 plus optional aligned PCM SHA-256). Matching on video identity alone would incorrectly treat distinct audio as equal. All hunk indices are zero-based, half-open, in their respective immutable snapshot timelines.

- Equal-length snapshots use a **positional** comparison, regardless of repeated values: consecutive equal positions are grouped, and consecutive changed positions are replacements. A same-duration surgical repair is not inferred to be a move, even if the same sequences could be explained by insertion/deletion or reordering. This remains the existing contract, not a minimum-edit claim.
- Different-length snapshots trim equal prefix/suffix and run a deterministic Myers shortest insert/delete search over the remaining full references. Backtrack the matched runs, group adjacent unmatched regions into insert/delete/replace hunks. Ties prefer the deletion frontier; a chosen optimal alignment is a reproducible display, **not necessarily inferred edit intent**.
- Bound Myers to 512 edit-distance layers and 2,000,000 frontier steps/comparisons on the divergent middle. Trivial empty-side insertion/deletion needs no search. If exhausted, preserve the exact common boundaries and report the whole middle as a conservative change. The additive hunk field `coarse: true` explicitly identifies this fallback (false otherwise). The five existing op/index fields are unchanged; CLI, Python and MCP all return the field.

All returned hunks reconstruct the destination exactly when equal runs are copied from the source and non-equal runs use the destination references; a coarse hunk may cover unchanged identities inside its middle. No similarity score or visual analysis.

## Three-way merge

Use a unique common ancestor and immutable heads; fast-forward/no-op when ancestry permits. If one manifest is unchanged or the two edited manifests are identical, use the resulting snapshot directly. Otherwise infer edits against the same base. Same-length sides are interpreted positionally, not as hidden structural moves.

Reject overlaps between nonempty base ranges. Also reject any insertion at or inside a changed range's boundary, or different inserts at the same gap. Identical edits are deduplicated. For compatible ordered hunks, combine in base order with a two-pointer scan and rebuild the result in one pass (no repeated shifting slice assignment).

A chosen diff alone does not safely establish edit location when length changed. For example, the base `[A,A,B,C]` and a branch `[A,B,C]` could represent deletion of either occurrence of A. If the other branch replaces the first A, the deterministic displayed deletion might look disjoint, but merging could silently lose the other intended edit.

For each length-changing side of a genuinely two-sided divergent merge, require a **unique shortest-path matching**:

1. Reject coarse Myers results.
2. Calculate the shortest insert/delete distance D from the exact hunks. Over the **full** sequences (including the trimmed prefix/suffix), examine the band of diagonals k satisfying `|k| + |k-(n-m)| <= D`. Every shortest path lies inside it.
3. Compute minimum edit distances from the start and to the end of each lattice cell in the band. An equal-reference match edge is possible in an optimal path exactly when its prefix and suffix distance sum is D.
4. Every optimal matching has L=(n+m-D)/2 matched index pairs. If more than L distinct match edges are possible, multiple optimal alignments exist. Different orderings of unmatched insert/delete steps inside a replacement are not considered distinct matchings.

The proof's allocated band is capped at 1,000,000 cells (forward packed integer array, backward row buffers). If the proof is too large or inconsistent, reject instead of guessing. Ambiguous length-changing alignment is rejected even if one particular alignment appears non-overlapping or the uncertainty is distant from the other edit. This is deliberately conservative and does **not** prove the unique shortest alignment matches human intent; occurrence-level operation provenance is not yet stored. The caller can assemble an explicitly reviewed timeline with range edits instead. Equal-length sides have the positional semantics above, not an alignment certificate.

Both captured source and target heads are checked in the same SQLite write transaction before an advancing merge (including fast-forward); reviewed head arguments also reject stale snapshots before work starts. A source change during computation or a target change before publication rejects without advancing the target or leaving an inserted merge commit. Source history and media are immutable; only the target pointer advances when successful. A no-op merge returns the captured target commit ID and makes no writes. No conflict files, staging state, or automatic choice of visual winner.

## Validation and limits

Metadata-only tests compare reconstruction and optimal matching ambiguity to an independent tiny LCS enumerator over 961 binary sequence pairs (length 0–4), compare shortest edit distance for unequal lengths, test a 4,000-frame sparse shifted timeline, repeated IDs (including across trimmed boundaries), distinct-ID reordering, audio-only changes, insert boundaries, unequal replacements, fallback/proof budgets, two changed branch histories and deterministic simulated source-head races. Tests do not imply a production-scale runtime guarantee or that all possible edit intent can be recovered from snapshots. Large proof/sequence searches may decline safe merges; full manifest reads and result size remain proportional to the timelines.
