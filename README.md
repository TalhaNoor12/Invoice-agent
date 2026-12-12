# Invoice Agent

Invoice review takes time because someone has to transcribe fields from PDFs, check the arithmetic, and reconcile each invoice with its purchase order. Invoice Agent runs those checks locally for English and German invoices and sends exceptions to a human reviewer. Ollama extracts structured fields. Python decides whether an invoice can be auto-approved, and SQLite records the original route, review edits, and human decisions.

## Architecture

```mermaid
flowchart TD
    Upload[Streamlit upload or sample folder] --> Parse[Parse PDF with PyMuPDF]
    Eval[Eval harness reads synthetic PDFs] --> Parse
    Parse -->|Page has sparse text| OCR[Tesseract OCR in English and German]
    Parse -->|Native text| Extract[Extract invoice fields with local Ollama]
    OCR --> Extract
    Extract --> Schema[Pydantic schema validation]
    Schema -->|Valid extraction| Validate[Deterministic invoice validation]
    Validate --> Match[Match purchase order in SQLite]
    PO[Purchase order CSV] --> Match
    Match --> Route{Routing decision}
    Parse -->|Parse failure| Route
    Schema -->|Extraction failure| Route
    Route -->|All checks passed| Approved[Auto-approved]
    Route -->|Any failure| Review[Human review queue]
    Approved --> Audit[(SQLite audit log)]
    Review -->|Original route, edits, and decisions| Audit
    Route -->|Extraction and route| Score[Score against paired ground-truth JSON]
    Score --> Reports[Timestamped eval reports]
```

## macOS setup

From the repository root, use [Homebrew](https://brew.sh/) to install Python 3.12, Tesseract, and its language packs. The OCR fallback needs `eng` and `deu`. [Python formula](https://formulae.brew.sh/formula/python@3.12) · [Tesseract language formula](https://formulae.brew.sh/formula/tesseract-lang)

```sh
brew install python@3.12 tesseract tesseract-lang
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
tesseract --list-langs
pytest -q
```

Install and start [Ollama for macOS](https://ollama.com/download/mac) on the Mac, then download the local model. For local-only mode in the desktop app, run `launchctl setenv OLLAMA_NO_CLOUD 1` and restart Ollama. [Ollama local configuration](https://docs.ollama.com/faq#how-do-i-disable-ollamas-cloud-features)

```sh
ollama pull gemma4:12b
export INVOICE_MODEL=gemma4:12b
```

The repository includes 60 synthetic PDFs with paired JSON labels and a purchase-order CSV. `python data/generate.py` regenerates the fixtures with the default seed. Use synthetic invoices in the app and tests.

## Run the UI

```sh
streamlit run app/ui.py --server.address 127.0.0.1
```

Open [http://localhost:8501](http://localhost:8501). Upload a synthetic PDF or process the sample folder. The Process tab shows the PDF, extracted fields, validation, and PO results. A named reviewer can save corrections, approve, or reject from the Review queue. The Audit log shows the original extraction and subsequent events. The app stores its database in `data/audit.sqlite3` and uploaded PDFs in `data/uploads/`.

## Run evals

```sh
python -m evals.run --model gemma4:12b --limit 3
python -m evals.run --model gemma4:12b --sample 12
python -m evals.run --model gemma4:12b

ollama pull qwen3.5:9b
python -m evals.run --model qwen3.5:9b --sample 12
python -m evals.compare evals/results/FIRST.json evals/results/SECOND.json
```

`--limit N` takes the first N PDFs in filename order. `--sample N` uses seed 42 to select equal numbers of English and German invoices, covering all four fault types. Use an even N of at least six so the sample can include the original invoice needed to test duplicate detection. The runner prints the selected filenames and progress for each invoice.

Each run writes a timestamped JSON report and a fresh SQLite audit database to `evals/results/`. Use `--db PATH` to choose a database location and `--resume` to reuse a compatible checkpoint. For a fair model comparison, use the same fixture selection for both runs.

### Recorded results

These saved `gemma4:12b` runs cover a three-invoice smoke test and the full synthetic corpus. The smoke test contains zero faulty cases. The available reports cover Gemma only. The source filenames in [evals/results](evals/results/) are `20261211T180402533338Z.json` and `20261211T180716274586Z.json`, respectively.

| Metric | Three-invoice smoke test | Full corpus |
| --- | ---: | ---: |
| **Faulty invoices wrongly auto-approved** | **0 of 0** | **0 of 10** |
| Invoices evaluated | 3 | 60 |
| Extraction failures | 0 | 0 |
| Average seconds per invoice | 11.67 | 8.62 |
| Auto-approval rate | 100% (3 of 3) | 80% (48 of 60) |
| Vendor | 100% (3 of 3) | 96.7% (58 of 60) |
| Invoice number, invoice date, currency, line items, subtotal, tax, total, and PO number | 100% each (3 of 3) | 100% each (60 of 60) |

Two valid German invoices went to review after the model omitted leading words from their vendor names. Both were flagged by the exact PO vendor check. The zero faulty approvals reflect the 10 labeled faults in this dataset.

## Docker Desktop on macOS

**Run Ollama on the host Mac.** The image contains the app and OCR tools. It connects to Ollama through `host.docker.internal:11434`. Start Docker Desktop and keep Ollama running with the selected model downloaded. [Docker Desktop host connectivity](https://docs.docker.com/desktop/features/networking/networking-how-tos/#connect-a-container-to-a-service-on-the-host)

```sh
docker build -t invoice-agent .
docker run --rm -p 127.0.0.1:8501:8501 \
  -e INVOICE_MODEL=gemma4:12b \
  --mount "type=bind,source=$PWD/data,target=/app/data" \
  invoice-agent
```

Open [http://localhost:8501](http://localhost:8501). The bind mount keeps uploads and the audit database on the Mac after the container exits. The native app defaults to `http://127.0.0.1:11434`, and the image sets `INVOICE_OLLAMA_HOST` to the Docker Desktop host endpoint.

## Limitations

- Evidence comes from 60 synthetic invoices in a narrow set of layouts. Real invoices, damaged scans, and unfamiliar layouts can produce different results.
- OCR can misread text, and schema validation can accept plausible values that differ from the PDF. The eval grades line items as an ordered list, so one incorrect item makes that entire field incorrect.
- PO matching requires the expected vendor spelling and currency. Small vendor-name omissions can send otherwise valid invoices to review. The demo supports EUR and USD and uses a local CSV snapshot for POs.
- Local model speed depends on hardware and model loading. The request deadline and output cap can leave difficult or long invoices in review.
- The UI assumes a trusted local operator. Reviewer names are entered manually, and the app stores synthetic PDFs and audit data on disk.

## License

[MIT](LICENSE)
