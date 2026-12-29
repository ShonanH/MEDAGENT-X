"""Fail-closed Phase 3 proposal agent over vision and retrieved evidence."""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass
from typing import Any, Mapping, Protocol, Sequence

from medagentx.contracts.fusion_proposal import (
    FUSION_PROPOSAL_RESPONSE_SCHEMA,
    FusionProposalAction,
    FusionProposalConfidence,
    FusionProposalEvidenceCase,
    FusionProposalLabelContext,
    FusionProposalResult,
    LabelFusionProposal,
    parse_fusion_proposal_payload,
    validate_case_ids_unique,
    validate_fusion_proposal_guardrails,
)
from medagentx.contracts.report_evidence import ReportSection
from medagentx.labels.constants import DISEASE_LABELS
from medagentx.labels.statuses import LabelStatus
from medagentx.reasoning.fuse import VisionLabelPrediction
from medagentx.reasoning.fusion_proposal_prompt import (
    fusion_proposal_repair_user_prompt,
    fusion_proposal_system_prompt,
    fusion_proposal_user_prompt,
)


_FINAL_CHANNEL_MARKER = "<unused95>"
_END_OF_TURN_MARKER = "<end_of_turn>"
_JSON_FENCE_PATTERN = re.compile(
    r"\A```(?:json)?\s*(.*?)\s*```\Z", flags=re.IGNORECASE | re.DOTALL
)

REQUIRED_RETRIEVAL_TOP_K = 5
FUSION_VOTING_POLICY_VERSION = "similarity_weighted_top5_v2_mandatory_action"
MIN_DIRECTIONAL_SUPPORT_CASES = 2
MIN_DOMINANT_WEIGHT_SHARE = 0.60


class FusionProposalBackend(Protocol):
    @property
    def backend_name(self) -> str:
        ...

    @property
    def model_id(self) -> str:
        ...

    def generate(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        response_schema: Mapping[str, Any],
    ) -> Any:
        ...


@dataclass(frozen=True)
class FusionProposalAgentResult:
    study_key: str
    final_proposal: FusionProposalResult
    llm_proposal: FusionProposalResult | None
    label_contexts: Mapping[str, FusionProposalLabelContext]
    raw_llm_valid: bool
    llm_succeeded: bool
    fallback_used: bool
    failure_reason: str
    raw_response: str
    response_transformations: tuple[str, ...]
    backend_metadata: Mapping[str, Any]
    attempt_audits: tuple[Mapping[str, Any], ...]
    initial_llm_actions: Mapping[str, str]


