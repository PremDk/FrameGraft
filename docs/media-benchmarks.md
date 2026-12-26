# Synthetic media benchmark and repair validation

From a FrameGraft source checkout with FFmpeg/ffprobe on PATH:

```sh
python -m pip install -e '.[dev]'
python -m pytest -q
mkdir -p .benchmark-results
# Four short HD smoke cases (720p/1080p × 24/30 fps, one second each)
python -m benchmarks.media > .benchmark-results/hd-smoke.jsonl
# Longer opt-in workload; pick a resolution and fps to control time and disk use
python -m benchmarks.media --resolution 720p --fps 24 --seconds 60 > .benchmark-results/720p-24-60s.jsonl
python -m benchmarks.media --resolution 1080p --fps 30 --seconds 300 > .benchmark-results/1080p-30-300s.jsonl
# Run a short ingest profile on the intended scratch volume (separate from timings).
python -m benchmarks.profile_ingest --resolution 1080p --fps 30 --frames 60 > .benchmark-results/ingest-profile.json
# Focused comparisons (encode/publish and metadata commit, not full media benchmarks).
python -m benchmarks.compare_batch_io --resolution 1080p --fps 30 --work-dir /path/to/ext4-scratch
python -m benchmarks.compare_batch_io --resolution 8k --fps 24 --frames 1 --work-dir /path/to/ext4-scratch
python -m benchmarks.profile_commit --frames 1800 --work-dir /path/to/ext4-scratch
# Explicit UHD smoke cases: use a suitable disk-backed volume and available RAM.
python -m benchmarks.media --resolution 4k --fps 24 --frames 6 --work-dir /path/to/scratch
python -m benchmarks.media --resolution 8k --fps 24 --frames 6 --work-dir /path/to/scratch
```

Each case uses a fresh isolated store and writes one JSON line after passing all checks. Fixtures, CAS and exports use a temporary directory (optionally under an existing `--work-dir`); each case is removed on normal completion or exceptions. The generated report directory is ignored by Git. A crash or process kill may leave temp files behind. No external providers, input clips, network service or private footage are required. Longer workloads can take substantial time and scratch space; select a suitable local volume. `--resolution all` remains HD-only; 4k and 8k must be explicitly selected. `--frames` is mutually exclusive with `--seconds` and allows exact short native fixtures (minimum six frames). Run in isolation for comparable timings. When measuring disk-backed throughput, use `--work-dir` on the intended storage volume (the OS default temporary path may be RAM-backed).

## Fixture and checks

- Original: FFmpeg `testsrc2` moving pattern at the requested native resolution and frame rate, 997 Hz tone at 48 kHz, H.264/8-bit yuv420p with AAC. Silent patch: solid red repeated frames, approximately 0.25 s centered in the timeline (at least 2 frames). The solid patch intentionally exercises exact deduplication, not visually realistic repair.
- FrameGraft normalizes and ingests, creates an original commit, branches from it, and exports before and after an explicit equal-length replacement guarded by the original commit ID. Validates original manifest outside the patch, identical per-frame audio references, unchanged original branch, replacement deduplication and changed payloads in the patch.
- ffprobe checks native dimensions, codecs, FPS, exact packet count, PTS/DTS and packet duration at every frame, video start and exact duration, audio start/end skew (within one AAC frame, 21.333 ms). Both exports must decode successfully. Annex B SHA-256 packet hashes must match outside the patch and differ throughout the patch; hashes of decoded exported audio must match before/after. This is preservation of canonical media; intake and AAC export are lossy, and tone/stream metadata do not establish real-world perceptual lip sync.
- JSON records input/source durations, frame count, unique video frames/audio chunks, CAS logical bytes broken down by video/thumb/audio and after patch, patch range/length, timed source ingest and each export, patch ingest, frame throughput, export dimensions/stream timing and correctness flags. Timings exclude fixture generation, separate timeline edits and validation probes; source ingest includes frame registration. CAS logical bytes are summed file lengths; allocated CAS bytes sum `st_blocks × 512` where supported. Both exclude directory metadata, temporary working space and SQLite footprint. The harness also records separately timed initial commit and repair commit, scratch volume size/free-at-start, parent RSS lifetime high-water mark and OS-reported waited-child RSS lifetime high-water mark on Linux/macOS (not summed process-tree memory), and I/O block-operation deltas for the whole case (not physical bytes; page-cache-dependent). Multi-case RSS values are cumulative, not per-case peaks; run one case per process for interpretable results. Values are null on unsupported platforms. Earlier benchmark runs used the original harness without these extended metrics.
- `tests/test_benchmark.py` uses identical checks at 96×64 for 12/15 frames at 24/30 fps, plus a tiny ingest-profile contract test. Regular CI need not run lengthy HD or UHD workloads.
- `benchmarks.profile_ingest` runs the actual worker in the profiled thread and separately times frame registration and the initial commit. cProfile cumulative wall times are nested (do not add them); subprocess time includes FFmpeg waiting, not its internal CPU breakdown. The command records hashes of the ordered manifest and the stored video, thumbnail and audio objects outside the timed work, allowing comparison across code changes on the same synthetic fixture.

