# OpenBooks — Zero-Dependency Legal & Free Open-Access Book/Paper CLI + MCP Server

**0 external dependencies · Pure Python stdlib · Dual-mode (CLI + stdio JSON-RPC MCP) · 9 legitimate open sources**

OpenBooks is a lightweight, zero-dependency Python tool that lets both humans (via CLI) and AI agents (via stdio MCP) search, verify, and download **only** legitimate public-domain and open-access books, monographs, and scholarly papers—with zero shadow libraries, zero API keys, and zero external `pip` packages.

---

## Why OpenBooks?

- **Zero dependencies**: Single-file Python 3.10+ script using only the standard library (`urllib`, `json`, `xml.etree.ElementTree`, `zipfile`, `csv`, `concurrent.futures`).
- **Dual-mode in one file**: Run directly as a terminal CLI (`openbooks search "..."`) or as an `stdio` JSON-RPC 2.0 MCP server (`openbooks mcp`) for Claude, Cursor, Codex, or any MCP-compatible agent.
- **Strict legal & provenance guard**: Downloads are restricted to explicitly verified schemes (`aozora:`, `archive:`, `arxiv:`, `openalex:`), with dual verification on Internet Archive (official collection + pre-1930 public-domain / open-access license checks).

---

## 9 Supported Primary Sources

1. **Aozora Bunko (青空文庫)** — Japanese public-domain literature (full-text ZIP/HTML/TXT)
2. **Internet Archive** — Explicitly licensed PD (pre-1930) & verified open-access collections
3. **arXiv** — Open-access preprints & monographs (PDF + metadata)
4. **OpenAlex** — Open-access scholarly works & PDFs
5. **Open Library** — Worldwide catalog & ISBN metadata
6. **openBD** — Japanese ISBN metadata, TOC & blurbs
7. **CiNii Books** — Japanese academic & library holdings
8. **J-STAGE** — Japanese scholarly articles
9. **Crossref** — DOI & ISBN bibliographic metadata

---

## Quick Start

### 1. CLI Mode

```bash
# Search across all 9 legal open sources
python3 openbooks.py search "quantum mechanics"

# Search Japanese public-domain literature (Aozora Bunko)
python3 openbooks.py search "銀河鉄道の夜" --sources aozora

# Download a verified open-access item
python3 openbooks.py download "arxiv:2504.14343"
```

### 2. stdio MCP Server Mode

```bash
python3 openbooks.py mcp
```

Add to your MCP client config:

```json
{
  "mcpServers": {
    "openbooks": {
      "command": "python3",
      "args": ["/path/to/openbooks.py", "mcp"]
    }
  }
}
```

---

## License

MIT License — see [LICENSE](LICENSE).
