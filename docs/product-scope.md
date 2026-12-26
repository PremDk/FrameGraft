# FrameGraft product direction

## Product statement

**FrameGraft is the provider-independent, frame-addressable editing and version-control engine for video.** Its primary use case is fixing discontinuities, corrupt frames or unwanted changes in generated footage without replacing the good parts of the same video. The initial and only product users for now are external AI tools. The media can come from any source, including recorded or manually edited footage, but a human-facing editor is not in current scope.

FrameGraft is not a video generator, a vision-language model, an automated quality critic, an AI orchestrator, or a model-specific plugin. It will not call AI providers or require API keys, subscriptions, prompts, external inference or an internet connection. External AI tools may obtain an existing clip, call their own separately authorized generation service, or use any conventional editing method to create a replacement clip. They own that decision, the repair itself and the visual review. FrameGraft owns deterministic timeline operations, version history and media assembly.

## Integration boundary

| External AI tool | FrameGraft |
| --- | --- |
| Discover a project, decide desired edit | Expose project, branch and snapshot metadata |
| Identify unwanted footage | Read frame references, thumbnails, anchor images or a range export |
| Create/choose replacement footage using any method | Normalize and ingest supplied local media |
| Decide intended range, length and audio policy | Apply the explicit edit on the intended branch and commit |
| Review visual continuity, approve or reject | Exact identity diff, preview export, merge, retain history |

The primary client interface is local stdio MCP for external AI tools. The CLI and Python service remain available for programmatic tool automation, development and validation. Clients can exchange MP4 files and JSON frame references; FrameGraft itself does not need an AI service integration. A future authenticated transport or stable SDK may improve compatibility with remote clients, but is not required for the local engine. An AI tool must have an appropriate client/connector and permission to access the FrameGraft process and its media paths; not every AI product supports local MCP or uploads today.

## Primary scenario: repair a small broken part of otherwise usable footage

Example: a 60-second video at 24 fps contains 1,440 frames. The subject's appearance breaks at frames 480–551 (20–23 seconds).

1. Discover the project, read the main snapshot and create a branch from that exact commit.
2. Inspect frames and export [480,552), plus surrounding frames as needed. External editors can receive the exact range or anchor images.
3. Supply a corrected video from any source. It can be an externally generated 72-frame clip, a manually corrected segment, or the corresponding portion of a different ingested candidate.
4. Replace [480,552). Pass the expected branch head when committing. Select explicit audio behavior; same-length silent patches preserve the original audio by default.
5. Diff the candidate against the base. If 72 frames actually differ and duration is unchanged, the 1,368 other video frame references remain identical. Verify continuity externally.
6. Merge the reviewed snapshot or leave it as an alternative. Export the full video while reusing encoded video packets.

This workflow avoids requiring regeneration of the full timeline. It does not guarantee that an external tool can produce a visually coherent patch or that all generators can generate an exact-length segment. FrameGraft preserves stored canonical media, not the original source file's pre-ingest encoding or raw pixels after lossy normalization.

## Additional high-value scenarios

| Scenario | Why it matters | Existing building blocks |
| --- | --- | --- |
| Different candidate takes | Compare a new generation or alternate shot without discarding the original | Branch, ingest, replace, export, diff |
| Select the best portion of a complete alternate generation | Some generators output whole clips rather than isolated patches | Ingest alternate clip; extract aligned frame references from a candidate commit; replace only selected frames |
| Restore a previously good shot | Later edits may introduce drift or unwanted content; recover from history without recreating the clip | Review old immutable snapshot and target head; restore a selected range or entire snapshot in a new guarded commit |
| Parallel repair of different shots | Independent editors or tools can work without overwriting each other | Branch, expected-head edit, three-way merge and conflict detection |
| Assemble different versions from reusable footage | Shorter/longer cuts, alternative intros or endings, trailers, and reordered shots | Insert/delete/replace and manifest range reuse within a project |
| Preserve a soundtrack while changing visuals | Silent visual repair should not force replacement of dialogue or music | Same-length silent patch with original aligned audio |
| Clip-level handoff | External tools may need a segment and context instead of the whole asset | Exact range export, thumbnails and full-resolution anchor images |
| Exchange reviewed edits between tools | An editor should prepare a change without immediately mutating history | Same-repository portable patch JSON, explicit audio policy, validation and guarded application |
| Audit and reproduce edits | Know what changed and from which commit; replay a previously approved timeline | Immutable commit IDs, parent history, manifests, exact diff and export |
| Protect production work | Recover video assets and complete version history after local loss | Verified local whole-store backup and fresh recovery, no remote service |

## Out of scope

- Desktop and web editors. External AI clients provide the user interface.

- Built-in AI generation, AI repair, prompt optimization, model scoring, model-provider SDKs, AI tool orchestration and provider-specific adapters.
- Automatic scene blending, character continuity fixes, visual inpainting or transitions. Those may be performed by the external editor and ingested as normal footage.
- A full nonlinear editing suite (effects, layered tracks, complex compositing) until there is a demonstrated need. Prioritize reliable surgical editing, portable data and interoperability first.

## Acceptance criteria for AI-tool compatibility

- No credentials or provider account needed to run any FrameGraft command.
- Discover and inspect projects on a new client without prior knowledge of IDs.
- Read a stable commit identity and bounded frame references, export only desired ranges, and import replacement assets from local files.
- Prevent a delayed edit from silently applying against a newer branch head when a reviewed commit ID is provided.
- Keep source and alternate versions intact; reject ambiguous conflicts.
- Document stable JSON/MCP contracts, and test them with provider-neutral clients and synthetic media rather than paid AI calls. The [runnable local interoperability example](mcp-compatibility.md) demonstrates independent review, native preview retrieval and exact cross-interface patch identity; it is not an automatic AI repair or broad client certification.
