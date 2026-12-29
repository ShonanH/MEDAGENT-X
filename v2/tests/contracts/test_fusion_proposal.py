from __future__ import annotations

import pytest

from medagentx.contracts.fusion_proposal import (
    FusionProposalLabelContext,
    FusionProposalValidationError,
    parse_fusion_proposal_payload,
    validate_fusion_proposal_guardrails,
)
from medagentx.contracts.report_evidence import (
    ReportEvidenceCertainty,
    ReportEvidenceExtraction,
    ReportLabelEvidence,
    ReportSection,
)
from medagentx.labels.constants import DISEASE_LABELS
from medagentx.labels.statuses import LabelStatus


def _evidence(edema: LabelStatus, pneumothorax: LabelStatus) -> ReportEvidenceExtraction:
    quotes = {
        ("Edema", LabelStatus.PRESENT): "Mild pulmonary edema.",
        ("Edema", LabelStatus.ABSENT): "No pulmonary edema.",
        ("Pneumothorax", LabelStatus.ABSENT): "No pneumothorax.",
    }
    items = []
    for label in DISEASE_LABELS:
        status = edema if label == "Edema" else pneumothorax if label == "Pneumothorax" else LabelStatus.UNMENTIONED
        quote = quotes.get((label, status), "")
        items.append(ReportLabelEvidence(label, status, ReportEvidenceCertainty.HIGH, quote, ReportSection.FINDINGS if quote else ReportSection.NONE))
    return ReportEvidenceExtraction(tuple(items))


def _contexts() -> dict[str, FusionProposalLabelContext]:
    return {
        label: FusionProposalLabelContext(label, LabelStatus.ABSENT if label == "Edema" else LabelStatus.PRESENT, .49, .5, 1 if label == "Edema" else 0, 1 if label in {"Edema", "Pneumothorax"} else 0, 0, 0 if label in {"Edema", "Pneumothorax"} else 2)
        for label in DISEASE_LABELS
    }


def _payload() -> dict[str, object]:
    proposals = []
    for label in DISEASE_LABELS:
        current = "absent" if label == "Edema" else "present"
        action, proposed, case_id, quote, section = "keep", current, "", "", "none"
        if label == "Edema": action, proposed, case_id, quote, section = "promote", "present", "positive", "Mild pulmonary edema.", "findings"
        if label == "Pneumothorax": action, proposed, case_id, quote, section = "demote", "absent", "negative", "No pneumothorax.", "findings"
        proposals.append({"label": label, "action": action, "current_status": current, "proposed_status": proposed, "confidence": "high", "evidence_case_id": case_id, "evidence_quote": quote, "source_section": section, "supporting_case_ids": [case_id] if case_id else [], "contradicting_case_ids": [], "rationale": "Evidence-grounded proposal."})
    return {"study_key": "p1/s1", "proposals": proposals}


def _validate(payload: dict[str, object]) -> None:
    validate_fusion_proposal_guardrails(parse_fusion_proposal_payload(payload), expected_study_key="p1/s1", label_contexts=_contexts(), evidence_by_case={"positive": _evidence(LabelStatus.PRESENT, LabelStatus.UNMENTIONED), "negative": _evidence(LabelStatus.ABSENT, LabelStatus.ABSENT)})


def test_validates_promote_demote_and_keep() -> None:
    _validate(_payload())


def test_rejects_missing_label() -> None:
    payload = _payload(); payload["proposals"] = payload["proposals"][:-1]  # type: ignore[index]
    with pytest.raises(FusionProposalValidationError, match="exactly once"): parse_fusion_proposal_payload(payload)


def test_rejects_modified_evidence() -> None:
    payload = _payload(); next(x for x in payload["proposals"] if x["label"] == "Edema")["evidence_quote"] = "Rewritten"  # type: ignore[index]
    with pytest.raises(FusionProposalValidationError, match="exactly match"): _validate(payload)


def test_rejects_unknown_case() -> None:
    payload = _payload(); next(x for x in payload["proposals"] if x["label"] == "Edema")["supporting_case_ids"] = ["unknown"]  # type: ignore[index]
    with pytest.raises(FusionProposalValidationError, match="unknown case"): _validate(payload)


def test_rejects_invalid_promotion_transition() -> None:
    payload = _payload(); next(x for x in payload["proposals"] if x["label"] == "Edema")["current_status"] = "present"  # type: ignore[index]
    with pytest.raises(FusionProposalValidationError, match="vision status"): _validate(payload)
