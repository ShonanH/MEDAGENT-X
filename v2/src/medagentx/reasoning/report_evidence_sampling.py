"""Deterministic stratified sampling for Phase 2 report extraction."""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Mapping, Sequence

from medagentx.labels.constants import DISEASE_LABELS
from medagentx.labels.statuses import LabelStatus


REPORT_EVIDENCE_SAMPLE_POLICY_VERSION = "report_evidence_sample_v1"


@dataclass(frozen=True)
class ReportSampleCandidate:
    """One indexed training report eligible for the Phase 2 sample."""

    study_key: str
    deid_patient_id: str
    statuses: Mapping[str, LabelStatus]

    def __post_init__(self) -> None:
        if not self.study_key.strip() or not self.deid_patient_id.strip():
            raise ValueError("Sample candidates require study and patient IDs")
        missing = sorted(set(DISEASE_LABELS) - set(self.statuses))
        unexpected = sorted(set(self.statuses) - set(DISEASE_LABELS))
        if missing or unexpected:
            raise ValueError(
                "Candidate statuses must contain exactly the disease labels; "
                f"missing={missing}, unexpected={unexpected}"
            )


DEFAULT_STATUS_TARGETS: dict[LabelStatus, int] = {
    LabelStatus.PRESENT: 5,
    LabelStatus.ABSENT: 5,
    LabelStatus.UNCERTAIN: 3,
    LabelStatus.UNMENTIONED: 2,
}


def select_stratified_report_sample(
    candidates: Sequence[ReportSampleCandidate],
    *,
    sample_size: int,
    seed: int,
    status_targets: Mapping[LabelStatus, int] | None = None,
    one_study_per_patient: bool = True,
) -> tuple[ReportSampleCandidate, ...]:
    """Greedily cover label-status targets, then deterministically fill the sample."""
    if sample_size <= 0:
        raise ValueError("sample_size must be > 0")
    if not candidates:
        raise ValueError("candidates must not be empty")
    if len({item.study_key for item in candidates}) != len(candidates):
        raise ValueError("candidates contain duplicate study keys")

    targets = dict(status_targets or DEFAULT_STATUS_TARGETS)
    if set(targets) != set(LabelStatus):
        raise ValueError("status_targets must contain every LabelStatus")
    if any(int(value) < 0 for value in targets.values()):
        raise ValueError("status targets must be non-negative")

    rng = random.Random(seed)
    tie_order = list(candidates)
    rng.shuffle(tie_order)
    tie_rank = {item.study_key: index for index, item in enumerate(tie_order)}

    deficits = {
        (label, status): int(targets[status])
        for label in DISEASE_LABELS
        for status in LabelStatus
    }
    remaining = list(candidates)
    selected: list[ReportSampleCandidate] = []
    used_patients: set[str] = set()

    while remaining and len(selected) < sample_size:
        eligible = [
            item
            for item in remaining
            if not one_study_per_patient
            or item.deid_patient_id not in used_patients
        ]
        if not eligible:
            break

        def coverage_score(item: ReportSampleCandidate) -> tuple[int, int]:
            score = sum(
                1
                for label, status in item.statuses.items()
                if deficits[(label, status)] > 0
            )
            return (score, -tie_rank[item.study_key])

        chosen = max(eligible, key=coverage_score)
        selected.append(chosen)
        used_patients.add(chosen.deid_patient_id)
        remaining = [item for item in remaining if item.study_key != chosen.study_key]
        for label, status in chosen.statuses.items():
            key = (label, status)
            deficits[key] = max(0, deficits[key] - 1)

    if len(selected) != sample_size:
        raise ValueError(
            f"Unable to select {sample_size} reports under patient constraint; "
            f"selected={len(selected)}"
        )
    return tuple(selected)
