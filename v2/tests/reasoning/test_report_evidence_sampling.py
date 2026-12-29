"""Tests for deterministic Phase 2 report sampling."""

from __future__ import annotations

from medagentx.labels.constants import DISEASE_LABELS
from medagentx.labels.statuses import LabelStatus
from medagentx.reasoning.report_evidence_sampling import (
    ReportSampleCandidate,
    select_stratified_report_sample,
)


def _candidate(index: int, status: LabelStatus) -> ReportSampleCandidate:
    return ReportSampleCandidate(
        study_key=f"study-{index}",
        deid_patient_id=f"patient-{index}",
        statuses={label: status for label in DISEASE_LABELS},
    )


def test_sample_is_deterministic_and_patient_unique() -> None:
    candidates = [
        _candidate(index, list(LabelStatus)[index % len(LabelStatus)])
        for index in range(20)
    ]
    first = select_stratified_report_sample(
        candidates, sample_size=8, seed=42
    )
    second = select_stratified_report_sample(
        candidates, sample_size=8, seed=42
    )
    assert [item.study_key for item in first] == [item.study_key for item in second]
    assert len({item.deid_patient_id for item in first}) == 8


def test_patient_constraint_rejects_impossible_sample() -> None:
    statuses = {label: LabelStatus.UNMENTIONED for label in DISEASE_LABELS}
    candidates = [
        ReportSampleCandidate(
            study_key=f"study-{index}",
            deid_patient_id="same-patient",
            statuses=statuses,
        )
        for index in range(3)
    ]
    try:
        select_stratified_report_sample(candidates, sample_size=2, seed=42)
    except ValueError as exc:
        assert "patient constraint" in str(exc)
    else:
        raise AssertionError("Expected impossible patient-unique sample to fail")
