"""Score Phase 2 predictions against manually adjudicated report labels."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd

from medagentx.labels.constants import DISEASE_LABELS
from medagentx.labels.statuses import LabelStatus


POLICY_VERSION = "phase2_manual_adjudication_v1"
SCORED_ROWS_FILENAME = "phase2_adjudication_scored_rows.csv"
SUMMARY_FILENAME = "phase2_adjudication_summary.csv"
PER_LABEL_FILENAME = "phase2_adjudication_per_label.csv"
CONFUSION_FILENAME = "phase2_adjudication_status_confusion.csv"
MANIFEST_FILENAME = "phase2_adjudication_manifest.json"

_VALID_STATUSES = frozenset(status.value for status in LabelStatus)
_REQUIRED_COLUMNS = frozenset(
    {
        "sample_id",
        "study_key",
        "label",
        "predicted_status",
        "weak_reference_status",
        "prediction_available",
        "section_findings",
        "section_impression",
        "adjudicated_status",
        "adjudication_outcome",
        "manual_evidence_quote",
        "manual_source_section",
        "adjudication_notes",
        "reviewer",
    }
)


@dataclass(frozen=True)
class Phase2AdjudicationSummary:
    expected_reports: int
    expected_label_cells: int
    completed_label_cells: int
    ambiguous_label_cells: int
    scoreable_label_cells: int
    adjudication_coverage: float
    model_available_cells: int
    model_correct_cells: int
    model_strict_accuracy: float | None
    model_conditional_accuracy: float | None
    weak_reference_correct_cells: int
    weak_reference_accuracy: float | None
    model_exact_match_reports: int
    weak_reference_exact_match_reports: int
    output_dir: str


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _normalized(value: Any) -> str:
    return str(value or "").strip().casefold()


def _normalized_text(value: Any) -> str:
    return " ".join(str(value or "").split()).casefold()


def _parse_bool(value: Any) -> bool:
    normalized = _normalized(value)
    if normalized in {"true", "1", "yes"}:
        return True
    if normalized in {"false", "0", "no", ""}:
        return False
    raise ValueError(f"Invalid boolean value: {value!r}")


def _validate_structure(frame: pd.DataFrame, *, expected_reports: int) -> None:
    missing = sorted(_REQUIRED_COLUMNS - set(frame.columns))
    if missing:
        raise ValueError(f"Adjudication CSV is missing columns: {missing}")
    if frame.duplicated(["sample_id", "label"]).any():
        raise ValueError("Adjudication CSV contains duplicate sample_id/label rows")
    if frame["sample_id"].nunique() != expected_reports:
        raise ValueError(
            f"Expected {expected_reports} reports, found {frame['sample_id'].nunique()}"
        )
    canonical = set(DISEASE_LABELS)
    for sample_id, group in frame.groupby("sample_id", sort=False):
        labels = set(group["label"])
        if len(group) != len(DISEASE_LABELS) or labels != canonical:
            raise ValueError(
                f"{sample_id} must contain exactly the 12 canonical labels"
            )
    invalid_weak = sorted(set(frame["weak_reference_status"]) - _VALID_STATUSES)
    if invalid_weak:
        raise ValueError(f"Invalid weak-reference statuses: {invalid_weak}")


def _validate_manual_row(
    row: pd.Series,
    *,
    allow_untraceable_manual_evidence: bool = False,
) -> tuple[str, bool, bool | None]:
    status = _normalized(row["adjudicated_status"])
    outcome = _normalized(row["adjudication_outcome"])
    reviewer = str(row["reviewer"]).strip()
    notes = str(row["adjudication_notes"]).strip()
    quote = str(row["manual_evidence_quote"]).strip()
    source = _normalized(row["manual_source_section"])

    if outcome == "ambiguous":
        if status:
            raise ValueError("Ambiguous rows must leave adjudicated_status blank")
        if not reviewer or not notes:
            raise ValueError("Ambiguous rows require reviewer and adjudication_notes")
        return "", True, None

    if not status:
        manual_values = (quote, source, notes, reviewer, outcome)
        if any(manual_values):
            raise ValueError(
                "Incomplete rows must leave all manual adjudication fields blank"
            )
        return "", False, None
    if status not in _VALID_STATUSES:
        raise ValueError(f"Invalid adjudicated_status={status!r}")
    if not reviewer:
        raise ValueError("Completed adjudications require reviewer")

    if status == LabelStatus.UNMENTIONED.value:
        if quote or source != "none":
            raise ValueError(
                "Unmentioned adjudications require an empty quote and source 'none'"
            )
        return status, False, None

    if not quote:
        raise ValueError(
            "Present, absent, and uncertain adjudications require a quote"
        )
    if source not in {"findings", "impression"}:
        if allow_untraceable_manual_evidence:
            return status, False, False
        raise ValueError(
            "Present, absent, and uncertain adjudications require a findings "
            "or impression source section"
        )
    section = row[
        "section_findings" if source == "findings" else "section_impression"
    ]
    traceable = _normalized_text(quote) in _normalized_text(section)
    if not traceable:
        if allow_untraceable_manual_evidence:
            return status, False, False
        raise ValueError("Manual evidence quote is not traceable to its source section")
    return status, False, True


def score_phase2_adjudication(
    *,
    adjudication_csv: Path,
    output_dir: Path,
    expected_reports: int = 100,
    require_complete: bool = True,
    allow_untraceable_manual_evidence: bool = False,
) -> Phase2AdjudicationSummary:
    """Validate and score a manually completed Phase 2 evidence-review CSV."""
    adjudication_csv = Path(adjudication_csv)
    output_dir = Path(output_dir)
    frame = pd.read_csv(adjudication_csv, dtype=str, keep_default_na=False)
    _validate_structure(frame, expected_reports=expected_reports)

    statuses: list[str] = []
    ambiguous: list[bool] = []
    traceable: list[bool | None] = []
    validation_errors: list[str] = []
    for index, row in frame.iterrows():
        try:
            status, is_ambiguous, is_traceable = _validate_manual_row(
                row,
                allow_untraceable_manual_evidence=(
                    allow_untraceable_manual_evidence
                ),
            )
        except ValueError as exc:
            validation_errors.append(
                f"row {index + 2} ({row['sample_id']}, {row['label']}): {exc}"
            )
            status, is_ambiguous, is_traceable = "", False, None
        statuses.append(status)
        ambiguous.append(is_ambiguous)
        traceable.append(is_traceable)
    if validation_errors:
        preview = "; ".join(validation_errors[:10])
        raise ValueError(f"Invalid adjudication rows: {preview}")

    scored = frame.copy()
    scored["adjudicated_status_normalized"] = statuses
    scored["is_ambiguous"] = ambiguous
    scored["manual_evidence_traceable"] = traceable
    scored["adjudication_completed"] = (
        scored["adjudicated_status_normalized"].ne("") | scored["is_ambiguous"]
    )
    incomplete = scored[~scored["adjudication_completed"]]
    if require_complete and not incomplete.empty:
        raise ValueError(
            f"Adjudication is incomplete: {len(incomplete)} of {len(scored)} rows "
            "remain unfinished"
        )

    scored["prediction_available_normalized"] = scored[
        "prediction_available"
    ].map(_parse_bool)
    scored["predicted_status_normalized"] = scored["predicted_status"].map(
        _normalized
    )
    scored["weak_reference_status_normalized"] = scored[
        "weak_reference_status"
    ].map(_normalized)
    model_status_valid = scored["predicted_status_normalized"].isin(_VALID_STATUSES)
    scored["model_available_for_scoring"] = (
        scored["prediction_available_normalized"] & model_status_valid
    )
    scoreable = scored["adjudicated_status_normalized"].isin(_VALID_STATUSES)
    scored["scoreable"] = scoreable
    scored["model_correct"] = (
        scoreable
        & scored["model_available_for_scoring"]
        & scored["predicted_status_normalized"].eq(
            scored["adjudicated_status_normalized"]
        )
    )
    scored["weak_reference_correct"] = scoreable & scored[
        "weak_reference_status_normalized"
    ].eq(scored["adjudicated_status_normalized"])

    def comparison_outcome(row: pd.Series) -> str:
        if bool(row["is_ambiguous"]):
            return "ambiguous"
        if not bool(row["scoreable"]):
            return "incomplete"
        model_correct = bool(row["model_correct"])
        weak_correct = bool(row["weak_reference_correct"])
        if model_correct and weak_correct:
            return "both_correct"
        if model_correct:
            return "model_only_correct"
        if weak_correct:
            return "weak_only_correct"
        return "neither_correct"

    scored["comparison_outcome"] = scored.apply(comparison_outcome, axis=1)

    scoreable_rows = scored[scored["scoreable"]]
    model_available = scoreable_rows["model_available_for_scoring"]
    model_correct = int(scoreable_rows["model_correct"].sum())
    weak_correct = int(scoreable_rows["weak_reference_correct"].sum())
    scoreable_count = len(scoreable_rows)
    model_available_count = int(model_available.sum())

    report_scores = scoreable_rows.groupby("sample_id", sort=False).agg(
        scoreable_labels=("label", "size"),
        model_correct_labels=("model_correct", "sum"),
        weak_correct_labels=("weak_reference_correct", "sum"),
    )
    complete_reports = report_scores[
        report_scores["scoreable_labels"].eq(len(DISEASE_LABELS))
    ]

    summary = Phase2AdjudicationSummary(
        expected_reports=expected_reports,
        expected_label_cells=len(scored),
        completed_label_cells=int(scored["adjudication_completed"].sum()),
        ambiguous_label_cells=int(scored["is_ambiguous"].sum()),
        scoreable_label_cells=scoreable_count,
        adjudication_coverage=float(scored["adjudication_completed"].mean()),
        model_available_cells=model_available_count,
        model_correct_cells=model_correct,
        model_strict_accuracy=(
            model_correct / scoreable_count if scoreable_count else None
        ),
        model_conditional_accuracy=(
            model_correct / model_available_count
            if model_available_count
            else None
        ),
        weak_reference_correct_cells=weak_correct,
        weak_reference_accuracy=(
            weak_correct / scoreable_count if scoreable_count else None
        ),
        model_exact_match_reports=int(
            complete_reports["model_correct_labels"].eq(len(DISEASE_LABELS)).sum()
        ),
        weak_reference_exact_match_reports=int(
            complete_reports["weak_correct_labels"].eq(len(DISEASE_LABELS)).sum()
        ),
        output_dir=str(output_dir),
    )

    per_label_rows: list[dict[str, Any]] = []
    for label in DISEASE_LABELS:
        subset = scoreable_rows[scoreable_rows["label"].eq(label)]
        available = int(subset["model_available_for_scoring"].sum())
        correct = int(subset["model_correct"].sum())
        weak_label_correct = int(subset["weak_reference_correct"].sum())
        total = len(subset)
        per_label_rows.append(
            {
                "label": label,
                "scoreable_cells": total,
                "model_available_cells": available,
                "model_correct_cells": correct,
                "model_strict_accuracy": correct / total if total else None,
                "model_conditional_accuracy": (
                    correct / available if available else None
                ),
                "weak_reference_correct_cells": weak_label_correct,
                "weak_reference_accuracy": (
                    weak_label_correct / total if total else None
                ),
            }
        )
    per_label = pd.DataFrame(per_label_rows)

    confusion_frames: list[pd.DataFrame] = []
    for source, column in (
        ("model", "predicted_status_normalized"),
        ("weak_reference", "weak_reference_status_normalized"),
    ):
        subset = scoreable_rows.copy()
        if source == "model":
            subset[column] = subset[column].where(
                subset["model_available_for_scoring"], "__missing_or_invalid__"
            )
        confusion = (
            subset.groupby(
                ["label", "adjudicated_status_normalized", column],
                dropna=False,
            )
            .size()
            .reset_index(name="count")
            .rename(
                columns={
                    "adjudicated_status_normalized": "adjudicated_status",
                    column: "evaluated_status",
                }
            )
        )
        confusion.insert(0, "source", source)
        confusion_frames.append(confusion)
    confusion = pd.concat(confusion_frames, ignore_index=True)

    output_dir.mkdir(parents=True, exist_ok=True)
    if any(output_dir.iterdir()):
        raise ValueError(f"Output directory is not empty: {output_dir}")
    scored.to_csv(output_dir / SCORED_ROWS_FILENAME, index=False)
    pd.DataFrame([asdict(summary)]).to_csv(output_dir / SUMMARY_FILENAME, index=False)
    per_label.to_csv(output_dir / PER_LABEL_FILENAME, index=False)
    confusion.to_csv(output_dir / CONFUSION_FILENAME, index=False)

    manifest = {
        "policy_version": POLICY_VERSION,
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "require_complete": require_complete,
        "allow_untraceable_manual_evidence": (
            allow_untraceable_manual_evidence
        ),
        "expected_reports": expected_reports,
        "input": {
            "adjudication_csv": str(adjudication_csv),
            "sha256": _sha256(adjudication_csv),
        },
        "summary": asdict(summary),
        "outputs": {},
    }
    for filename in (
        SCORED_ROWS_FILENAME,
        SUMMARY_FILENAME,
        PER_LABEL_FILENAME,
        CONFUSION_FILENAME,
    ):
        manifest["outputs"][filename] = {"sha256": _sha256(output_dir / filename)}
    (output_dir / MANIFEST_FILENAME).write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return summary
