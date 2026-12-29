"""Tests for label-status-only Phase 2 evaluation."""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from medagentx.evaluation.report_label_eval import (
    evaluate_phase2_label_predictions,
    parse_candidate_label_statuses,
)
from medagentx.labels.constants import DISEASE_LABELS


def _label_items(*, edema_status: str = "present") -> list[dict[str, str]]:
    return [
        {
            "label": label,
            "status": edema_status if label == "Edema" else "unmentioned",
            "certainty": "not-scored",
            "evidence_quote": "not-scored",
            "source_section": "not-scored",
        }
        for label in DISEASE_LABELS
    ]


def _write_inputs(root: Path) -> tuple[Path, Path]:
    reports = root / "reports.csv"
    references = root / "references.csv"
    pd.DataFrame(
        [
            {
                "sample_id": "phase2-0001",
                "study_key": "patient1/study1",
                "section_findings": "",
                "section_impression": "Mild pulmonary edema.",
            }
        ]
    ).to_csv(reports, index=False)
    pd.DataFrame(
        [
            {
                "sample_id": "phase2-0001",
                "study_key": "patient1/study1",
                "label": label,
                "weak_reference_status": (
                    "present" if label == "Edema" else "unmentioned"
                ),
                "reference_source": "test_reference",
            }
            for label in DISEASE_LABELS
        ]
    ).to_csv(references, index=False)
    return reports, references


def _event(candidate: object, *, line_variant: str = "a") -> dict[str, object]:
    return {
        "invocation_id": f"invocation-{line_variant}",
        "recorded_at_utc": "2026-11-14T00:00:00+00:00",
        "sample_id": "phase2-0001",
        "study_key": "patient1/study1",
        "attempt": 1,
        "prompt_kind": "initial",
        "candidate_response": json.dumps(candidate),
    }


def test_parser_accepts_bare_array_and_ignores_other_fields() -> None:
    parsed = parse_candidate_label_statuses(json.dumps(_label_items()))

    assert parsed.root_type == "array"
    assert parsed.parse_status == "complete"
    assert parsed.statuses["Edema"] == "present"
    assert set(parsed.statuses) == set(DISEASE_LABELS)


def test_parser_accepts_labels_object() -> None:
    parsed = parse_candidate_label_statuses(
        json.dumps({"labels": _label_items()})
    )

    assert parsed.root_type == "object"
    assert parsed.parse_status == "complete"


def test_parser_applies_only_case_and_whitespace_normalization() -> None:
    items = _label_items()
    items[0]["label"] = "  ATELECTASIS "
    items[0]["status"] = " UNMENTIONED "

    parsed = parse_candidate_label_statuses(json.dumps(items))

    assert parsed.statuses["Atelectasis"] == "unmentioned"
    assert parsed.parse_status == "complete"


def test_evaluator_writes_12_label_rows_and_scores_statuses(tmp_path: Path) -> None:
    reports, references = _write_inputs(tmp_path)
    raw = tmp_path / "raw.jsonl"
    raw.write_text(json.dumps(_event(_label_items())) + "\n")
    output = tmp_path / "evaluation"

    summary = evaluate_phase2_label_predictions(
        reports_csv=reports,
        weak_references_csv=references,
        raw_responses_jsonl=raw,
        output_dir=output,
    )

    assert summary.expected_label_cells == 12
    assert summary.predicted_label_cells == 12
    assert summary.correct_label_cells == 12
    assert summary.strict_accuracy == 1.0
    predictions = pd.read_csv(output / "phase2_label_predictions.csv")
    assert len(predictions) == 12
    assert predictions["is_correct"].all()
    assert set(predictions["candidate_root_type"]) == {"array"}
    manifest = json.loads(
        (output / "phase2_label_evaluation_manifest.json").read_text()
    )
    assert manifest["reference_exposed_to_model"] is False
    assert manifest["prediction_fields_evaluated"] == ["label", "status"]
    review = pd.read_csv(
        output / "phase2_label_evidence_review.csv", keep_default_na=False
    )
    edema = review[review["label"] == "Edema"].iloc[0]
    assert edema["section_impression"] == "Mild pulmonary edema."
    assert edema["adjudication_outcome"] == ""