## Initial local results — 2026-12-22

Linux x86_64 VM, AMD EPYC 7763 64-Core Processor (9 logical/affinity CPUs visible, actual reserved capacity unknown), Python 3.12.16, FFmpeg/ffprobe 7.1.6 (Debian). Synthetic cold **stores** (not necessarily cold OS caches); default `/tmp` was a RAM-backed tmpfs, so these timings do not characterize physical disk I/O. One invocation of the four-case one-second matrix; local pytest ran concurrently with the early cases, so times are directional only. Logical CAS sizes are exact for this run; elapsed times rounded to milliseconds.

| Case | Frames / unique | Patch frames | CAS initial / after (bytes) | Ingest (s) | Original export (s) | Patch ingest (s) | Repair export (s) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 720p24 | 24 / 24 | 6 | 1,445,133 / 1,450,323 | 7.167 | 0.623 | 0.987 | 0.993 |
| 720p30 | 30 / 30 | 8 | 1,730,472 / 1,735,662 | 8.827 | 0.939 | 0.998 | 1.414 |
| 1080p24 | 24 / 24 | 6 | 2,217,212 / 2,222,590 | 6.617 | 0.777 | 1.124 | 0.700 |
| 1080p30 | 30 / 30 | 8 | 2,616,695 / 2,622,073 | 10.234 | 0.896 | 1.033 | 0.862 |

All four passed every correctness check: expected one-second duration for both streams, zero measured start/end skew, native dimensions, exact CFR, successful decode, all 80 untouched packets identical across the cases, all 28 patch packets different, identical decoded audio, unchanged `main`. Each patch stored only one new unique frame and thumbnail; audio storage did not increase. No engine code change was needed. Local `python -m pytest -q`: 10 passed (one third-party pytest deprecation warning).

### 60-second 720p24 run (same VM, separate local run)

Command: `python -m benchmarks.media --resolution 720p --fps 24 --seconds 60 --work-dir /tmp`. No concurrent local pytest/other benchmark. `/tmp` was tmpfs, not a physical-disk benchmark; VM contention, cache state and reserved CPU capacity are not controlled.

| Metric | Measured |
| --- | ---: |
| Source video / audio durations | 60.000 s / 60.000 s |
| Source MP4 | 28,409,432 bytes |
| Total / unique video frames | 1,440 / 1,440 |
| Unique aligned audio chunks | 1,440 |
| Original CAS video / thumbnail / audio | 53,767,060 / 24,699,929 / 11,583,360 bytes |
| Original / patched CAS total | 90,050,349 / 90,055,539 bytes |
| Patch [717,723), 6 frames / unique | 6 / 1 |
| Additional CAS bytes | 5,190 (no extra audio) |
| Original ingest | 186.487 s (7.72 frames/s) |
| Original export | 20.310 s (70.90 frames/s) |
| Silent patch ingest | 1.091 s |
| Repaired export | 13.586 s (106.00 frames/s) |
| Original / repaired MP4 | 53,141,291 / 52,923,799 bytes |
| Output video / audio (both exports) | 60.000 s / 60.000 s |
| Measured A/V start and end skew (both exports) | 0.000 s |

