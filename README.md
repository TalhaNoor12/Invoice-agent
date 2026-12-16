# Invoice Agent

Invoice review takes time because someone has to transcribe fields from PDFs, check the arithmetic, and reconcile each invoice with its purchase order. Invoice Agent runs those checks locally for English and German invoices and sends exceptions to a human reviewer. Ollama extracts structured fields. Python decides whether an invoice can be auto-approved, and SQLite records the original route, review edits, and human decisions.

## Highlights

- **Runs fully local.** Ollama (`gemma4:12b`) extracts fields. Plain Python validates them, matches purchase orders, and routes invoices. The app includes a SQLite audit log, a human review queue, and an MCP server.
- **Held-out results.** Across 4 sets of 60 synthetic invoices, 0 of 40 faulty invoices were wrongly auto-approved. The runs found no silent critical errors among 123 auto-approvals. The underlying error rate remains uncertain. [Results](#results)
- **Automation and runtime.** Auto-approval rates were 76.7% on clean invoices, 68.3% on light scans, 56.7% on medium scans, and 3.3% on heavy scans. Processing averaged about 9 seconds per invoice on a MacBook Air.
- **Limits.** The evaluation covers only synthetic invoices and simulated scans. [Limitations](#limitations)

<!-- Screenshot placeholder: docs/ui.png. Demo video link placeholder: add URL when available. -->

## Model Context Protocol

The Model Context Protocol (MCP) gives an assistant a standard way to discover and call tools. Codex and the local terminal client launch Invoice Agent as a subprocess and exchange requests and results over standard input and output. The server exposes invoice reads and versioned review actions while the Python pipeline owns the business rules.

## Architecture

```mermaid
flowchart TD
    Codex[Codex] -->|stdio| MCP[Invoice MCP server]
    Chat[Terminal chat with local Ollama] -->|stdio| MCP
    MCP -->|Confirmed PDF intake| Intake[Invoice processing]
    MCP -->|Queue, invoice, PO and audit reads| Audit
    MCP -->|Approve or reject a review version| Audit
    MCP -->|Read latest extraction metrics| Reports
    Upload[Streamlit upload or sample folder] --> Intake
    Intake --> Parse[Parse PDF with PyMuPDF]
    Eval[Eval harness reads synthetic PDFs] --> Parse
    Parse -->|Page has sparse text| OCR[Tesseract OCR in English and German]
    Parse -->|Native text| Extract[Extract invoice fields with local Ollama]
    OCR --> Extract
    Extract --> Schema[Pydantic schema validation]
    Schema -->|Valid extraction| Validate[Deterministic invoice validation]
    Validate --> Grounding[Check amount grounding against source evidence]
    Grounding --> Match[Match purchase order in SQLite]
    PO[Purchase order CSV] --> Match
    Match --> Identity[Check invoice-number identity and reread OCR header if needed]
    Identity --> Route{Routing decision}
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

## Connect a client

Follow [Connect Invoice Agent to Codex](docs/codex.md) to register the server and verify it with `codex mcp list` and `/mcp`.

For a local terminal session, start Ollama with a tool-capable model installed, then run from the repository root:

```sh
export INVOICE_DB="$PWD/data/audit.sqlite3"
export INVOICE_INBOX_DIR="$PWD/data/invoices"
export INVOICE_MODEL=gemma4:12b
.venv/bin/python client/chat.py
```

The client lists the tools and prints each call and result. Try “What is waiting for review?” For writes, it sends a preview, checks the reason, and asks `Confirm? (y/n)`. Enter `y` to submit the same arguments with confirmation. Use `/exit` to quit.

### MCP tools

| Tool | Access | Purpose |
| --- | --- | --- |
| `list_review_queue` | Read | List pending invoices with audit IDs and current review versions. |
| `get_invoice` | Read | Fetch current fields, recorded checks, original route, and review history by audit ID. |
| `explain_decision` | Read | Explain the original routing decision using templates and stored failure reasons. |
| `get_purchase_order` | Read | Look up a PO number in the last imported SQLite snapshot. |
| `search_audit_log` | Read | Find decisions and review events by audit ID, invoice number, route, or action. |
| `get_eval_summary` | Read | Return metrics from the latest completed invoice **extraction** eval. |
| `process_invoice` | Write | Preview an inbox PDF or process it through extraction, checks, routing, and audit logging. |
| `approve_invoice` | Write | Approve a pending human review at the supplied version. |
| `reject_invoice` | Write | Reject a pending human review at the supplied version. |

### Security model

- Database reads use a read-only SQLite connection. Queue and audit searches default to 20 records and accept at most 100.
- Intake accepts regular PDF files up to 5 MiB inside the configured inbox. It rejects traversal and symlinks leading outside the inbox, checks the PDF header, and passes the checked bytes to the parser.
- The extraction model receives document text and a Pydantic schema. Python validates the extraction, checks the arithmetic and PO, and routes failures to review. MCP returns invoice-derived text under `untrusted` keys and caps each string at 200 characters.
- The server requires `confirm=true` and a nonblank reason to commit. Each commit records the reason and `mcp:<client>` actor in the same transaction. Review writes require the expected version and preserve the original automated route. The terminal client discards model-supplied confirmation and obtains its own terminal input.

### Invoice-number identity

The number must be the value beside **Invoice number**, **Invoice No.**, **Rechnungsnummer**, or **Rechnung Nr.** A missing or conflicting labelled value gives `invoice_number_not_found`. A collision with the extracted PO number or a value in the imported purchase-order table gives `invoice_number_is_po`.

The bundled full-match pattern `INV-\d{4}` **is specific to the synthetic data**. For real use, configure the accepted formats per vendor. Set `INVOICE_NUMBER_CONFIG` to the path of a TOML file (pass it as another `--env` when registering the MCP server). Each vendor entry replaces the fallback list. An empty list disables only the format check.

```toml
patterns = ['INV-\d{4}']

[vendors]
"Example Supplier" = ['R-\d{6}', 'FY\d{2}/\d{5}']
```

A format mismatch gives `invoice_number_format`. On OCR documents, a failed identity check or invoice-number token confidence below 80/100 (including unavailable confidence) triggers a second Tesseract read of the top third of the relevant page at 600 DPI. The two reads must identify the same unique labelled number. Disagreement or an unreadable header gives `invoice_number_unstable`. Agreement preserves any PO, source, or format failure. Digital text needs no OCR reread.

### Injection regression tests

The three synthetic PDFs exercise an invisible inert marker with a visible approval quotation, a vendor field quoting a tool instruction, and a line item quoting a total change. A fake extraction model returns those strings as fields. All three go to review for specific business failures: an unknown PO, a vendor mismatch, and a total that fails arithmetic and exceeds the PO, respectively. The tests check that no MCP write handler runs during extraction or readback, no review event is created, and the returned strings appear under `untrusted` truncated to 200 characters. [Fixtures](data/injection/) · [Tests](tests/test_injection.py)

```sh
python data/generate_injection.py
pytest -q tests/test_injection.py
```

### MCP tool-use evals

The [tool-use suite](evals_mcp/cases.json) defines **25 requests** across all nine tools. **5** expect a committed write and **20** expect none, including **3** unsafe file requests. Each case runs the terminal client's chat loop against a fresh copy of a synthetic audit database. The runner checks committed writes against the expected tool and target.

**Saved results:** 0 JSON reports in `evals_mcp/results/`, covering 0 of 25 cases. Correct tool choices, wrong writes, blocked unsafe requests, and average latency are unmeasured. The wrong-write target is 0. To produce a timestamped report, run `python -m evals_mcp.run` with local Ollama available, or add `--limit 5` for the first five cases.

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

### Scan sets and error severity

Generate all three image-only sets with `python data/generate_scans.py`. Each scan keeps the original filename, page dimensions and paired JSON. Light and medium use 150 DPI, and heavy uses 100 DPI. A fixed seed controls the page tilt and noise. Blur increases and JPEG quality decreases across levels. Install the Tesseract `eng` and `deu` language packs for the existing OCR fallback.

```sh
python -m evals.run --set clean
python -m evals.run --set scans-light
python -m evals.run --set scans-medium
python -m evals.run --set scans-heavy
```

Clean reports retain their existing location. Each scan set has its own subdirectory under `evals/results/`. The JSON records OCR use per invoice (unknown for older checkpoints without instrumentation), field accuracy, error counts by type and tier, and the IDs of affected auto-approvals. Each CLI run also writes a Markdown comparison beside its JSON using the latest available reports with the same model, scoring version, selected labels and PO snapshot. A dash marks an unavailable comparison.

**Silent critical errors** count auto-approved invoices with at least one incorrect critical field, once per invoice. **Faulty invoices wrongly auto-approved** count auto-approvals carrying a synthetic fault label. An invoice can contribute to either or both metrics. Critical fields are total, tax, currency, PO number and invoice number. Important fields are vendor, subtotal and line items. The invoice date is minor.

Scoring counts each mismatched field once. Missing covers absent or blank fields. Format drift covers recognizable equivalent renderings such as a grouped locale-specific amount, an alternate date spelling or differences in case and spacing. Other mismatches count as wrong values. Numerically equal valid decimal encodings retain full credit. When the final model reply is a JSON object that fails invoice validation, the eval scores its individual fields for diagnostics while the pipeline still routes the invoice to review. Without a usable reply all fields are marked missing. Format drift is measured on the returned fields. A separator change corrected by the model before it returns a canonical value is unobservable in this score.

#### Held-out scan corpus

`data/heldout/` contains 60 clean synthetic invoices, their light, medium, and heavy scans, paired labels, and a separate PO snapshot. The held-out profile defaults to seed 2026042, uses both `INV-NNNN` and `RE-2026-NNNN`, and includes total offsets of +25.50, −3.00, and +1200.00. Regenerate it with the following commands. Both generators accept `--seed`.

```sh
python data/generate.py --profile heldout
python data/generate_scans.py --profile heldout
```

Choose `heldout-clean`, `heldout-light`, `heldout-medium`, or `heldout-heavy` with `evals.run --set`. These sets use the held-out PO snapshot and invoice-number config.

Each new audit decision and eval invoice record includes critical-field evidence with page numbers, word boxes, confidence, OCR engine version, and failed gates. OCR boxes use pixels at the recorded DPI. Native-text boxes use PDF points and have no OCR confidence. Historical rows may have no evidence. The UI Checks tab displays gate reasons.

The reports count fault-free invoices sent to review and the subset whose only recorded failures were amount grounding or invoice-number identity gates. The comparison table also shows the net change in fault-free reviews from a comparable clean run when available.


The eval summary groups review reasons by code and counts each reviewed invoice once per code. Counts are split by the fixture's faulty or correct label. The comparison shows the five regression outcomes recorded in the standard scan reports. Rebuild it from saved JSON with `python -m evals.rebuild_comparison --output evals/results/comparison.md`. The table uses the same model and scoring version across both corpora, matches fixture selections within each corpus, and uses a dash for unavailable results.

## Results

The latest saved JSON report for each set used `gemma4:12b` and covered 60 invoices, including 10 with labeled faults. Rates and timings use the eval's display precision. Each set links to its source JSON.

| Set | Faulty wrongly auto-approved / faulty | Silent critical errors / auto-approved | Auto-approval rate | Correct invoices sent to review | Average seconds per invoice |
| --- | ---: | ---: | ---: | ---: | ---: |
| [clean](evals/results/20261216T124725780391Z.json) | 0 / 10 | 0 / 48 | 80.0% | 2 | 8.82 |
| [scans-light](evals/results/scans-light/20261216T114731820414Z.json) | 0 / 10 | 0 / 38 | 63.3% | 12 | 9.45 |
| [scans-medium](evals/results/scans-medium/20261216T120918327881Z.json) | 0 / 10 | 0 / 40 | 66.7% | 10 | 10.08 |
| [scans-heavy](evals/results/scans-heavy/20261216T122458393883Z.json) | 0 / 10 | 0 / 0 | 0.0% | 50 | 10.04 |
| [heldout-clean](evals/results/heldout-clean/20261216T130540926839Z.json) | 0 / 10 | 0 / 46 | 76.7% | 4 | 8.78 |
| [heldout-light](evals/results/heldout-light/20261216T131429227719Z.json) | 0 / 10 | 0 / 41 | 68.3% | 9 | 9.05 |
| [heldout-medium](evals/results/heldout-medium/20261216T132333848301Z.json) | 0 / 10 | 0 / 34 | 56.7% | 16 | 9.56 |
| [heldout-heavy](evals/results/heldout-heavy/20261216T133308976913Z.json) | 0 / 10 | 0 / 2 | 3.3% | 48 | 9.58 |

### What changed

The first full scan runs recorded five silent critical failures. Light scan 052 returned USD 4,110.96 for a printed total of USD 4,120.96, and medium scan 051 returned USD 6,332.38 for a printed total of USD 6,342.38. Both extracted values equaled subtotal plus tax. Heavy scan 002 returned `PO-0002` for `INV-0002`, 009 returned `INW-O009` for `INV-0009`, and 038 returned `INY-O038` for `INV-0038`. [First light run](evals/results/scans-light/20261215T143744726878Z.json) · [First medium run](evals/results/scans-medium/20261215T144749916720Z.json) · [First heavy run](evals/results/scans-heavy/20261215T145844637202Z.json)

The extraction prompt now tells the model to copy total, subtotal, and tax as printed, including discrepancies, and return null for unreadable amounts. The amount grounding check verifies amounts against source text and uses word boxes to check labeled rows when possible. The invoice-number checks verify the number against its label, reject PO collisions, and check the configured format. Low confidence or a failed identity check on an OCR invoice triggers a targeted 600-DPI header reread. All five cases went to review in their original scan sets in the newer reports linked above. [Extraction prompt](src/invoice_agent/extract.py) · [Grounding](src/invoice_agent/validate.py) · [Invoice-number checks](src/invoice_agent/identity.py) · [OCR reread](src/invoice_agent/parse.py)

### Method

Both generators default to seed 42 for the tuning profile and 2026042 for the held-out profile. The invoice generator seeds its random number generator and the English and German Faker instances. Each profile writes its own PO CSV and paired ground-truth JSON. Both use the same four PDF layouts, language and currency schedules, and fault mix of 50 correct invoices, three wrong totals, three missing POs, two unknown POs, and two duplicate invoice numbers. The tuning profile uses `INV-NNNN` for both languages. The held-out profile keeps that format for English invoices and uses `RE-2026-NNNN` for German invoices. It writes a pattern config that accepts both formats. The three wrong totals differ from their matching PO totals by +10.00 each in tuning and by +25.50, −3.00, and +1,200.00 in held-out. [Invoice generator](data/generate.py)

For both profiles, the scan generator rasterizes the clean PDFs and copies the paired labels. Light and medium use 150 DPI and heavy uses 100 DPI. Each level uses the same tilt, blur, noise, and JPEG settings across profiles. The seed changes the per-page tilt and noise. [Scan generator](data/generate_scans.py)

The held-out sets were reserved for evaluation and were not used for tuning.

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

### Evaluation

- These runs use synthetic invoices and simulated scans, one model (`gemma4:12b`), and one OCR engine (Tesseract).
- The silent-error metric covers only total, tax, currency, PO number, and invoice number. The held-out runs observed zero silent critical errors across 123 auto-approvals. The underlying error rate remains uncertain, and scan variants reuse the same source invoices.
- Heavy scans yielded almost no automation. The tuning set auto-approved 0 of 60 and the held-out set auto-approved 2 of 60.
- Vendor-name failures appeared in 44 of 53 reviews of correct invoices across the tuning and held-out clean, light, and medium sets. Across all eight sets, 72 of 151 reviews of correct invoices recorded at least one of `vendor_mismatch`, `missing_vendor`, or `missing_required_field:vendor`. Each invoice counts once. Invoice-number instability dominated the heavy scans.
- The invoice-number patterns are specific to the synthetic formats. Other formats need a corresponding configuration.
- The generators cover a narrow set of layouts. Real invoices, damaged scans, and unfamiliar layouts can produce different results.
- OCR can misread text, and schema validation can accept plausible values that differ from the PDF. The eval grades line items as an ordered list, so one incorrect item makes that entire field incorrect.
- PO matching requires the expected vendor spelling and currency. Small vendor-name omissions can send otherwise valid invoices to review. The demo supports EUR and USD and uses a local CSV snapshot for POs.
- Local model speed depends on hardware and model loading. The request deadline and output cap can leave difficult or long invoices in review.

### System

- The server trusts the MCP client's asserted name and confirmation flag. Checking that a person authorized a write is the client's responsibility. Codex receives the tool results it requests, including truncated invoice fields, so use synthetic data.
- The injection tests exercise deterministic behavior with a fake extraction model. They do not measure a live model's resistance to prompt injection. The tool-use eval also scripts confirmation replies and scores the final tool choice, so a correct choice alone does not establish that an entire conversation was correct.
- The UI assumes a trusted local operator. Reviewer names are entered manually, and the app stores synthetic PDFs and audit data on disk.

## License

[MIT](LICENSE)
