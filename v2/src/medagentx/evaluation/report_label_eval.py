"""Label-status-only evaluation for Phase 2 report extraction outputs.

This module intentionally ignores the strict evidence contract. It measures the
separate scientific question of whether the model assigned the correct status to
each canonical label. Weak references are loaded only after generation and are
never passed to the model runner.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

import pandas as pd

from medagentx.labels.constants import DISEASE_LABELS
from medagentx.labels.statuses import LabelStatus


PHASE2_LABEL_EVAL_POLICY_VERSION = "phase2_label_status_only_v1"
LABEL_PREDICTIONS_FILENAME = "phase2_label_predictions.csv"
LABEL_EVIDENCE_REVIEW_FILENAME = "phase2_label_evidence_review.csv"
DISAGREEMENT_ADJUDICATION_FILENAME = "phase2_disagreement_adjudication.csv"
REPORT_METRICS_FILENAME = "phase2_report_label_metrics.csv"
PER_LABEL_METRICS_FILENAME = "phase2_per_label_metrics.csv"
STATUS_CONFUSION_FILENAME = "phase2_status_confusion.csv"
SUMMARY_CSV_FILENAME = "phase2_label_evaluation_summary.csv"
MANIFEST_FILENAME = "phase2_label_evaluation_manifest.json"

_VALID_STATUSES = frozenset(status.value for status in LabelStatus)
_CANONICAL_LABEL_BY_CASEFOLD = {
    label.casefold(): label for label in DISEASE_LABELS
}
_REQUIRED_REPORT_COLUMNS = frozenset(
    {"sample_id", "study_key", "section_findings", "section_impression"}
)
_REQUIRED_REFERENCE_COLUMNS = frozenset(
    {
        "sample_id",
        "study_key",
        "label",
        "weak_reference_status",
        "reference_source",
    }
)


@dataclass(frozen=True)
class CandidateLabelStatuses:
    """Tolerantly parsed label statuses from one normalized model candidate."""

    statuses: Mapping[str, str]
    issues: Mapping[str, str]
    evidence_quotes: Mapping[str, str]
    source_sections: Mapping[str, str]
    root_type: str
    parse_status: str


@dataclass(frozen=True)
class Phase2LabelEvaluationSummary:
    """Primary coverage and accuracy counts for one label-only evaluation."""

    expected_reports: int
    reports_with_generation: int
    reports_with_complete_labels: int
    expected_label_cells: int
    predicted_label_cells: int
    correct_label_cells: int
    label_coverage: float
    strict_accuracy: float
    conditional_accuracy: float | None
    output_dir: str


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _require_columns(
    frame: pd.DataFrame,
    required: frozenset[str],
    *,
    source_name: str,
) -> None:
    missing = sorted(required - set(frame.columns))
    if missing:
        raise ValueError(f"{source_name} is missing columns: {missing}")


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        raise FileNotFoundError(f"Raw response JSONL does not exist: {path}")
    rows: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"Invalid JSONL at {path}:{line_number}: {exc}"
                ) from exc
            if not isinstance(payload, dict):
                raise ValueError(
                    f"Raw response event at {path}:{line_number} is not an object"
                )
            payload = dict(payload)
            payload["_file_line_number"] = line_number
            rows.append(payload)
    return rows


def parse_candidate_label_statuses(candidate_text: str) -> CandidateLabelStatuses:
    """Extract only canonical label/status pairs from an object or bare array.

    No semantic value is repaired or inferred. Missing, duplicated, or invalid
    label statuses remain unavailable and are explicitly recorded as issues.
    """
    empty_issues = {label: "candidate_not_valid_json" for label in DISEASE_LABELS}
    try:
        payload = json.loads(str(candidate_text))
    except (json.JSONDecodeError, TypeError):
        return CandidateLabelStatuses(
            statuses={},
            issues=empty_issues,
            evidence_quotes={},
            source_sections={},
            root_type="invalid_json",
            parse_status="invalid_json",
        )

    if isinstance(payload, list):
        label_items = payload
        root_type = "array"
    elif isinstance(payload, dict) and isinstance(payload.get("labels"), list):
        label_items = payload["labels"]
        root_type = "object"
    else:
        return CandidateLabelStatuses(
            statuses={},
            issues={label: "missing_labels_array" for label in DISEASE_LABELS},
            evidence_quotes={},
            source_sections={},
            root_type="object" if isinstance(payload, dict) else "other",
            parse_status="missing_labels_array",
        )

    occurrences: dict[str, list[dict[str, Any]]] = {
        label: [] for label in DISEASE_LABELS
    }
    unexpected_item_count = 0
    for item in label_items:
        if not isinstance(item, dict):
            unexpected_item_count += 1
            continue
        raw_label = item.get("label")
        if not isinstance(raw_label, str):
            unexpected_item_count += 1
            continue
        label = _CANONICAL_LABEL_BY_CASEFOLD.get(raw_label.strip().casefold())
        if label is None:
            unexpected_item_count += 1
            continue
        occurrences[label].append(item)

    statuses: dict[str, str] = {}
    issues: dict[str, str] = {}
    evidence_quotes: dict[str, str] = {}
    source_sections: dict[str, str] = {}
    for label in DISEASE_LABELS:
        items = occurrences[label]
        if not items:
            issues[label] = "missing_label"
        elif len(items) > 1:
            issues[label] = "duplicate_label"
        else:
            item = items[0]
            raw_status = item.get("status")
            status = (
                raw_status.strip().casefold()
                if isinstance(raw_status, str)
                else raw_status
            )
            evidence_quotes[label] = (
                str(item.get("evidence_quote", "")).strip()
                if item.get("evidence_quote") is not None
                else ""
            )
            source_sections[label] = (
                str(item.get("source_section", "")).strip().casefold()
                if item.get("source_section") is not None
                else ""
            )
            if not isinstance(status, str) or status not in _VALID_STATUSES:
                issues[label] = "invalid_status"
            else:
                statuses[label] = status
                issues[label] = ""

    if len(statuses) == len(DISEASE_LABELS) and unexpected_item_count == 0:
        parse_status = "complete"
    elif statuses:
        parse_status = "partial"
    else:
        parse_status = "no_valid_label_statuses"
    if unexpected_item_count:
        parse_status = f"{parse_status}_with_{unexpected_item_count}_unexpected_items"
    return CandidateLabelStatuses(
        statuses=statuses,
        issues=issues,
        evidence_quotes=evidence_quotes,
        source_sections=source_sections,
        root_type=root_type,
        parse_status=parse_status,
    )


def _candidate_signature(candidate: CandidateLabelStatuses) -> str:
    payload = {
        "statuses": dict(candidate.statuses),
        "issues": dict(candidate.issues),
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _normalize_quote_text(value: str) -> str:
    return " ".join(str(value).split()).casefold()


def _evidence_traceability(
    *,
    evidence_quote: str,
    source_section: str,
    section_findings: str,
    section_impression: str,
) -> bool | None:
    """Check only whether a non-empty quote occurs in its declared section."""
    quote = _normalize_quote_text(evidence_quote)
    if not quote:
        return None
    sections = {
        "findings": _normalize_quote_text(section_findings),
        "impression": _normalize_quote_text(section_impression),
    }
    source = sections.get(source_section)
    return source is not None and bool(source) and quote in source


def _select_initial_generations(
    *,
    raw_events: Sequence[Mapping[str, Any]],
    expected_sample_ids: set[str],
) -> tuple[dict[str, dict[str, Any]], dict[str, int]]:
    """Select one initial event per sample and safely deduplicate exact semantics."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for raw_event in raw_events:
        sample_id = str(raw_event.get("sample_id", ""))
        attempt = raw_event.get("attempt")
        prompt_kind = str(raw_event.get("prompt_kind", ""))
        if attempt != 1 or prompt_kind != "initial":
            continue
        if sample_id not in expected_sample_ids:
            raise ValueError(
                f"Raw responses contain an unexpected initial sample_id={sample_id!r}"
            )
        event = dict(raw_event)
        candidate = parse_candidate_label_statuses(
            str(event.get("candidate_response", ""))
        )
        event["_parsed_candidate"] = candidate
        grouped.setdefault(sample_id, []).append(event)

    selected: dict[str, dict[str, Any]] = {}
    event_counts: dict[str, int] = {}
    for sample_id, events in grouped.items():
        event_counts[sample_id] = len(events)
        signatures = {
            _candidate_signature(event["_parsed_candidate"]) for event in events
        }
        if len(signatures) != 1:
            raise ValueError(
                "Conflicting duplicate initial generations for "
                f"sample_id={sample_id}; use a clean generation output directory"
            )
        selected[sample_id] = events[0]
    return selected, event_counts


