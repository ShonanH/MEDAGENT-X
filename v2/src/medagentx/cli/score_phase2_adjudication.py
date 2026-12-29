"""Score completed Phase 2 manual report-label adjudications."""

from __future__ import annotations

import argparse
from pathlib import Path

from medagentx.evaluation.phase2_adjudication import score_phase2_adjudication


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Validate and score the Phase 2 evidence-review CSV against manual "
            "adjudications."
        )
    )
    parser.add_argument("--adjudication-csv", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--expected-reports", type=int, default=100)
    parser.add_argument(
        "--allow-incomplete",
        action="store_true",
        help="Score completed rows while adjudication is still in progress.",
    )
    parser.add_argument(
        "--allow-untraceable-manual-evidence",
        action="store_true",
        help=(
            "Accept reviewer-confirmed evidence that is not an exact substring "
            "of the selected report section; it remains marked untraceable."
        ),
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    summary = score_phase2_adjudication(
        adjudication_csv=args.adjudication_csv,
        output_dir=args.output_dir,
        expected_reports=args.expected_reports,
        require_complete=not args.allow_incomplete,
        allow_untraceable_manual_evidence=(
            args.allow_untraceable_manual_evidence
        ),
    )
    print(
        "[Phase2Adjudication] "
        f"completed={summary.completed_label_cells}/"
        f"{summary.expected_label_cells} "
        f"scoreable={summary.scoreable_label_cells} "
        f"model_strict_accuracy={summary.model_strict_accuracy} "
        f"model_conditional_accuracy={summary.model_conditional_accuracy} "
        f"weak_reference_accuracy={summary.weak_reference_accuracy}"
    )
    print(f"[Phase2Adjudication] wrote outputs -> {summary.output_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