All checks passed: full native 1280×720, 24 fps, 1,440 output frames, exact packet PTS/DTS/duration, successful decode, 1,434 untouched packet payloads identical, all six patch packets different, all original audio refs and decoded exported audio preserved, and unchanged `main`. The repeated red patch is one newly stored frame plus thumbnail. Note the source generation, timeline edits, and validation time are not included in the timing fields. One case only; differences between original and repaired export timings are not controlled for filesystem/OS cache or VM conditions.

**Interpretation:** Ingest dominates both short runs and the minute case; the 720p test took ~3.1× clip duration to ingest, while the full repaired export took ~13.6 s. That is useful baseline evidence, **not a 1–3 second export guarantee**. The synthetic workload does not characterize diverse texture/compression/audio conditions; logical file length ignores allocation and temp/SQLite overhead. Repeat on disk-backed storage and run longer 1080p workloads; profile decode, RGB hashing/pHash/thumbnail, DB registration and batch encoding before choosing an optimization. HD evidence does not verify 4K/8K; those require separate native-resolution correctness, RAM/disk/I/O and decode checks.

### 60-second 1080p30 run — disk-backed baseline (before ingest refinements)

Command: `python -m benchmarks.media --resolution 1080p --fps 30 --seconds 60 --work-dir /path/to/ext4-scratch`. Linux VM, same CPU/FFmpeg/Python as above, ext4 virtual disk, approximately 18 GB free before the run. No concurrent local pytest or competing benchmark. Allocated CAS file blocks sampled from the actual store after original ingest and after patch ingest using `st_blocks × 512`; read-only metadata sampling can affect OS caches. Original harness did not record RSS, block operation counters, or commit timing for this run.

| Metric | Measured |
| --- | ---: |
| Source video / audio durations | 60.000 s / 60.000 s |
| Source MP4 | 65,853,692 bytes |
| Total / unique video frames | 1,800 / 1,800 |
| Unique aligned audio chunks | 1,800 |
| Original CAS video / thumbnail / audio logical | 123,658,504 / 27,935,902 / 11,599,200 bytes |
| Original / patched CAS logical total | 163,193,606 / 163,198,984 bytes |
| Original / patched allocated CAS file blocks | 171,823,104 / 171,831,296 bytes |
| Patch [896,904), frames / unique | 8 / 1 |
| Additional CAS logical / allocated | 5,378 / 8,192 bytes |
| Original ingest | 506.102 s (3.56 frames/s) |
| Original export | 52.352 s (34.38 frames/s) |
| Silent patch ingest | 3.445 s |
| Repaired export | 49.879 s (36.09 frames/s) |
| Original / repaired MP4 | 121,325,690 / 120,794,062 bytes |
| Output video / audio (both exports) | 60.000 s / 60.000 s |
| Measured A/V start and end skew (both exports) | 0.000 s |

All checks passed: native 1920×1080, 30 fps; 1,800 output frames; exact CFR packet PTS/DTS/duration; successful decode; 1,792 unchanged video packet payloads; all eight patch payloads changed; identical decoded AAC and original audio refs; unchanged source branch. This one-run synthetic baseline measures ~8.44× clip duration for source ingest and ~0.83× clip duration for repaired export. No direct performance comparison with the 720p tmpfs run (resolution, fps and storage differ). It does not establish production latency, repeatability or physical I/O throughput.

### Ingest stage profile and conservative refinement

