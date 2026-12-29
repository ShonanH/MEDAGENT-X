"""Tests for the Phase 2 report-evidence extraction contract and prompt."""

from __future__ import annotations

import json

import pytest

from medagentx.contracts.report_evidence import (
    ReportEvidenceValidationError,
    parse_report_evidence_payload,
    validate_evidence_semantics,
    validate_evidence_quotes,
)
from medagentx.labels.constants import DISEASE_LABELS
from medagentx.reasoning.report_evidence_extraction import (
    REPORT_EVIDENCE_PROMPT_VERSION,
    report_evidence_repair_user_prompt,
    report_evidence_system_prompt,
    report_evidence_user_prompt,
)


def _payload() -> dict[str, object]:
    labels = []
    for label in DISEASE_LABELS:
        if label == "Pleural Effusion":
            labels.append(
                {
                    "label": label,
                    "status": "present",
                    "certainty": "high",
                    "evidence_quote": "Small left pleural effusion.",
                    "source_section": "impression",
                }
            )
        else:
            labels.append(
                {
                    "label": label,
                    "status": "unmentioned",
                    "certainty": "high",
                    "evidence_quote": "",
                    "source_section": "none",
                }
            )
    return {"labels": labels}


def test_valid_payload_contains_every_label_in_canonical_order() -> None:
    result = parse_report_evidence_payload(_payload())
    assert tuple(item.label for item in result.labels) == DISEASE_LABELS
    assert result.label_map()["Pleural Effusion"].status.value == "present"


def test_missing_or_duplicate_label_is_rejected() -> None:
    payload = _payload()
    labels = list(payload["labels"])
    labels[-1] = labels[0]
    payload["labels"] = labels
    with pytest.raises(ReportEvidenceValidationError):
        parse_report_evidence_payload(payload)


def test_unmentioned_label_cannot_claim_evidence() -> None:
    payload = _payload()
    payload["labels"][0]["evidence_quote"] = "No atelectasis."
    with pytest.raises(ReportEvidenceValidationError):
        parse_report_evidence_payload(payload)


def test_quote_validator_checks_declared_section() -> None:
    result = parse_report_evidence_payload(_payload())
    assert not validate_evidence_quotes(
        result,
        section_findings="Lungs are clear.",
        section_impression="Small left pleural effusion.",
    )
    issues = validate_evidence_quotes(
        result,
        section_findings="Small left pleural effusion.",
        section_impression="No acute finding.",
    )
    assert len(issues) == 1
    assert issues[0].label == "Pleural Effusion"


def test_explicit_hedge_cannot_be_classified_as_present() -> None:
    payload = _payload()
    item = next(row for row in payload["labels"] if row["label"] == "Pleural Effusion")
    item["evidence_quote"] = "Probable small left pleural effusion."
    result = parse_report_evidence_payload(payload)
    issues = validate_evidence_semantics(result)
    assert [(issue.label, issue.reason) for issue in issues] == [
        ("Pleural Effusion", "hedged_evidence_must_be_uncertain")
    ]


def test_hedge_for_later_finding_does_not_change_lung_opacity() -> None:
    payload = _payload()
    item = next(row for row in payload["labels"] if row["label"] == "Lung Opacity")
    item.update(
        {
            "status": "present",
            "certainty": "high",
            "evidence_quote": (
                "PATCHY OPACIFICATION IN THE LEFT MID ZONE. THIS LIKELY REFLECTS "
                "FIBROTIC CHANGE, WITH POSSIBLE CONSOLIDATION."
            ),
            "source_section": "impression",
        }
    )
    result = parse_report_evidence_payload(payload)
    assert not validate_evidence_semantics(result)


def test_disjunctive_findings_must_be_uncertain() -> None:
    payload = _payload()
    for label in ("Atelectasis", "Consolidation"):
        item = next(row for row in payload["labels"] if row["label"] == label)
        item.update(
            {
                "status": "present",
                "certainty": "high",
                "evidence_quote": "Increasing consolidation or atelectasis.",
                "source_section": "impression",
            }
        )
    issues = validate_evidence_semantics(parse_report_evidence_payload(payload))
    assert {issue.label for issue in issues} == {"Atelectasis", "Consolidation"}


