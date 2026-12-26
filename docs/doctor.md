# Local deployment preflight v1

Run before initializing or connecting an external AI tool to a local store:

```sh
framegraft doctor
framegraft doctor --min-free-bytes 10737418240
```

The second example checks a caller-selected 10 GiB budget; it is not a FrameGraft requirement. Set `FRAMEGRAFT_HOME`, `FRAMEGRAFT_FFMPEG` and `FRAMEGRAFT_FFPROBE` as usual. Use the same environment for the client/server and CLI. No cloud infrastructure, AI provider, credentials or generated media is involved.

## Versioned interfaces

- Python: `await FrameGraft(settings).doctor(min_free_bytes=None)` returns a `DoctorReport`.
- CLI: `framegraft doctor [--min-free-bytes INTEGER]` prints the equivalent JSON.
- MCP: discover `doctor` and call with `{}` or `{"min_free_bytes": 10737418240}`; read the typed object in structuredContent after checking protocol/isError. Report-level errors describe the environment, not a failed tool call.

| Report status | CLI exit | Meaning |
|---|---:|---|
| ready | 0 | All listed checks passed |
| warning | 2 | No detected blocking error; action or further verification needed |
| error | 1 | At least one blocking dependency, path, schema or requested disk-budget check failed |

A fresh accessible store path intentionally returns warning/uninitialized, not failure. Initialize explicitly only when authorized. A committed WAL or rollback journal with bytes returns warning/unverified; stop writers, close SQLite connections and retry. Existing legacy stores without an object fingerprint table warn; normal initialization can add the table but does not backfill trusted fingerprints. Use `fsck` for integrity, not doctor.

The report has `schema_version: 1`, overall status, installed package/Python/SQLite/MCP versions, FFmpeg/ffprobe version tokens and executable paths (null if unavailable), absolute store path, store state (uninitialized, ready, unverified, invalid), disk_checked_path, free_bytes, total_bytes, min_free_bytes and an ordered list of checks. Each check has code, status (ok/warning/error), message and a sorted missing capability/schema column list. Treat codes/status as machine-readable; messages are human-oriented and may change. Unknown checks may be added. Store state describes schema/path only; e.g. a ready store can have an overall error due to missing FFmpeg.

## Probes and boundaries

- Installed package metadata, Python 3.11+, SQLite in-memory foreign keys, recursive CTE and backup API.
- FFmpeg executable version banner, required canonical encoders, decoders, filters, muxers, demuxers, setts bitstream filter, file/pipe input and output protocols, copyts/fps_mode command options. FFprobe version banner and actual program-version JSON output. Commands use argument arrays and closed stdin, per-command 8 second post-launch timeout and at most 512 KiB captured output; over-limit, timeout, bad banner and nonzero exits are failures. No codec rendering in doctor. Listed capabilities are necessary, not evidence that every codec configuration or arbitrary source format works.
- Nearest existing store ancestor/root (disk free/total on that filesystem), advisory read/write/search access, existing objects directory and database/sidecar path types, required table/column presence. No test writes, creating directories, migrating DB, opening a write connection, scanning CAS or accessing remote data. Permission results depend on current identity; no claim that OS quota, mount, future write, nested CAS access or atomic rename will succeed. Free space can change immediately and does not predict scratch/export requirements on other volumes.
- SQLite schema is inspected only through an immutable read-only connection to the main DB when no nonempty WAL/journal is detected, so SQLite cannot create or modify sidecars. Observable database/sidecar changes during inspection cause a warning, not an authoritative result. This is not a concurrency lock, a live WAL reader, a complete schema compatibility proof or a corruption check; quiesce writers for reliable results. Use verified local backup/recovery and fsck for deeper checks.

## Clean wheel smoke

From the source checkout, build a wheel, create a **new** venv without system site packages, install the wheel and its declared dependencies (no dev extras), then run outside the checkout. POSIX example; use absolute paths for the checkout and venv. On Windows use the venv's Scripts/python.exe.

```sh
ROOT="$(pwd)"
WORK="$(mktemp -d)"
python -m pip wheel --no-deps --wheel-dir "$WORK" .
python -m venv "$WORK/venv"
"$WORK/venv/bin/python" -m pip install "$WORK"/framegraft-*.whl
cd "$WORK"
env -u PYTHONPATH "$WORK/venv/bin/python" "$ROOT/examples/smoke_installed.py"
```

The smoke requires a suitable FFmpeg on PATH and package-index access or a local trusted wheelhouse during installation. It checks imports from the venv, both installed console entry points, a fresh CLI preflight, real MCP negotiation/tool discovery and initialized preflight, a tiny synthetic silent three-frame ingest/guarded commit/export and CLI cross-check. Temporary media/store are destroyed; inherited FRAMEGRAFT_HOME is not used. This is a packaging/interoperability check, not repeated HD/UHD benchmarks or validation of every OS/SDK/client.