def test_disagreement_sheet_includes_model_evidence_and_report_text(
    tmp_path: Path,
) -> None:
    reports, references = _write_inputs(tmp_path)
    raw = tmp_path / "raw.jsonl"
    items = _label_items(edema_status="absent")
    edema = next(item for item in items if item["label"] == "Edema")
    edema["evidence_quote"] = "Mild pulmonary edema"
    edema["source_section"] = "impression"
    raw.write_text(json.dumps(_event(items)) + "\n")
    output = tmp_path / "evaluation"

    evaluate_phase2_label_predictions(
        reports_csv=reports,
        weak_references_csv=references,
        raw_responses_jsonl=raw,
        output_dir=output,
    )

    disagreements = pd.read_csv(
        output / "phase2_disagreement_adjudication.csv",
        keep_default_na=False,
    )
    assert len(disagreements) == 1
    row = disagreements.iloc[0]
    assert row["label"] == "Edema"
    assert row["model_evidence_quote"] == "Mild pulmonary edema"
    assert bool(row["evidence_quote_traceable"])
    assert row["section_impression"] == "Mild pulmonary edema."
    assert row["adjudicated_status"] == ""


def test_identical_duplicate_generations_are_deduplicated(tmp_path: Path) -> None:
    reports, references = _write_inputs(tmp_path)
    raw = tmp_path / "raw.jsonl"
    events = [
        _event(_label_items(), line_variant="a"),
        _event(_label_items(), line_variant="b"),
    ]
    raw.write_text("\n".join(json.dumps(item) for item in events) + "\n")

    evaluate_phase2_label_predictions(
        reports_csv=reports,
        weak_references_csv=references,
        raw_responses_jsonl=raw,
        output_dir=tmp_path / "evaluation",
    )

    predictions = pd.read_csv(
        tmp_path / "evaluation" / "phase2_label_predictions.csv"
    )
    assert set(predictions["generation_event_count"]) == {2}
    assert set(predictions["identical_duplicate_events_deduplicated"]) == {1}


def test_conflicting_duplicate_generations_are_rejected(tmp_path: Path) -> None:
    reports, references = _write_inputs(tmp_path)
    raw = tmp_path / "raw.jsonl"
    events = [
        _event(_label_items(), line_variant="a"),
        _event(_label_items(edema_status="absent"), line_variant="b"),
    ]
    raw.write_text("\n".join(json.dumps(item) for item in events) + "\n")

    with pytest.raises(ValueError, match="Conflicting duplicate"):
        evaluate_phase2_label_predictions(
            reports_csv=reports,
            weak_references_csv=references,
            raw_responses_jsonl=raw,
            output_dir=tmp_path / "evaluation",
        )


def test_missing_label_is_counted_in_strict_accuracy(tmp_path: Path) -> None:
    reports, references = _write_inputs(tmp_path)
    raw = tmp_path / "raw.jsonl"
    items = _label_items()[:-1]
    raw.write_text(json.dumps(_event(items)) + "\n")
    output = tmp_path / "evaluation"

    summary = evaluate_phase2_label_predictions(
        reports_csv=reports,
        weak_references_csv=references,
        raw_responses_jsonl=raw,
        output_dir=output,
    )

    assert summary.predicted_label_cells == 11
    assert summary.correct_label_cells == 11
    assert summary.strict_accuracy == 11 / 12
    assert summary.conditional_accuracy == 1.0
    predictions = pd.read_csv(output / "phase2_label_predictions.csv")
    missing = predictions[predictions["label"] == DISEASE_LABELS[-1]].iloc[0]
    assert not missing["prediction_available"]
    assert missing["prediction_issue"] == "missing_label"


def test_max_reports_matches_generation_smoke_subset(tmp_path: Path) -> None:
    reports, references = _write_inputs(tmp_path)
    report_frame = pd.read_csv(reports)
    reference_frame = pd.read_csv(references)
    second_report = report_frame.iloc[0].copy()
    second_report["sample_id"] = "phase2-0002"
    second_report["study_key"] = "patient2/study1"
    pd.concat([report_frame, second_report.to_frame().T], ignore_index=True).to_csv(
        reports, index=False
    )
    second_references = reference_frame.copy()
    second_references["sample_id"] = "phase2-0002"
    second_references["study_key"] = "patient2/study1"
    pd.concat([reference_frame, second_references], ignore_index=True).to_csv(
        references, index=False
    )
    raw = tmp_path / "raw.jsonl"
    raw.write_text(json.dumps(_event(_label_items())) + "\n")

    summary = evaluate_phase2_label_predictions(
        reports_csv=reports,
        weak_references_csv=references,
        raw_responses_jsonl=raw,
        output_dir=tmp_path / "evaluation",
        max_reports=1,
    )

    assert summary.expected_reports == 1
    assert summary.expected_label_cells == 12

