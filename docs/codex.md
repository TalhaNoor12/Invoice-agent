# Connect Invoice Agent to Codex

Complete the [Python setup](../README.md#macos-setup) and install the Codex CLI. From the repository root, register the local stdio server with the virtual environment that contains the editable install. The shell expands each path at registration time, so Codex can launch the server from another directory.

```sh
codex mcp add invoice-agent \
  --env "INVOICE_DB=$PWD/data/audit.sqlite3" \
  --env "INVOICE_INBOX_DIR=$PWD/data/invoices" \
  -- "$PWD/.venv/bin/python" -m invoice_mcp
codex mcp list
```

`INVOICE_DB` selects the SQLite audit file. The example shares the Streamlit database. To use a separate database, supply an absolute path in an existing writable directory. `INVOICE_INBOX_DIR` selects the directory of synthetic PDFs that processing may open. A confirmed processing call creates the database if needed. Read tools work without Ollama. For PDF processing, start local Ollama with the selected model available. Add `--env INVOICE_MODEL=your-local-model` before `--` to override the default `gemma4:12b`.

## Verify the connection

1. Check that `codex mcp list` includes `invoice-agent` with the expected Python executable and module.
2. Start a fresh Codex TUI with `codex`. Enter `/mcp` and inspect the entry for `invoice-agent`. Expect six read tools and three write tools.
3. Ask “What invoices are waiting for review?” Codex can call `list_review_queue` without changing the database. An empty queue is a valid result.

If the entry is configured but its tools fail to load, check the registered interpreter and the editable installation. If the queue differs from Streamlit, check the database path. For writes, request a preview and inspect the target, review version, and reason before authorizing confirmation. The terminal client's interactive confirmation prompt belongs to that client. [Codex MCP documentation](https://developers.openai.com/codex/mcp)
