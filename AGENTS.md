# FrameGraft contributor guide

## Using the engine

Follow the user's requested task. For video edits, start with the [quickstart](README.md#install) and [MCP workflow](docs/mcp-compatibility.md). Use only approved local paths. Check the project profile and current branch head before editing. Work on a separate video branch, review the diff, and export to a fresh path. Keep the original media intact.

## Development

- Use Python 3.11 or newer and install FFmpeg and ffprobe on PATH. In an activated virtual environment, run `python -m pip install -e ".[dev]"`.
- Review the [product scope](docs/product-scope.md), [implementation decisions](docs/implementation.md) and [Git semantics](docs/git-semantics.md) for the area you change.
- Keep the engine local and provider-independent. External clients supply media and editing decisions through MCP, the CLI or Python.
- Use typed Python, asynchronous SQLite access and FFmpeg argument arrays without a shell.
- Preserve immutable profile-scoped objects, canonical SHA-256 identities and transactional branch updates. Check reviewed commit IDs before changing a head.
- Use zero-based, half-open frame ranges. Preserve video stream copy on export.
- Use small synthetic fixtures for regression tests. Run `python -m pytest -q` and report checks and limitations. For packaging changes, follow the [wheel smoke test](docs/doctor.md#clean-wheel-smoke).
- Keep secrets, private media, generated files and local stores out of Git. Update public documentation when behavior changes.