def _load_and_validate_inputs(
    *,
    reports_csv: Path,
    weak_references_csv: Path,
    max_reports: int | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    reports = pd.read_csv(reports_csv, dtype=str, keep_default_na=False)
    references = pd.read_csv(weak_references_csv, dtype=str, keep_default_na=False)
    _require_columns(reports, _REQUIRED_REPORT_COLUMNS, source_name="reports CSV")
    _require_columns(
        references,
        _REQUIRED_REFERENCE_COLUMNS,
        source_name="weak references CSV",
    )
    if reports["sample_id"].duplicated().any():
        raise ValueError("Reports CSV contains duplicate sample_id values")
    if reports["study_key"].duplicated().any():
        raise ValueError("Reports CSV contains duplicate study_key values")
    if references.duplicated(["sample_id", "label"]).any():
        raise ValueError("Weak references contain duplicate sample_id/label rows")
    if not references["label"].isin(DISEASE_LABELS).all():
        unexpected = sorted(set(references["label"]) - set(DISEASE_LABELS))
        raise ValueError(f"Weak references contain unexpected labels: {unexpected}")
    if not references["weak_reference_status"].isin(_VALID_STATUSES).all():
        unexpected = sorted(
            set(references["weak_reference_status"]) - _VALID_STATUSES
        )
        raise ValueError(
            f"Weak references contain invalid status values: {unexpected}"
        )

    if max_reports is not None:
        if max_reports <= 0:
            raise ValueError("max_reports must be > 0")
        reports = reports.head(max_reports).copy()
        references = references[
            references["sample_id"].isin(set(reports["sample_id"]))
        ].copy()

    expected_pairs = pd.MultiIndex.from_product(
        [reports["sample_id"].tolist(), list(DISEASE_LABELS)],
        names=["sample_id", "label"],
    )
    actual_pairs = pd.MultiIndex.from_frame(references[["sample_id", "label"]])
    if len(references) != len(expected_pairs) or set(actual_pairs) != set(expected_pairs):
        raise ValueError(
            "Weak references must contain exactly 12 canonical labels for every report"
        )

    report_studies = reports.set_index("sample_id")["study_key"].to_dict()
    for row in references.itertuples(index=False):
        expected_study = report_studies.get(str(row.sample_id))
        if expected_study is None or str(row.study_key) != expected_study:
            raise ValueError(
                "Weak reference study_key mismatch for "
                f"sample_id={row.sample_id}"
            )
    return reports.reset_index(drop=True), references.reset_index(drop=True)


def evaluate_phase2_label_predictions(
    *,
    reports_csv: Path,
    weak_references_csv: Path,
    raw_responses_jsonl: Path,
    output_dir: Path,
    max_reports: int | None = None,
) -> Phase2LabelEvaluationSummary:
    """Evaluate label/status predictions independently of the evidence schema."""
    reports_csv = Path(reports_csv)
    weak_references_csv = Path(weak_references_csv)
    raw_responses_jsonl = Path(raw_responses_jsonl)
    output_dir = Path(output_dir)
    reports, references = _load_and_validate_inputs(
        reports_csv=reports_csv,
        weak_references_csv=weak_references_csv,
        max_reports=max_reports,
    )
    raw_events = _load_jsonl(raw_responses_jsonl)
    expected_sample_ids = set(reports["sample_id"])
    selected, event_counts = _select_initial_generations(
        raw_events=raw_events,
        expected_sample_ids=expected_sample_ids,
    )

    reference_lookup = references.set_index(["sample_id", "label"])
    prediction_rows: list[dict[str, Any]] = []
    report_rows: list[dict[str, Any]] = []
    for report in reports.itertuples(index=False):
        sample_id = str(report.sample_id)
        study_key = str(report.study_key)
        event = selected.get(sample_id)
        if event is None:
            candidate = CandidateLabelStatuses(
                statuses={},
                issues={label: "missing_generation" for label in DISEASE_LABELS},
                evidence_quotes={},
                source_sections={},
                root_type="missing",
                parse_status="missing_generation",
            )
            invocation_id = ""
            recorded_at_utc = ""
            file_line_number: int | str = ""
        else:
            candidate = event["_parsed_candidate"]
            invocation_id = str(event.get("invocation_id", ""))
            recorded_at_utc = str(event.get("recorded_at_utc", ""))
            file_line_number = int(event.get("_file_line_number", 0))

        report_correct = 0
        report_available = 0
        for label in DISEASE_LABELS:
            reference = reference_lookup.loc[(sample_id, label)]
            predicted_status = candidate.statuses.get(label, "")
            evidence_quote = candidate.evidence_quotes.get(label, "")
            source_section = candidate.source_sections.get(label, "")
            evidence_traceable = _evidence_traceability(
                evidence_quote=evidence_quote,
                source_section=source_section,
                section_findings=str(getattr(report, "section_findings", "")),
                section_impression=str(getattr(report, "section_impression", "")),
            )
            available = bool(predicted_status)
            correct = available and (
                predicted_status == str(reference["weak_reference_status"])
            )
            report_available += int(available)
            report_correct += int(correct)
            prediction_rows.append(
                {
                    "sample_id": sample_id,
                    "study_key": study_key,
                    "label": label,
                    "predicted_status": predicted_status,
                    "weak_reference_status": str(
                        reference["weak_reference_status"]
                    ),
                    "prediction_available": available,
                    "is_correct": correct,
                    "prediction_issue": candidate.issues[label],
                    "model_evidence_quote": evidence_quote,
                    "model_source_section": source_section,
                    "evidence_quote_traceable": evidence_traceable,
                    "candidate_root_type": candidate.root_type,
                    "candidate_parse_status": candidate.parse_status,
                    "generation_event_count": event_counts.get(sample_id, 0),
                    "identical_duplicate_events_deduplicated": max(
                        event_counts.get(sample_id, 0) - 1, 0
                    ),
                    "selected_invocation_id": invocation_id,
                    "selected_event_recorded_at_utc": recorded_at_utc,
                    "selected_event_file_line_number": file_line_number,
                    "reference_source": str(reference["reference_source"]),
                }
            )
        report_rows.append(
            {
                "sample_id": sample_id,
                "study_key": study_key,
                "generation_available": event is not None,
                "candidate_root_type": candidate.root_type,
                "candidate_parse_status": candidate.parse_status,
                "generation_event_count": event_counts.get(sample_id, 0),
                "available_labels": report_available,
                "correct_labels": report_correct,
                "label_coverage": report_available / len(DISEASE_LABELS),
                "strict_label_accuracy": report_correct / len(DISEASE_LABELS),
                "conditional_label_accuracy": (
                    report_correct / report_available if report_available else None
                ),
            }
        )

    predictions = pd.DataFrame(prediction_rows)
    report_metrics = pd.DataFrame(report_rows)
    expected_cells = len(predictions)
    predicted_cells = int(predictions["prediction_available"].sum())
    correct_cells = int(predictions["is_correct"].sum())
    summary = Phase2LabelEvaluationSummary(
        expected_reports=len(reports),
        reports_with_generation=int(report_metrics["generation_available"].sum()),
        reports_with_complete_labels=int(
            report_metrics["available_labels"].eq(len(DISEASE_LABELS)).sum()
        ),
        expected_label_cells=expected_cells,
        predicted_label_cells=predicted_cells,
        correct_label_cells=correct_cells,
        label_coverage=predicted_cells / expected_cells if expected_cells else 0.0,
        strict_accuracy=correct_cells / expected_cells if expected_cells else 0.0,
        conditional_accuracy=(
            correct_cells / predicted_cells if predicted_cells else None
        ),
        output_dir=str(output_dir),
    )

    per_label_rows: list[dict[str, Any]] = []
    for label in DISEASE_LABELS:
        subset = predictions[predictions["label"] == label]
        available = int(subset["prediction_available"].sum())
        correct = int(subset["is_correct"].sum())
        total = len(subset)
        per_label_rows.append(
            {
                "label": label,
                "expected_cells": total,
                "predicted_cells": available,
                "missing_or_invalid_cells": total - available,
                "correct_cells": correct,
                "label_coverage": available / total if total else 0.0,
                "strict_accuracy": correct / total if total else 0.0,
                "conditional_accuracy": correct / available if available else None,
            }
        )
    per_label = pd.DataFrame(per_label_rows)

    confusion_source = predictions.copy()
    confusion_source["evaluated_predicted_status"] = confusion_source[
        "predicted_status"
    ].where(confusion_source["prediction_available"], "__missing_or_invalid__")
    confusion = (
        confusion_source.groupby(
            ["label", "weak_reference_status", "evaluated_predicted_status"],
            dropna=False,
        )
        .size()
        .reset_index(name="count")
        .sort_values(
            ["label", "weak_reference_status", "evaluated_predicted_status"]
        )
    )

    output_dir.mkdir(parents=True, exist_ok=True)
    if any(output_dir.iterdir()):
        raise ValueError(
            f"Label evaluation output directory is not empty: {output_dir}"
        )
    predictions.to_csv(output_dir / LABEL_PREDICTIONS_FILENAME, index=False)
    reports_for_review = reports[
        ["sample_id", "section_findings", "section_impression"]
    ].copy()
    evidence_review = predictions.merge(
        reports_for_review,
        on="sample_id",
        how="left",
        validate="many_to_one",
    )
    evidence_review["adjudicated_status"] = ""
    evidence_review["adjudication_outcome"] = ""
    evidence_review["manual_evidence_quote"] = ""
    evidence_review["manual_source_section"] = ""
    evidence_review["adjudication_notes"] = ""
    evidence_review["reviewer"] = ""
    evidence_review.to_csv(
        output_dir / LABEL_EVIDENCE_REVIEW_FILENAME, index=False
    )
    disagreements = evidence_review[~evidence_review["is_correct"]].copy()
    disagreements.to_csv(
        output_dir / DISAGREEMENT_ADJUDICATION_FILENAME, index=False
    )
    report_metrics.to_csv(output_dir / REPORT_METRICS_FILENAME, index=False)
    per_label.to_csv(output_dir / PER_LABEL_METRICS_FILENAME, index=False)
    confusion.to_csv(output_dir / STATUS_CONFUSION_FILENAME, index=False)
    pd.DataFrame([summary.__dict__]).to_csv(
        output_dir / SUMMARY_CSV_FILENAME, index=False
    )

    manifest: dict[str, Any] = {
        "policy_version": PHASE2_LABEL_EVAL_POLICY_VERSION,
        "created_at_utc": _utc_now(),
        "scientific_question": "Did the LLM assign the correct label status?",
        "prediction_fields_evaluated": ["label", "status"],
        "mechanical_normalization": (
            "leading/trailing whitespace removed and case normalized for exact "
            "canonical label/status matching; no status synonym mapping"
        ),
        "strict_evidence_fields_not_scored": [
            "certainty",
            "evidence_quote",
            "source_section",
            "root_object_wrapper",
        ],
        "manual_adjudication_outcomes": [
            "llm_supported",
            "weak_label_supported",
            "both_unsupported",
            "ambiguous",
        ],
        "adjudication_policy": (
            "Author review only; not radiologist gold. Model evidence and full "
            "Findings/Impression are displayed without affecting agreement scores."
        ),
        "reference_exposed_to_model": False,
        "generation_selection_policy": (
            "initial_attempt_only; identical semantic duplicates deduplicated; "
            "conflicting duplicates rejected"
        ),
        "max_reports": max_reports,
        "inputs": {
            "reports_csv": str(reports_csv),
            "reports_csv_sha256": _sha256_file(reports_csv),
            "weak_references_csv": str(weak_references_csv),
            "weak_references_csv_sha256": _sha256_file(weak_references_csv),
            "raw_responses_jsonl": str(raw_responses_jsonl),
            "raw_responses_jsonl_sha256": _sha256_file(raw_responses_jsonl),
        },
        "summary": summary.__dict__,
        "outputs": {},
    }
    for filename in (
        LABEL_PREDICTIONS_FILENAME,
        LABEL_EVIDENCE_REVIEW_FILENAME,
        DISAGREEMENT_ADJUDICATION_FILENAME,
        REPORT_METRICS_FILENAME,
        PER_LABEL_METRICS_FILENAME,
        STATUS_CONFUSION_FILENAME,
        SUMMARY_CSV_FILENAME,
    ):
        manifest["outputs"][filename] = {
            "sha256": _sha256_file(output_dir / filename)
        }
    (output_dir / MANIFEST_FILENAME).write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return summary