class FusionProposalAgent:
    """Generate and validate proposals without applying label changes."""

    def __init__(
        self, *, backend: FusionProposalBackend, max_attempts: int = 2
    ) -> None:
        if max_attempts <= 0:
            raise ValueError("max_attempts must be positive")
        self.backend = backend
        self.max_attempts = int(max_attempts)

    def propose(
        self,
        *,
        study_key: str,
        vision_predictions: Mapping[str, VisionLabelPrediction],
        retrieved_cases: Sequence[FusionProposalEvidenceCase],
    ) -> FusionProposalAgentResult:
        retrieved_cases = sort_retrieved_cases(retrieved_cases)
        contexts = build_fusion_proposal_contexts(
            study_key=study_key,
            vision_predictions=vision_predictions,
            retrieved_cases=retrieved_cases,
        )
        fallback = _keep_fallback(study_key=study_key, label_contexts=contexts)
        evidence_by_case = {case.case_id: case.evidence for case in retrieved_cases}
        raw_response = ""
        transformations: tuple[str, ...] = ()
        metadata: Mapping[str, Any] = {}

        user_prompt = fusion_proposal_user_prompt(
            study_key=study_key,
            label_contexts=contexts,
            retrieved_cases=retrieved_cases,
        )
        candidate = ""
        last_error: Exception | None = None
        attempt_audits: list[Mapping[str, Any]] = []
        proposal: FusionProposalResult | None = None
        raw_llm_proposal: FusionProposalResult | None = None
        raw_llm_valid = False
        initial_llm_actions: Mapping[str, str] = {}
        for attempt in range(1, self.max_attempts + 1):
            request_prompt = (
                user_prompt
                if attempt == 1
                else fusion_proposal_repair_user_prompt(
                    original_user_prompt=user_prompt,
                    invalid_response=candidate,
                    validation_error=str(last_error),
                )
            )
            try:
                response = self.backend.generate(
                    system_prompt=fusion_proposal_system_prompt(),
                    user_prompt=request_prompt,
                    response_schema=FUSION_PROPOSAL_RESPONSE_SCHEMA,
                )
            except Exception as exc:
                last_error = exc
                attempt_audits.append(
                    {
                        "attempt": attempt,
                        "prompt_kind": "initial" if attempt == 1 else "repair",
                        "raw_response": "",
                        "response_transformations": [],
                        "backend_metadata": {},
                        "validation_succeeded": False,
                        "error_type": type(exc).__name__,
                        "error_message": str(exc),
                    }
                )
                continue
            raw_response = str(response.raw_text)
            metadata = dict(response.metadata)
            candidate, transformations = normalize_fusion_proposal_response(
                raw_response, expected_study_key=study_key
            )
            attempt_audit: dict[str, Any] = {
                "attempt": attempt,
                "prompt_kind": "initial" if attempt == 1 else "repair",
                "raw_response": raw_response,
                "response_transformations": list(transformations),
                "backend_metadata": metadata,
            }
            try:
                payload = json.loads(candidate)
                if not isinstance(payload, dict):
                    raise ValueError("proposal_json_root_must_be_object")
                try:
                    raw_candidate_proposal = parse_fusion_proposal_payload(payload)
                    validate_fusion_proposal_guardrails(
                        raw_candidate_proposal,
                        expected_study_key=study_key,
                        label_contexts=contexts,
                        evidence_by_case=evidence_by_case,
                    )
                except Exception as raw_validation_error:
                    raw_llm_valid = False
                    raw_llm_proposal = None
                    attempt_audit["raw_validation_succeeded"] = False
                    attempt_audit["raw_validation_error"] = str(raw_validation_error)
                else:
                    raw_llm_valid = True
                    raw_llm_proposal = raw_candidate_proposal
                    attempt_audit["raw_validation_succeeded"] = True
                (
                    payload,
                    safety_transformations,
                    initial_llm_actions,
                ) = reconcile_llm_actions_deterministically(
                    payload,
                    expected_study_key=study_key,
                    label_contexts=contexts,
                    retrieved_cases=retrieved_cases,
                )
                transformations = (*transformations, *safety_transformations)
                attempt_audit["response_transformations"] = list(transformations)
                candidate_proposal = parse_fusion_proposal_payload(payload)
                validate_fusion_proposal_guardrails(
                    candidate_proposal,
                    expected_study_key=study_key,
                    label_contexts=contexts,
                    evidence_by_case=evidence_by_case,
                )
                proposal = candidate_proposal
            except Exception as exc:
                last_error = exc
                proposal = None
                attempt_audit.update(
                    {
                        "validation_succeeded": False,
                        "error_type": type(exc).__name__,
                        "error_message": str(exc),
                    }
                )
                attempt_audits.append(attempt_audit)
                continue
            attempt_audit["validation_succeeded"] = True
            attempt_audits.append(attempt_audit)
            break

        if proposal is None:  # Phase 3 must fail closed.
            assert last_error is not None
            return FusionProposalAgentResult(
                study_key=study_key,
                final_proposal=fallback,
                llm_proposal=None,
                label_contexts=contexts,
                raw_llm_valid=raw_llm_valid,
                llm_succeeded=False,
                fallback_used=True,
                failure_reason=f"{type(last_error).__name__}: {last_error}",
                raw_response=raw_response,
                response_transformations=transformations,
                backend_metadata=metadata,
                attempt_audits=tuple(attempt_audits),
                initial_llm_actions=initial_llm_actions,
            )

        return FusionProposalAgentResult(
            study_key=study_key,
            final_proposal=proposal,
            llm_proposal=raw_llm_proposal,
            label_contexts=contexts,
            raw_llm_valid=raw_llm_valid,
            llm_succeeded=True,
            fallback_used=False,
            failure_reason="",
            raw_response=raw_response,
            response_transformations=transformations,
            backend_metadata=metadata,
            attempt_audits=tuple(attempt_audits),
            initial_llm_actions=initial_llm_actions,
        )


