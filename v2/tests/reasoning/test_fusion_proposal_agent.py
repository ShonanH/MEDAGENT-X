from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Mapping

from medagentx.agents.fusion_proposal import (
    FusionProposalAgent,
    build_fusion_proposal_contexts,
    normalize_fusion_proposal_response,
)
from medagentx.contracts.fusion_proposal import FusionProposalEvidenceCase
from medagentx.contracts.report_evidence import (
    ReportEvidenceCertainty,
    ReportEvidenceExtraction,
    ReportLabelEvidence,
    ReportSection,
)
from medagentx.labels.constants import DISEASE_LABELS
from medagentx.labels.statuses import LabelStatus
from medagentx.reasoning.fuse import VisionLabelPrediction
from medagentx.reasoning.fusion_proposal_prompt import (
    fusion_proposal_system_prompt,
    fusion_proposal_user_prompt,
)


@dataclass(frozen=True)
class _Response:
    raw_text: str
    metadata: Mapping[str, Any]


class _Backend:
    backend_name = "mock"
    model_id = "mock-v1"

    def __init__(self, raw: str):
        self.raw = raw

    def generate(self, **_: Any) -> _Response:
        return _Response(self.raw, {"mock": True})


class _ScriptedBackend:
    backend_name = "mock"
    model_id = "mock-v1"

    def __init__(self, responses: list[str]):
        self.responses = responses
        self.calls = 0

    def generate(self, **_: Any) -> _Response:
        response = self.responses[min(self.calls, len(self.responses) - 1)]
        self.calls += 1
        return _Response(response, {"call": self.calls})


def _evidence(
    *,
    edema: LabelStatus = LabelStatus.PRESENT,
    pneumothorax: LabelStatus = LabelStatus.ABSENT,
) -> ReportEvidenceExtraction:
    items = []
    for label in DISEASE_LABELS:
        status = (
            edema
            if label == "Edema"
            else pneumothorax
            if label == "Pneumothorax"
            else LabelStatus.UNMENTIONED
        )
        quote = (
            "Mild pulmonary edema."
            if label == "Edema" and status is LabelStatus.PRESENT
            else "No pulmonary edema."
            if label == "Edema" and status is LabelStatus.ABSENT
            else "No pneumothorax."
            if label == "Pneumothorax" and status is LabelStatus.ABSENT
            else ""
        )
        items.append(
            ReportLabelEvidence(
                label,
                status,
                ReportEvidenceCertainty.HIGH,
                quote,
                ReportSection.FINDINGS if quote else ReportSection.NONE,
            )
        )
    return ReportEvidenceExtraction(tuple(items))


def _vision() -> dict[str, VisionLabelPrediction]:
    return {
        label: VisionLabelPrediction(
            label,
            0.49 if label == "Edema" else 0.51,
            0.5,
            LabelStatus.ABSENT if label == "Edema" else LabelStatus.PRESENT,
        )
        for label in DISEASE_LABELS
    }


def _cases() -> tuple[FusionProposalEvidenceCase, ...]:
    return tuple(
        FusionProposalEvidenceCase(
            case_id,
            similarity,
            "Findings: Mild pulmonary edema. No pneumothorax.",
            _evidence(),
        )
        for case_id, similarity in (
            ("case-1", 0.55),
            ("case-2", 0.91),
            ("case-3", 0.72),
            ("case-4", 0.65),
            ("case-5", 0.60),
        )
    )


def _weighted_cases(
    edema_votes: list[tuple[str, float, LabelStatus]],
) -> tuple[FusionProposalEvidenceCase, ...]:
    return tuple(
        FusionProposalEvidenceCase(
            case_id,
            similarity,
            "Findings: Mild pulmonary edema. No pulmonary edema.",
            _evidence(edema=status, pneumothorax=LabelStatus.UNMENTIONED),
        )
        for case_id, similarity, status in edema_votes
    )


def _payload() -> dict[str, object]:
    rows = []
    for label in DISEASE_LABELS:
        current = "absent" if label == "Edema" else "present"
        action = "keep"
        proposed = current
        case = quote = ""
        section = "none"
        if label == "Edema":
            action, proposed, case, quote, section = (
                "promote",
                "present",
                "case-1",
                "Mild pulmonary edema.",
                "findings",
            )
        if label == "Pneumothorax":
            action, proposed, case, quote, section = (
                "demote",
                "absent",
                "case-1",
                "No pneumothorax.",
                "findings",
            )
        rows.append(
            {
                "label": label,
                "action": action,
                "current_status": current,
                "proposed_status": proposed,
                "confidence": "high",
                "evidence_case_id": case,
                "evidence_quote": quote,
                "source_section": section,
                "supporting_case_ids": [case] if case else [],
                "contradicting_case_ids": [],
                "rationale": "Evidence-grounded proposal.",
            }
        )
    return {"study_key": "p1/s1", "proposals": rows}


