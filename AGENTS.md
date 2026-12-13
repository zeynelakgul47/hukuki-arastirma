# AGENTS.md

MVE is a Python 3.12 and FastMCP server for Turkish legal research. Server code is in `hukuki_mcp/`, source adapters are in `vendor/`, and tests are in `tests/`. Use `uv.lock` for reproducible dependencies.

## Verification

```sh
uv sync --locked --python 3.12 --extra dev
uv run --no-sync python -m pytest -q -p no:cacheprovider
uv run --no-sync python scripts/demo_mcp.py
```

Use fixture responses or temporary databases for tests. Run the demo to verify the STDIO connection and a real local search over a synthetic document.

## Project rules

- Use a separate branch, with a regression test when fixing a defect. Preserve the file’s existing line endings.
- Keep the 19 public MCP tools compatible with current clients. Update tests and the research guide when tool contracts change deliberately.
- Preserve source identifiers, case metadata, dates, and the `freshness`, `partial`, and OCR warnings. Report incomplete searches and ambiguous matches as such.
- Keep local archives, indexes, model files, secrets, and private logs out of Git. Use a temporary `HUKUKI_DATA_DIR` when testing with a local installation present.
- Use public test fixtures and connection mocks for source adapters. Keep TLS verification enabled and respect source access controls and rate limits.