def build_fusion_proposal_contexts(
    *,
    study_key: str,
    vision_predictions: Mapping[str, VisionLabelPrediction],
    retrieved_cases: Sequence[FusionProposalEvidenceCase],
) -> dict[str, FusionProposalLabelContext]:
    """Combine vision scores with similarity-weighted retrieved evidence."""
    if not str(study_key).strip():
        raise ValueError("study_key must be non-empty")
    missing = sorted(set(DISEASE_LABELS) - set(vision_predictions))
    unexpected = sorted(set(vision_predictions) - set(DISEASE_LABELS))
    if missing or unexpected:
        raise ValueError(
            "vision_predictions must contain exactly the canonical labels; "
            f"missing={missing}, unexpected={unexpected}"
        )
    if not retrieved_cases:
        raise ValueError("At least one retrieved evidence case is required")
    retrieved_cases = sort_retrieved_cases(retrieved_cases)
    validate_case_ids_unique([case.case_id for case in retrieved_cases])

    contexts: dict[str, FusionProposalLabelContext] = {}
    for label in DISEASE_LABELS:
        prediction = vision_predictions[label]
        if prediction.label != label:
            raise ValueError(f"Vision prediction key/label mismatch for {label}")
        statuses = [case.evidence.label_map()[label].status for case in retrieved_cases]
        weights = {
            status: sum(
                max(0.0, float(case.similarity))
                for case in retrieved_cases
                if case.evidence.label_map()[label].status is status
            )
            for status in LabelStatus
        }
        positive_count = statuses.count(LabelStatus.PRESENT)
        negative_count = statuses.count(LabelStatus.ABSENT)
        uncertain_count = statuses.count(LabelStatus.UNCERTAIN)
        informative_count = positive_count + negative_count + uncertain_count
        informative_weight = (
            weights[LabelStatus.PRESENT]
            + weights[LabelStatus.ABSENT]
            + weights[LabelStatus.UNCERTAIN]
        )
        positive_share = (
            weights[LabelStatus.PRESENT] / informative_weight
            if informative_weight > 0
            else 0.0
        )
        negative_share = (
            weights[LabelStatus.ABSENT] / informative_weight
            if informative_weight > 0
            else 0.0
        )
        if (
            positive_count >= MIN_DIRECTIONAL_SUPPORT_CASES
            and positive_share >= MIN_DOMINANT_WEIGHT_SHARE
        ):
            consensus_status = "present"
        elif (
            negative_count >= MIN_DIRECTIONAL_SUPPORT_CASES
            and negative_share >= MIN_DOMINANT_WEIGHT_SHARE
        ):
            consensus_status = "absent"
        elif informative_count >= MIN_DIRECTIONAL_SUPPORT_CASES:
            consensus_status = "uncertain"
        else:
            consensus_status = "insufficient"

        if (
            consensus_status == "present"
            and prediction.vision_status is LabelStatus.ABSENT
        ):
            allowed_actions = (FusionProposalAction.PROMOTE,)
        elif (
            consensus_status == "absent"
            and prediction.vision_status is LabelStatus.PRESENT
        ):
            allowed_actions = (FusionProposalAction.DEMOTE,)
        elif consensus_status == "uncertain":
            allowed_actions = (FusionProposalAction.UNCERTAIN,)
        else:
            allowed_actions = (FusionProposalAction.KEEP,)
        contexts[label] = FusionProposalLabelContext(
            label=label,
            vision_status=prediction.vision_status,
            vision_score=float(prediction.probability),
            vision_threshold=float(prediction.threshold),
            positive_count=positive_count,
            negative_count=negative_count,
            uncertain_count=uncertain_count,
            unmentioned_count=statuses.count(LabelStatus.UNMENTIONED),
            positive_weight=weights[LabelStatus.PRESENT],
            negative_weight=weights[LabelStatus.ABSENT],
            uncertain_weight=weights[LabelStatus.UNCERTAIN],
            informative_weight=informative_weight,
            dominant_weight_share=max(positive_share, negative_share),
            consensus_status=consensus_status,
            allowed_actions=allowed_actions,
        )
    return contexts


