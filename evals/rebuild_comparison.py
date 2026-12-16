"""Rebuild the comparison from saved eval JSON reports."""

import argparse
from pathlib import Path

from evals.set_comparison import DATASETS, comparison_table, saved_reports

DEFAULT_ROOT = Path(__file__).resolve().parent / "results"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results-dir", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--model", help="Select a model instead of using the most recent run")
    parser.add_argument("--output", type=Path, help="Write Markdown to this path instead of stdout")
    args = parser.parse_args()
    reports = [report for dataset in DATASETS for report in saved_reports(args.results_dir, dataset)
               if args.model is None or report["model"] == args.model]
    if not reports:
        parser.error("No matching saved eval reports")
    current = max(reports, key=lambda report: report["timestamp"])
    current = {"set": "clean", **current}
    table = comparison_table(current, args.results_dir)
    if args.output is None:
        print(table)
    else:
        args.output.write_text(table + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
