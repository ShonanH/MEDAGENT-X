"""Prepare a reproducible report-only sample for MedGemma extraction tests."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

import pandas as pd

from medagentx.labels.constants import DISEASE_LABELS
from medagentx.labels.schema import snake_label
from medagentx.labels.statuses import LabelStatus
from medagentx.reasoning.report_evidence_sampling import (
    DEFAULT_STATUS_TARGETS,
    REPORT_EVIDENCE_SAMPLE_POLICY_VERSION,
    ReportSampleCandidate,
    select_stratified_report_sample,
)
from medagentx.retrieval.documents import build_study_report_table


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Create a fixed, patient-unique sample of indexed training reports for "
            "Phase 2 LLM evidence extraction."
        )
    )
    parser.add_argument("--reports-csv", type=Path, required=True)
    parser.add_argument("--study-labels-csv", type=Path, required=True)
    parser.add_argument("--index-manifest-csv", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--sample-size", type=int, default=100)
    parser.add_argument("--seed", type=int, default=42)
    return parser


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _require_columns(frame: pd.DataFrame, columns: set[str], name: str) -> None:
    missing = sorted(columns - set(frame.columns))
    if missing:
        raise ValueError(f"{name} is missing columns: {missing}")


def _candidate_statuses(row: pd.Series) -> dict[str, LabelStatus]:
    return {
        label: LabelStatus(str(row[f"status_{snake_label(label)}"]).strip().lower())
        for label in DISEASE_LABELS
    }


def _coverage_frame(
    *,
    pool: list[ReportSampleCandidate],
    sample: tuple[ReportSampleCandidate, ...],
) -> pd.DataFrame:
    rows: list[dict[str, Any]] = []
    for label in DISEASE_LABELS:
        for status in LabelStatus:
            rows.append(
                {
                    "label": label,
                    "status": status.value,
                    "target_count": DEFAULT_STATUS_TARGETS[status],
                    "pool_count": sum(
                        item.statuses[label] is status for item in pool
                    ),
                    "sample_count": sum(
                        item.statuses[label] is status for item in sample
                    ),
                }
            )
    return pd.DataFrame(rows)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.sample_size <= 0:
        raise ValueError("sample-size must be > 0")

    print(f"[Phase2Sample] loading reports from {args.reports_csv}")
    report_rows = pd.read_csv(args.reports_csv, low_memory=False)
    report_table = build_study_report_table(report_rows)

    print(f"[Phase2Sample] loading labels from {args.study_labels_csv}")
    labels = pd.read_csv(args.study_labels_csv, low_memory=False)
    required_label_columns = {"study_key", "deid_patient_id"} | {
        f"status_{snake_label(label)}" for label in DISEASE_LABELS
    }
    _require_columns(labels, required_label_columns, "study labels")
    if labels["study_key"].astype(str).duplicated().any():
        raise ValueError("study labels contain duplicate study keys")

    print(f"[Phase2Sample] loading index manifest from {args.index_manifest_csv}")
    index_manifest = pd.read_csv(args.index_manifest_csv)
    _require_columns(index_manifest, {"study_key"}, "index manifest")
    indexed_keys = set(index_manifest["study_key"].astype(str))

    merged = report_table.merge(
        labels[list(required_label_columns)],
        on=["study_key", "deid_patient_id"],
        how="inner",
        validate="one_to_one",
    )
    merged = merged[merged["study_key"].astype(str).isin(indexed_keys)].copy()
    merged = merged[merged["retrieval_document"].astype(str).str.strip().ne("")]
    merged = merged.sort_values("study_key").reset_index(drop=True)
    if len(merged) != len(indexed_keys):
        raise ValueError(
            "Indexed report pool does not match merged report/label rows; "
            f"indexed={len(indexed_keys)}, merged={len(merged)}"
        )

    candidates = [
        ReportSampleCandidate(
            study_key=str(row["study_key"]),
            deid_patient_id=str(row["deid_patient_id"]),
            statuses=_candidate_statuses(row),
        )
        for _, row in merged.iterrows()
    ]
    selected = select_stratified_report_sample(
        candidates,
        sample_size=args.sample_size,
        seed=args.seed,
        one_study_per_patient=True,
    )
    selected_keys = [item.study_key for item in selected]
    row_lookup = merged.set_index("study_key", drop=False)

    report_output_rows: list[dict[str, Any]] = []
    reference_rows: list[dict[str, Any]] = []
    for index, item in enumerate(selected, start=1):
        sample_id = f"phase2-{index:04d}"
        row = row_lookup.loc[item.study_key]
        document = str(row["retrieval_document"])
        report_output_rows.append(
            {
                "sample_id": sample_id,
                "study_key": item.study_key,
                "deid_patient_id": item.deid_patient_id,
                "section_findings": str(row["section_findings"] or ""),
                "section_impression": str(row["section_impression"] or ""),
                "retrieval_document": document,
                "document_sha256": hashlib.sha256(
                    document.encode("utf-8")
                ).hexdigest(),
            }
        )
        for label in DISEASE_LABELS:
            reference_rows.append(
                {
                    "sample_id": sample_id,
                    "study_key": item.study_key,
                    "label": label,
                    "weak_reference_status": item.statuses[label].value,
                    "reference_source": "chexpert_plus_report_label",
                }
            )

    args.output_dir.mkdir(parents=True, exist_ok=True)
    reports_path = args.output_dir / "phase2_reports.csv"
    references_path = args.output_dir / "phase2_weak_reference_labels.csv"
    coverage_path = args.output_dir / "phase2_sampling_coverage.csv"
    pd.DataFrame(report_output_rows).to_csv(reports_path, index=False)
    pd.DataFrame(reference_rows).to_csv(references_path, index=False)
    _coverage_frame(pool=candidates, sample=selected).to_csv(
        coverage_path, index=False
    )

    manifest = {
        "experiment": "phase2_report_evidence_extraction",
        "sampling_policy_version": REPORT_EVIDENCE_SAMPLE_POLICY_VERSION,
        "sample_size": len(selected),
        "unique_patient_count": len(
            {item.deid_patient_id for item in selected}
        ),
        "seed": args.seed,
        "pool_size": len(candidates),
        "label_reference_exposed_to_model": False,
        "status_targets_per_label": {
            status.value: count for status, count in DEFAULT_STATUS_TARGETS.items()
        },
        "inputs": {
            "reports_csv": str(args.reports_csv),
            "reports_csv_sha256": _sha256(args.reports_csv),
            "study_labels_csv": str(args.study_labels_csv),
            "study_labels_csv_sha256": _sha256(args.study_labels_csv),
            "index_manifest_csv": str(args.index_manifest_csv),
            "index_manifest_csv_sha256": _sha256(args.index_manifest_csv),
        },
        "outputs": {
            reports_path.name: _sha256(reports_path),
            references_path.name: _sha256(references_path),
            coverage_path.name: _sha256(coverage_path),
        },
    }
    manifest_path = args.output_dir / "phase2_sample_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")

    print(
        f"[Phase2Sample] wrote sample={len(selected)} "
        f"unique_patients={manifest['unique_patient_count']} -> {args.output_dir}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