def test_shared_negation_with_or_remains_absent() -> None:
    payload = _payload()
    for label in ("Atelectasis", "Consolidation"):
        item = next(row for row in payload["labels"] if row["label"] == label)
        item.update(
            {
                "status": "absent",
                "certainty": "high",
                "evidence_quote": "No consolidation or atelectasis.",
                "source_section": "impression",
            }
        )
    assert not validate_evidence_semantics(parse_report_evidence_payload(payload))


def test_user_prompt_contains_no_prediction_or_reference_fields() -> None:
    prompt = report_evidence_user_prompt(
        study_key="patient1/study1",
        section_findings="No focal opacity.",
        section_impression="No acute disease.",
    )
    assert "probability" not in prompt
    assert "threshold" not in prompt
    assert "ground_truth" not in prompt
    assert "reference_status" not in prompt


def test_user_prompt_declares_section_availability_and_required_fields() -> None:
    payload = json.loads(
        report_evidence_user_prompt(
            study_key="patient1/study1",
            section_findings="",
            section_impression="Mild pulmonary edema.",
        )
    )
    assert payload["section_availability"]["findings"] is False
    assert payload["section_availability"]["impression"] is True
    required = payload["required_output"]
    assert required["required_field_count_per_label"] == 5
    assert required["certainty_required_for_every_label"] is True
    assert "certainty" in required["label_fields"]


def test_prompt_version_records_report_grounded_inference_policy() -> None:
    assert (
        REPORT_EVIDENCE_PROMPT_VERSION
        == "report_evidence_extraction_v7_report_grounded_inference"
    )


def test_system_prompt_allows_only_report_grounded_inference() -> None:
    prompt = report_evidence_system_prompt()
    assert "Not mentioned never means absent" in prompt
    assert (
        "You are allowed to infer only if the report section Impression or report "
        "section Findings support your inference"
    ) in prompt
    assert "pulmonary edema supports Edema" in prompt
    assert "bilateral effusions support Pleural Effusion" in prompt
    assert "airspace opacification supports Lung Opacity" in prompt
    assert "Do not infer from images" not in prompt
    assert (
        "A quote mentioning only a different or correlated finding cannot" not in prompt
    )
    assert "one continuous substring" in prompt
    assert "one negation governs a list of findings" in prompt
    assert "Never cite an empty section" in prompt
    assert "certainty is present in all 12 objects" in prompt
    assert "Do not return a bare array" in prompt
    assert "Never put present, absent, uncertain, unmentioned" in prompt


def test_repair_prompt_uses_candidate_not_full_reasoning_response() -> None:
    prompt = report_evidence_repair_user_prompt(
        study_key="patient1/study1",
        section_findings="Low lung volumes.",
        section_impression="No focal consolidation.",
        invalid_response='{"labels": []}',
        validation_error="missing labels",
    )
    payload = json.loads(prompt)
    assert payload["previous_candidate"] == {"labels": []}
    assert "previous_response" not in payload
    assert (
        "You are allowed to infer only if the report section Impression or report "
        "section Findings support your inference"
    ) in prompt
    assert "continuous exact substring" in payload["repair_instruction"]
    assert "negation governs a list" in payload["repair_instruction"]
    assert "Preserve every valid label, status, and evidence value" in prompt


def test_repair_prompt_allows_omitting_non_json_reasoning() -> None:
    prompt = report_evidence_repair_user_prompt(
        study_key="patient1/study1",
        section_findings="",
        section_impression="Mild pulmonary edema.",
        invalid_response="",
        validation_error="response_not_valid_json",
    )
    payload = json.loads(prompt)
    assert payload["previous_candidate"] is None
    assert "create a fresh answer" in payload["repair_instruction"]
