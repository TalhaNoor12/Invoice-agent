---
name: run-evals
description: Run the invoice extraction eval harness and compare per-field accuracy and the five worst failures with the previous run in evals/results/.
---

# Run invoice evals

1. From the repository root, inspect `evals/` for the harness and its result format. If `evals.run` is missing, report that the harness has yet to be implemented.
2. Before running the harness, record the newest completed result in `evals/results/`. Use the run timestamp from the result when available and otherwise use the result file's modification time. Preserve the baseline and record its model and fixture set where available.
3. Run `python -m evals.run --model "${INVOICE_MODEL:-gemma4:12b}"` with local Ollama and the synthetic fixtures. Save the new result under `evals/results/` using the harness's output conventions. Use a distinct run path so the baseline stays available.
4. Report current and previous accuracy by field, with correct and total counts and the percentage-point change. Use the harness's scoring rules and flag changes to the fixture set or scoring that affect comparability. If this is the first run, report current accuracy and identify the missing baseline.
5. Report up to five failed invoices, ordered by the harness's failure severity. If the harness supplies no severity, rank by the number of incorrect or missing scored fields and break ties by fixture ID. For each, include its fixture ID, the mismatched fields, expected and extracted values, and any extraction error. Indicate whether the failure appeared in the previous run when the fixtures are comparable.