def sort_retrieved_cases(
    retrieved_cases: Sequence[FusionProposalEvidenceCase],
) -> tuple[FusionProposalEvidenceCase, ...]:
    """Return a deterministic highest-to-lowest similarity ordering."""
    return tuple(
        sorted(
            retrieved_cases,
            key=lambda case: (-float(case.similarity), case.case_id),
        )
    )


def normalize_fusion_proposal_response(
    raw_text: str, *, expected_study_key: str = ""
) -> tuple[str, tuple[str, ...]]:
    candidate = str(raw_text).strip()
    transformations: list[str] = []
    if _FINAL_CHANNEL_MARKER in candidate:
        candidate = candidate.rsplit(_FINAL_CHANNEL_MARKER, 1)[1].strip()
        transformations.append("selected_medgemma_final_channel")
    if _END_OF_TURN_MARKER in candidate:
        candidate = candidate.split(_END_OF_TURN_MARKER, 1)[0].strip()
        transformations.append("removed_end_of_turn_marker")
    fence_match = _JSON_FENCE_PATTERN.fullmatch(candidate)
    if fence_match is not None:
        candidate = fence_match.group(1).strip()
        transformations.append("removed_json_markdown_fence")
    try:
        parsed = json.loads(candidate)
    except (json.JSONDecodeError, TypeError):
        parsed = None
    if isinstance(parsed, list) and expected_study_key:
        candidate = json.dumps(
            {"study_key": expected_study_key, "proposals": parsed},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        transformations.append("wrapped_bare_proposals_array")
    return candidate, tuple(transformations)


def reconcile_llm_actions_deterministically(
    payload: dict[str, Any],
    *,
    expected_study_key: str,
    label_contexts: Mapping[str, FusionProposalLabelContext],
    retrieved_cases: Sequence[FusionProposalEvidenceCase],
) -> tuple[dict[str, Any], tuple[str, ...], Mapping[str, str]]:
    """Preserve initial actions, then enforce the weighted-consensus policy."""
    repaired = copy.deepcopy(payload)
    retrieved_cases = sort_retrieved_cases(retrieved_cases)
    evidence_by_case = {case.case_id: case.evidence for case in retrieved_cases}
    transformations: list[str] = []
    if str(repaired.get("study_key", "")) != expected_study_key:
        repaired["study_key"] = expected_study_key
        transformations.append("restored_target_study_key")

    raw_proposals = repaired.get("proposals")
    if not isinstance(raw_proposals, list):
        return repaired, tuple(transformations), {}
    raw_by_label = {
        str(item.get("label", "")): item
        for item in raw_proposals
        if isinstance(item, dict)
    }
    initial_actions: dict[str, str] = {}
    final_proposals: list[dict[str, Any]] = []
    for label in DISEASE_LABELS:
        context = label_contexts[label]
        raw_item = raw_by_label.get(label, {})
        initial_action = str(raw_item.get("action", "missing")).strip().casefold()
        initial_actions[label] = initial_action

        status_case_ids: dict[LabelStatus, list[str]] = {
            status: [] for status in LabelStatus
        }
        for case in retrieved_cases:
            status = case.evidence.label_map()[label].status
            status_case_ids[status].append(case.case_id)

        if context.consensus_status == "uncertain":
            policy_action = FusionProposalAction.UNCERTAIN
        elif (
            context.consensus_status == "present"
            and context.vision_status is LabelStatus.ABSENT
        ):
            policy_action = FusionProposalAction.PROMOTE
        elif (
            context.consensus_status == "absent"
            and context.vision_status is LabelStatus.PRESENT
        ):
            policy_action = FusionProposalAction.DEMOTE
        else:
            policy_action = FusionProposalAction.KEEP

        try:
            requested_action = FusionProposalAction(initial_action)
        except ValueError:
            requested_action = None
        action = (
            requested_action
            if requested_action in context.allowed_actions
            else policy_action
        )

        if action is FusionProposalAction.UNCERTAIN:
            proposed_status = LabelStatus.UNCERTAIN
            primary_ids = status_case_ids[LabelStatus.UNCERTAIN] or [
                case.case_id
                for case in retrieved_cases
                if case.evidence.label_map()[label].status
                in {LabelStatus.PRESENT, LabelStatus.ABSENT}
            ]
            contradicting_ids: list[str] = []
            rationale = (
                "Similarity-weighted evidence was mixed or uncertain; "
                "uncertain was selected within the allowed action set."
            )
        elif action is FusionProposalAction.PROMOTE:
            proposed_status = LabelStatus.PRESENT
            primary_ids = status_case_ids[LabelStatus.PRESENT]
            contradicting_ids = status_case_ids[LabelStatus.ABSENT]
            rationale = (
                "Similarity-weighted consensus supported present with at least "
                "two retrieved cases."
            )
        elif action is FusionProposalAction.DEMOTE:
            proposed_status = LabelStatus.ABSENT
            primary_ids = status_case_ids[LabelStatus.ABSENT]
            contradicting_ids = status_case_ids[LabelStatus.PRESENT]
            rationale = (
                "Similarity-weighted consensus supported absent with at least "
                "two retrieved cases."
            )
        else:
            action = FusionProposalAction.KEEP
            proposed_status = context.vision_status
            primary_ids = []
            contradicting_ids = []
            rationale = (
                "Vision was retained within the weighted policy's allowed actions."
            )

        evidence_case_id = primary_ids[0] if primary_ids else ""
        if evidence_case_id:
            evidence_item = evidence_by_case[evidence_case_id].label_map()[label]
            evidence_quote = evidence_item.evidence_quote
            source_section = evidence_item.source_section.value
        else:
            evidence_quote = ""
            source_section = "none"
        confidence = (
            "high"
            if len(primary_ids) >= 3 and context.dominant_weight_share >= 0.75
            else "moderate"
        )
        if action is FusionProposalAction.KEEP:
            confidence = "low"
        final_proposals.append(
            {
                "label": label,
                "action": action.value,
                "current_status": context.vision_status.value,
                "proposed_status": proposed_status.value,
                "confidence": confidence,
                "evidence_case_id": evidence_case_id,
                "evidence_quote": evidence_quote,
                "source_section": source_section,
                "supporting_case_ids": list(primary_ids),
                "contradicting_case_ids": list(contradicting_ids),
                "rationale": rationale,
            }
        )
        if initial_action != action.value:
            transformations.append(
                f"deterministic_action_override:{label}:{initial_action}->{action.value}"
            )
    repaired["proposals"] = final_proposals
    return repaired, tuple(transformations), initial_actions


def _keep_fallback(
    *, study_key: str, label_contexts: Mapping[str, FusionProposalLabelContext]
) -> FusionProposalResult:
    return FusionProposalResult(
        study_key=study_key,
        proposals=tuple(
            LabelFusionProposal(
                label=label,
                action=FusionProposalAction.KEEP,
                current_status=label_contexts[label].vision_status,
                proposed_status=label_contexts[label].vision_status,
                confidence=FusionProposalConfidence.LOW,
                evidence_case_id="",
                evidence_quote="",
                source_section=ReportSection.NONE,
                supporting_case_ids=(),
                contradicting_case_ids=(),
                rationale="Fail-closed keep; no validated proposal was accepted.",
            )
            for label in DISEASE_LABELS
        ),
    )
