---
name: add-invoice-layout
description: Add a synthetic English or German invoice layout and its paired ground-truth JSON for extraction tests and evals.
---

# Add a synthetic invoice layout

1. Inspect `data/`, the fixture generator if present, and the Pydantic extraction model in `src/invoice_agent/`. Follow existing fixture paths and identifiers. Use an existing ground-truth schema if the eval harness defines one.
2. Create reproducible synthetic invoice values, including fictional businesses, an invoice number, dates, currency, and line items. Use the project's generator when available, or render the layout with ReportLab. Make the layout meaningfully distinct through field placement, table structure, or English or German labels and formatting. Keep the PDF under `data/`.
3. Write the paired ground-truth JSON from the same source values used to render the invoice, with a matching fixture ID. Follow the existing schema and naming convention. For the first fixture, use `<fixture-id>.pdf` and `<fixture-id>.json` in the same directory and align the JSON fields with the extraction schema. Keep localized dates and amounts in the PDF and represent their values in JSON as the schema expects. If the schema is unavailable, flag that validation and eval integration are pending.
4. Open the PDF to check that the fields are visible and match the JSON, including the totals and taxes shown. Validate the JSON against the schema and confirm fixture discovery if the eval harness exists. Run `pytest -q` without requiring Ollama and report the fixture paths and checks completed.