Separate fresh 60-frame 1080p30 synthetic clips on the same ext4 VM, before and after this change, using `python -m benchmarks.profile_ingest --resolution 1080p --fps 30 --frames 60 --work-dir /path/to/ext4-scratch`. cProfile wall times include profiler overhead and nested subprocess waits; VM/cache conditions not controlled. Do not compare total profile timings directly against the one-minute normal benchmark.

| Stage | Before (s) | After (s) |
| --- | ---: | ---: |
| Worker total (wall) | 16.087 | 17.290 |
| Video normalization total (nested) | 15.465 | 16.748 |
| Batch encode/spool/publish (nested) | 6.303 | 7.477 |
| Preview/identity (nested; before includes redundant SHA) | 5.614 | 6.752 |
| Decode pipe and PCM reads (nested) | 3.053 | 1.880 |
| All SHA-256 calls (nested) | 0.887 (180 calls) | 0.545 (120 calls) |
| Audio worker total (nested) | 0.617 | 0.538 |
| DB registration (separate) | 0.039 | 0.024 |
| Initial commit (separate) | 0.512 | 0.504 |

Identified and removed two unnecessary operations without changing the codec/profile or pHash/thumbnail algorithms: reuse the normalized RGB SHA-256 obtained before deduplication instead of calculating it again during preview generation; return a complete buffered frame read directly instead of copying it through a bytearray and back to bytes. The short-read/truncated-EOF path still loops and returns the bytes received. SHA calls fell by exactly 60 on the 60 unique video frames. The before/after manifest, frame objects (complete TS bytes), JPEG objects and WAV objects all had identical aggregate SHA-256 fingerprints; logical CAS size was identical (5,280,793 bytes). The worker elapsed time actually increased in this pair of runs, despite lower measured hashing and read times; no overall speedup is established by this noisy sample. Retain structural work/copy reduction, not a latency promise. Batch encoding/subprocess overhead and image preview creation dominate; profile FFmpeg internally before changing encoder/spool strategy, and do not change the canonical encoding contract casually.

Final local regression suite after the refinement: 12 passed (one third-party pytest deprecation warning, 31.86 s). Tests cover short and complete buffer reads, unchanged preview metadata, one hash per decoded video occurrence plus aligned audio chunk, and all prior repair/MCP behavior.

### Explicit native UHD smoke tests — after ingest refinement

Separate fresh single-case CLI processes on the same Linux/ext4 VM: `python -m benchmarks.media --resolution 4k --fps 24 --frames 6 --work-dir /path/to/ext4-scratch` and the same command with `8k`. Both passed. Each input is six unique frames (0.250 s), with four solid-red patch frames deduplicated to one object, two unchanged packets (one on each side), and six source audio chunks. This fixture intentionally tests native spatial dimensions and the repair path, not sustained throughput or visually realistic replacement. Native decoding was via FFmpeg 7.1.6 on the VM; no cross-device decoder coverage.

| Metric | 4K UHD | 8K UHD |
| --- | ---: | ---: |
| Output dimensions | 3840×2160 | 7680×4320 |
| FPS / output frames | 24 / 6 | 24 / 6 |
| Video / audio duration (both exports) | 0.250 s / 0.250 s | 0.250 s / 0.250 s |
| A/V start/end skew | 0 / 0 s | 0 / 0 s |
| Original CAS logical bytes | 1,660,135 | 5,940,501 |
| Original CAS allocated bytes | 1,687,552 | 5,963,776 |
| Additional patch logical / allocated bytes | 6,506 / 8,192 | 11,206 / 16,384 |
| Original ingest | 10.968 s | 32.199 s |
| Original export | 1.123 s | 3.929 s |
| Patch ingest | 3.087 s | 9.158 s |
| Repaired export | 0.731 s | 4.077 s |
| Parent RSS high-water (bytes) | 163,262,464 | 329,158,656 |
| Waited-child RSS high-water (bytes) | 437,465,088 | 1,587,912,704 |
| Parent / child output block operations | 346,048 / 9,720 | 1,375,016 / 33,552 |