def test_valid_proposal_succeeds() -> None:
    result = FusionProposalAgent(
        backend=_Backend("<unused95>" + json.dumps(_payload()) + "<end_of_turn>")
    ).propose(study_key="p1/s1", vision_predictions=_vision(), retrieved_cases=_cases())
    assert result.raw_llm_valid and result.llm_succeeded
    assert result.final_proposal.proposal_map()["Edema"].action.value == "promote"


def test_modified_llm_evidence_is_replaced_with_validated_evidence() -> None:
    payload = _payload()
    next(x for x in payload["proposals"] if x["label"] == "Edema")[
        "evidence_quote"
    ] = "Rewritten"  # type: ignore[index]
    result = FusionProposalAgent(backend=_Backend(json.dumps(payload))).propose(
        study_key="p1/s1", vision_predictions=_vision(), retrieved_cases=_cases()
    )
    assert result.llm_succeeded
    assert not result.raw_llm_valid
    assert (
        result.final_proposal.proposal_map()["Edema"].evidence_quote
        == "Mild pulmonary edema."
    )


def test_non_json_fails_closed() -> None:
    result = FusionProposalAgent(backend=_Backend("not json")).propose(
        study_key="p1/s1", vision_predictions=_vision(), retrieved_cases=_cases()
    )
    assert result.fallback_used and "JSONDecodeError" in result.failure_reason


def test_context_counts_and_prompt_inputs() -> None:
    contexts = build_fusion_proposal_contexts(
        study_key="p1/s1", vision_predictions=_vision(), retrieved_cases=_cases()
    )
    assert contexts["Edema"].positive_count == 5
    assert contexts["Edema"].consensus_status == "present"
    assert [action.value for action in contexts["Edema"].allowed_actions] == [
        "promote",
    ]
    prompt = fusion_proposal_user_prompt(
        study_key="p1/s1", label_contexts=contexts, retrieved_cases=_cases()
    )
    assert '"vision_score": 0.49' in prompt and '"vision_threshold": 0.5' in prompt
    assert (
        "Mild pulmonary edema." in prompt
        and "weak_reference" not in prompt
        and "ground_truth" not in prompt
    )
    required = json.loads(prompt)["required_output"]
    assert required["root_type"] == "object"
    assert required["allowed_confidences"] == ["low", "moderate", "high"]
    assert required["decision_examples"]
    prompt_payload = json.loads(prompt)
    assert [case["case_id"] for case in prompt_payload["retrieved_cases"]] == [
        "case-2",
        "case-3",
        "case-4",
        "case-5",
        "case-1",
    ]


def test_phase3_prompt_allows_report_grounded_inference() -> None:
    prompt = fusion_proposal_system_prompt()
    assert (
        "You are allowed to infer only if the report section Impression or report "
        "section Findings support your inference"
    ) in prompt
    assert "pulmonary edema supports Edema" in prompt
    assert "effusion or effusions support Pleural Effusion" in prompt
    assert "opacification supports Lung Opacity" in prompt


def test_bare_proposal_array_is_safely_wrapped() -> None:
    candidate, transformations = normalize_fusion_proposal_response(
        json.dumps(_payload()["proposals"]), expected_study_key="p1/s1"
    )
    assert json.loads(candidate) == _payload()
    assert transformations == ("wrapped_bare_proposals_array",)


def test_invalid_llm_field_is_reconciled_without_regeneration() -> None:
    invalid = list(_payload()["proposals"])
    invalid[0] = {**invalid[0], "confidence": 0.99}
    backend = _ScriptedBackend([json.dumps(invalid), json.dumps(_payload())])
    result = FusionProposalAgent(backend=backend).propose(
        study_key="p1/s1", vision_predictions=_vision(), retrieved_cases=_cases()
    )
    assert result.llm_succeeded
    assert backend.calls == 1
    assert [audit["validation_succeeded"] for audit in result.attempt_audits] == [True]


def test_unsupported_silence_demotion_is_safely_changed_to_keep() -> None:
    payload = _payload()
    item = next(row for row in payload["proposals"] if row["label"] == "Cardiomegaly")
    item.update(
        {
            "action": "demote",
            "proposed_status": "absent",
            "confidence": "low",
            "evidence_case_id": "case-1",
            "evidence_quote": "",
            "source_section": "none",
            "rationale": "The report is silent.",
        }
    )
    backend = _ScriptedBackend([json.dumps(payload)])
    result = FusionProposalAgent(backend=backend).propose(
        study_key="p1/s1", vision_predictions=_vision(), retrieved_cases=_cases()
    )
    assert result.llm_succeeded
    assert result.final_proposal.proposal_map()["Cardiomegaly"].action.value == "keep"
    assert any(
        value.startswith("deterministic_action_override:Cardiomegaly:demote->keep")
        for value in result.response_transformations
    )


