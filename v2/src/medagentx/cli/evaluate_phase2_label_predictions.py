"""Evaluate Phase 2 model generations using only label/status correctness."""

from __future__ import annotations

import argparse
from pathlib import Path

from medagentx.evaluation.report_label_eval import (
    evaluate_phase2_label_predictions,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Score Phase 2 label/status predictions against held-out weak report "
            "references without applying the strict evidence JSON contract."
        )
    )
    parser.add_argument("--reports-csv", type=Path, required=True)
    parser.add_argument("--weak-references-csv", type=Path, required=True)
    parser.add_argument("--raw-responses-jsonl", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument(
        "--max-reports",
        type=int,
        default=None,
        help="Evaluate only the first N reports, matching a generation smoke run.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    print(f"[Phase2LabelEval] reports={args.reports_csv}")
    print(f"[Phase2LabelEval] raw responses={args.raw_responses_jsonl}")
    summary = evaluate_phase2_label_predictions(
        reports_csv=args.reports_csv,
        weak_references_csv=args.weak_references_csv,
        raw_responses_jsonl=args.raw_responses_jsonl,
        output_dir=args.output_dir,
        max_reports=args.max_reports,
    )
    conditional = (
        f"{summary.conditional_accuracy:.4f}"
        if summary.conditional_accuracy is not None
        else "n/a"
    )
    print(
        "[Phase2LabelEval] "
        f"reports={summary.expected_reports} "
        f"complete={summary.reports_with_complete_labels} "
        f"cells={summary.predicted_label_cells}/{summary.expected_label_cells} "
        f"coverage={summary.label_coverage:.4f} "
        f"strict_accuracy={summary.strict_accuracy:.4f} "
        f"conditional_accuracy={conditional}"
    )
    print(f"[Phase2LabelEval] wrote outputs -> {summary.output_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