For both cases, input and output dimensions stayed native, each PTS/DTS/duration was exact, both streams fully decoded, unchanged video packet payloads matched, all target packet payloads changed, original audio refs and decoded export audio were identical, and the source branch was unchanged. Resource high-water values are separate OS lifetime maxima for the single-run parent and waited children, **not simultaneous aggregate RSS**. Reported block operations are OS counters for the entire run, including fixture creation and validation, not physical disk bytes; both input counters were zero (page cache). No peak scratch-space or full process-tree sampling yet. 4K/8K 24fps, 8-bit H.264/AAC correctness is verified only for these six-frame synthetic cases on this specific FFmpeg build. Longer UHD workloads, 30 fps, visual diversity, different decoder/platforms and HDR/10-bit remain unverified.

### 2026-12-23 — focused batch I/O and timeline commit refinement

The existing minute-long HD and UHD end-to-end runs were not repeated. New targeted comparisons run serially on the Linux VM, AMD EPYC 7763 with nine visible CPUs, Python 3.12.16, FFmpeg 7.1.6, ext4 `/workspace`. These are separate single-run component timings, not repeated production benchmarks.

**Encoder input:** `benchmarks.compare_batch_io` supplies the same bounded batch of distinct synthetic RGB frames to the former file-spooled encoder and current streamed-stdin implementation, with identical encoder parameters, segment boundaries, frame order and CAS publication. It compares complete TS and thumbnail bytes for each identity. Fixture/preview generation and byte verification are excluded from the timed intervals. Both comparisons passed with exactly identical stored TS/JPEG bytes.

| Native batch | Raw temporary RGB file avoided | File spool encode/publish | Stream encode/publish | Parent OS output block operations, spool → stream |
| --- | ---: | ---: | ---: | ---: |
| 1080p30, 10 unique frames | 62,208,000 bytes | 0.988 s | 1.341 s | 123,216 → 1,712 |
| 8K24, 1 native frame | 99,532,800 bytes | 2.971 s | 2.195 s | 196,432 → 2,032 |

The direct input path avoids creating or rereading the raw temporary file (without joining all frame buffers); it preserves the existing batch size and H.264 settings. The 1080p sample was slower and the 8K sample faster; no overall ingest latency improvement is established. The storage/write reduction is the reason for using the streamed path. Block-operation counts are OS counters, not measured physical disk bytes. The 8K trial is a one-frame encoder transport equivalence check, not a new sustained UHD/end-to-end test. Unsupported cross-build encoder bitstream differences, long-run timing and actual storage-device I/O remain to be characterized. Child error handling/cleanup and tiny file-vs-pipe equivalence have regressions.

**Timeline commit:** `benchmarks.profile_commit --frames 1800 --work-dir /path/to/ext4-scratch` measures a single guarded insertion of 1,800 distinct registered frame refs using tiny placeholder CAS objects (metadata/existence only, not valid encoded media). Before/after each uses a fresh store, checks exact manifest order, and counts SQLite connections opened during the edit.

| Metric | Prior per-ref lookup | Bulk scoped lookup |
| --- | ---: | ---: |
| Commit wall time | 5.2575 s | 0.08459 s |
| SQLite connections opened | 1,804 | 5 |

One run per version: ~62× faster for this metadata-only fixture, not a media ingest/export speed claim. New code validates unique video hashes in parameterized chunks of 500 on one connection, then checks each distinct video/audio CAS object. It keeps repository scoping, missing-object rejection, immutable manifests and transactional expected-head protection. The regression crosses a chunk boundary, verifies wrong-repo/missing-video/missing-audio rejection without head mutation, and verifies repeated refs and exact timeline order. Full local suite: 15 passed, one dependency deprecation warning (30.41 s). No fresh minute-long HD or full UHD smoke benchmark was run after this change.
