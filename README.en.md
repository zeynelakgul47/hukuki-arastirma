# Hukuki Araştırma (MVE)

[Türkçe](README.md) · [Contributing](CONTRIBUTING.md) · [MIT License](LICENSE)

MVE is an open-source Python MCP server for searching Turkish legislation, court judgments, and administrative decisions. It gives MCP clients access to search, document lookup, and passage verification, including case identifiers and source and coverage information when available.

Its local SQLite index supports Turkish keyword, phrase, and case-reference search. An optional semantic index adds semantic and hybrid search. Connectors query Bedesten and public institutional sources for live lookups.

## Run the offline demo

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and run these commands from PowerShell or Bash.

```sh
git clone https://github.com/zeynelakgul47/hukuki-arastirma.git
cd hukuki-arastirma
uv sync --locked --python 3.12 --extra dev
uv run --no-sync python scripts/demo_mcp.py
```

The demo starts the real MCP server over STDIO, lists its 19 tools, and retrieves a synthetic document from a temporary SQLite index. Once the dependencies are installed, the demo uses no network, API key, or external dataset.

## Connect to Codex

Replace `/absolute/path/to/hukuki-arastirma` with your clone’s absolute path. On Windows, a path such as `C:/Projects/hukuki-arastirma` works.

```sh
codex mcp add hukuki-arastirma -- uv --directory "/absolute/path/to/hukuki-arastirma" run --no-sync python -m hukuki_mcp
codex mcp list
```

Start with `legal_research_guide` for tool usage. For a live lookup, ask Codex to find the Turkish Code of Obligations with `mevzuat_ara` and show its source metadata. This query connects to Bedesten. See the [Codex MCP documentation](https://developers.openai.com/codex/mcp).

## Dataset and project scope

A separate local installation uses a corpus of roughly **11 million decisions**. This repository distributes the application and small test fixtures. The corpus, derived indexes, and private deployment data are kept outside the repository. Bring your own compatible Parquet data to build a local index. See [.env.example](.env.example) and the [archive test](tests/test_archive.py) for paths and an example record.

Live searches send query terms to the selected source. For local-only court searches, use `arsiv_ara` or set `kaynak="yerel"` on `ictihat_ara`. Coverage depends on the available sources, and live results may be delayed or partial. Review the source text and coverage warnings before citing a result.

Run the tests with `uv run --no-sync python -m pytest -q -p no:cacheprovider`. The [contribution guide](CONTRIBUTING.md) describes the review workflow. See [NOTICE](NOTICE) for acknowledgements and licenses for the vendored components.
