"""Tests for Phase 2 manual-adjudication scoring."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from medagentx.evaluation.phase2_adjudication import score_phase2_adjudication
from medagentx.labels.constants import DISEASE_LABELS


def _review_rows() -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for label in DISEASE_LABELS:
        is_edema = label == "Edema"
        rows.append(
            {
                "sample_id": "phase2-0001",
                "study_key": "patient1/study1",
                "label": label,
                "predicted_status": "present" if is_edema else "unmentioned",
                "weak_reference_status": "unmentioned",
                "prediction_available": True,
                "section_findings": "Mild pulmonary edema.",
                "section_impression": "",
                "adjudicated_status": "present" if is_edema else "unmentioned",
                "adjudication_outcome": "",
                "manual_evidence_quote": "Mild pulmonary edema" if is_edema else "",
                "manual_source_section": "findings" if is_edema else "none",
                "adjudication_notes": "",
                "reviewer": "Reviewer A",
            }
        )
    return rows


def _write_review(path: Path, rows: list[dict[str, object]]) -> Path:
    csv_path = path / "review.csv"
    pd.DataFrame(rows).to_csv(csv_path, index=False)
    return csv_path


def test_scores_model_and_weak_reference_against_manual_status(tmp_path: Path) -> None:
    review = _write_review(tmp_path, _review_rows())
    output = tmp_path / "output"

    summary = score_phase2_adjudication(
        adjudication_csv=review,
        output_dir=output,
        expected_reports=1,
    )

    assert summary.scoreable_label_cells == 12
    assert summary.model_correct_cells == 12
    assert summary.weak_reference_correct_cells == 11
    assert summary.model_strict_accuracy == 1.0
    assert summary.weak_reference_accuracy == 11 / 12
    scored = pd.read_csv(output / "phase2_adjudication_scored_rows.csv")
    edema = scored[scored["label"] == "Edema"].iloc[0]
    assert edema["comparison_outcome"] == "model_only_correct"


def test_rejects_incomplete_adjudication_by_default(tmp_path: Path) -> None:
    rows = _review_rows()
    rows[0]["adjudicated_status"] = ""
    rows[0]["manual_source_section"] = ""
    rows[0]["reviewer"] = ""
    review = _write_review(tmp_path, rows)

    with pytest.raises(ValueError, match="Adjudication is incomplete"):
        score_phase2_adjudication(
            adjudication_csv=review,
            output_dir=tmp_path / "output",
            expected_reports=1,
        )


def test_can_score_completed_rows_during_review(tmp_path: Path) -> None:
    rows = _review_rows()
    rows[0]["adjudicated_status"] = ""
    rows[0]["manual_source_section"] = ""
    rows[0]["reviewer"] = ""
    review = _write_review(tmp_path, rows)

    summary = score_phase2_adjudication(
        adjudication_csv=review,
        output_dir=tmp_path / "output",
        expected_reports=1,
        require_complete=False,
    )

    assert summary.completed_label_cells == 11
    assert summary.scoreable_label_cells == 11


def test_rejects_untraceable_manual_quote(tmp_path: Path) -> None:
    rows = _review_rows()
    edema = next(row for row in rows if row["label"] == "Edema")
    edema["manual_evidence_quote"] = "Pulmonary edema is absent"
    review = _write_review(tmp_path, rows)

    with pytest.raises(ValueError, match="not traceable"):
        score_phase2_adjudication(
            adjudication_csv=review,
            output_dir=tmp_path / "output",
            expected_reports=1,
        )


def test_can_score_reviewer_confirmed_untraceable_quote(tmp_path: Path) -> None:
    rows = _review_rows()
    edema = next(row for row in rows if row["label"] == "Edema")
    edema["manual_evidence_quote"] = "Pulmonary edema is absent"
    review = _write_review(tmp_path, rows)

    summary = score_phase2_adjudication(
        adjudication_csv=review,
        output_dir=tmp_path / "output",
        expected_reports=1,
        allow_untraceable_manual_evidence=True,
    )

    assert summary.scoreable_label_cells == 12
    scored = pd.read_csv(tmp_path / "output" / "phase2_adjudication_scored_rows.csv")
    edema_scored = scored[scored["label"] == "Edema"].iloc[0]
    assert bool(edema_scored["manual_evidence_traceable"]) is False


def test_accepts_documented_ambiguous_row(tmp_path: Path) -> None:
    rows = _review_rows()
    row = rows[0]
    row["adjudicated_status"] = ""
    row["adjudication_outcome"] = "ambiguous"
    row["manual_source_section"] = ""
    row["reviewer"] = "Reviewer A"
    row["adjudication_notes"] = "Report wording cannot be resolved."
    review = _write_review(tmp_path, rows)

    summary = score_phase2_adjudication(
        adjudication_csv=review,
        output_dir=tmp_path / "output",
        expected_reports=1,
    )

    assert summary.completed_label_cells == 12
    assert summary.ambiguous_label_cells == 1
    assert summary.scoreable_label_cells == 11
