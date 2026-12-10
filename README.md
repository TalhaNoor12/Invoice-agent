# Invoice Agent

Scaffold for a local invoice-processing agent for English and German invoices. The planned pipeline extracts invoice fields with Ollama, validates them with Python, matches purchase orders, and records routing decisions in SQLite.

## Development

Use Python 3.12.

```sh
python -m pip install -e ".[dev]"
pytest -q
```

Keep synthetic invoice fixtures and their ground-truth JSON under `data/`. Project instructions are in [AGENTS.md](AGENTS.md).
