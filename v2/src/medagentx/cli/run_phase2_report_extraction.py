"""Run Phase 2 report-only evidence extraction with an injectable LLM backend."""

from __future__ import annotations

import argparse
from pathlib import Path

from medagentx.llm.report_evidence_runner import (
    MockUnmentionedReportEvidenceBackend,
    run_report_evidence_extraction,
)


DEFAULT_MEDGEMMA_MODEL_ID = "google/medgemma-1.5-4b-it"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Run the auditable Phase 2 report evidence extractor. The mock backend "
            "validates CPU plumbing only and is not an experiment."
        )
    )
    parser.add_argument("--reports-csv", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument(
        "--backend",
        choices=("mock-unmentioned", "medgemma-transformers"),
        default="mock-unmentioned",
    )
    parser.add_argument("--model-id", default=DEFAULT_MEDGEMMA_MODEL_ID)
    parser.add_argument(
        "--model-revision",
        default=None,
        help="Optional Hugging Face commit hash for a frozen model revision.",
    )
    parser.add_argument("--device", default="cuda")
    parser.add_argument("--dtype", choices=("bfloat16", "float16"), default="bfloat16")
    parser.add_argument(
        "--attention-implementation",
        choices=("eager", "sdpa"),
        default="eager",
        help=(
            "Attention backend. Eager is the locked Phase 2 default; the MedGemma "
            "runtime still requires torch>=2.6."
        ),
    )
    parser.add_argument("--max-new-tokens", type=int, default=3072)
    parser.add_argument("--model-cache-dir", type=Path, default=None)
    parser.add_argument("--max-attempts", type=int, default=2)
    parser.add_argument("--max-reports", type=int, default=None)
    parser.add_argument("--progress-every", type=int, default=10)
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Skip validated successes and retry reports without a success record.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.backend == "mock-unmentioned":
        backend = MockUnmentionedReportEvidenceBackend()
    elif args.backend == "medgemma-transformers":
        from medagentx.llm.medgemma import (
            TransformersMedGemmaReportEvidenceBackend,
        )

        backend = TransformersMedGemmaReportEvidenceBackend(
            model_id=args.model_id,
            revision=args.model_revision,
            device=args.device,
            dtype=args.dtype,
            attention_implementation=args.attention_implementation,
            max_new_tokens=args.max_new_tokens,
            cache_dir=args.model_cache_dir,
        )
    else:  # argparse prevents this; retained as a defensive boundary.
        raise ValueError(f"Unsupported Phase 2 backend: {args.backend}")

    print(
        f"[Phase2Extract] backend={backend.backend_name} model={backend.model_id} "
        f"reports={args.reports_csv}"
    )
    summary = run_report_evidence_extraction(
        reports_csv=args.reports_csv,
        output_dir=args.output_dir,
        backend=backend,
        max_attempts=args.max_attempts,
        resume=args.resume,
        max_reports=args.max_reports,
        progress_every=args.progress_every,
    )
    print(
        f"[Phase2Extract] complete attempted={summary.attempted_reports} "
        f"succeeded={summary.succeeded_reports} failed={summary.failed_reports} "
        f"skipped={summary.skipped_completed_reports} -> {summary.output_dir}"
    )
    return 0 if summary.failed_reports == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