def test_retrieved_case_id_used_as_root_is_restored_to_target_study() -> None:
    payload = _payload()
    payload["study_key"] = "case-1"
    result = FusionProposalAgent(backend=_Backend(json.dumps(payload))).propose(
        study_key="p1/s1", vision_predictions=_vision(), retrieved_cases=_cases()
    )
    assert result.llm_succeeded
    assert result.final_proposal.study_key == "p1/s1"
    assert "restored_target_study_key" in result.response_transformations


def test_one_directional_vote_cannot_change_vision() -> None:
    cases = _weighted_cases(
        [
            ("case-1", 0.95, LabelStatus.PRESENT),
            ("case-2", 0.90, LabelStatus.UNMENTIONED),
            ("case-3", 0.80, LabelStatus.UNMENTIONED),
            ("case-4", 0.70, LabelStatus.UNMENTIONED),
            ("case-5", 0.60, LabelStatus.UNMENTIONED),
        ]
    )
    result = FusionProposalAgent(backend=_Backend(json.dumps(_payload()))).propose(
        study_key="p1/s1", vision_predictions=_vision(), retrieved_cases=cases
    )
    context = result.label_contexts["Edema"]
    assert context.consensus_status == "insufficient"
    assert result.final_proposal.proposal_map()["Edema"].action.value == "keep"


def test_similarity_weighting_can_outvote_raw_case_count() -> None:
    cases = _weighted_cases(
        [
            ("case-1", 0.95, LabelStatus.PRESENT),
            ("case-2", 0.90, LabelStatus.PRESENT),
            ("case-3", 0.20, LabelStatus.ABSENT),
            ("case-4", 0.15, LabelStatus.ABSENT),
            ("case-5", 0.10, LabelStatus.ABSENT),
        ]
    )
    result = FusionProposalAgent(backend=_Backend(json.dumps(_payload()))).propose(
        study_key="p1/s1", vision_predictions=_vision(), retrieved_cases=cases
    )
    context = result.label_contexts["Edema"]
    assert context.positive_count == 2 and context.negative_count == 3
    assert context.consensus_status == "present"
    assert context.dominant_weight_share > 0.60
    assert result.final_proposal.proposal_map()["Edema"].action.value == "promote"


def test_llm_keep_is_overridden_when_consensus_requires_promotion() -> None:
    payload = _payload()
    item = next(row for row in payload["proposals"] if row["label"] == "Edema")
    item.update(
        {
            "action": "keep",
            "proposed_status": "absent",
            "evidence_case_id": "",
            "evidence_quote": "",
            "source_section": "none",
            "supporting_case_ids": [],
        }
    )
    result = FusionProposalAgent(backend=_Backend(json.dumps(payload))).propose(
        study_key="p1/s1", vision_predictions=_vision(), retrieved_cases=_cases()
    )
    assert result.label_contexts["Edema"].consensus_status == "present"
    assert result.final_proposal.proposal_map()["Edema"].action.value == "promote"
    assert any(
        value.startswith("deterministic_action_override:Edema")
        for value in result.response_transformations
    )


def test_balanced_conflict_becomes_uncertain() -> None:
    cases = _weighted_cases(
        [
            ("case-1", 0.90, LabelStatus.PRESENT),
            ("case-2", 0.85, LabelStatus.ABSENT),
            ("case-3", 0.80, LabelStatus.UNMENTIONED),
            ("case-4", 0.70, LabelStatus.UNMENTIONED),
            ("case-5", 0.60, LabelStatus.UNMENTIONED),
        ]
    )
    result = FusionProposalAgent(backend=_Backend(json.dumps(_payload()))).propose(
        study_key="p1/s1", vision_predictions=_vision(), retrieved_cases=cases
    )
    assert result.label_contexts["Edema"].consensus_status == "uncertain"
    assert result.final_proposal.proposal_map()["Edema"].action.value == "uncertain"


def test_invalid_unmentioned_action_is_recorded_and_overridden() -> None:
    payload = _payload()
    item = next(row for row in payload["proposals"] if row["label"] == "Cardiomegaly")
    item["action"] = "unmentioned"
    result = FusionProposalAgent(backend=_Backend(json.dumps(payload))).propose(
        study_key="p1/s1", vision_predictions=_vision(), retrieved_cases=_cases()
    )
    assert result.initial_llm_actions["Cardiomegaly"] == "unmentioned"
    assert not result.raw_llm_valid
    assert result.final_proposal.proposal_map()["Cardiomegaly"].action.value == "keep"
