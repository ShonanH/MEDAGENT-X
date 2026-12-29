"""Strict Phase 3 contracts for bounded LLM fusion proposals."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from math import isclose, isfinite
from typing import Any, Mapping, Sequence

from medagentx.contracts.report_evidence import (
    ReportEvidenceExtraction,
    ReportSection,
)
from medagentx.labels.constants import DISEASE_LABELS
from medagentx.labels.statuses import LabelStatus


class FusionProposalValidationError(ValueError):
    """Raised when a Phase 3 proposal violates structural guardrails."""


class FusionProposalAction(str, Enum):
    """Bounded Phase 3 actions from the handoff protocol."""

    KEEP = "keep"
    PROMOTE = "promote"
    DEMOTE = "demote"
    UNCERTAIN = "uncertain"


class FusionProposalConfidence(str, Enum):
    """Proposal-agent confidence, recorded for later gate analysis."""

    LOW = "low"
    MODERATE = "moderate"
    HIGH = "high"


@dataclass(frozen=True)
class FusionProposalEvidenceCase:
    """One retrieved report and its validated Phase 2 extraction."""

    case_id: str
    similarity: float
    report_text: str
    evidence: ReportEvidenceExtraction

    def __post_init__(self) -> None:
        if not self.case_id.strip():
            raise ValueError("case_id must be non-empty")
        if not isfinite(float(self.similarity)):
            raise ValueError("similarity must be finite")
        if not self.report_text.strip():
            raise ValueError("report_text must be non-empty")


@dataclass(frozen=True)
class FusionProposalLabelContext:
    """Vision and retrieved-evidence summary supplied for one label."""

    label: str
    vision_status: LabelStatus
    vision_score: float
    vision_threshold: float
    positive_count: int
    negative_count: int
    uncertain_count: int
    unmentioned_count: int
    positive_weight: float = 0.0
    negative_weight: float = 0.0
    uncertain_weight: float = 0.0
    informative_weight: float = 0.0
    dominant_weight_share: float = 0.0
    consensus_status: str = "insufficient"
    allowed_actions: tuple[FusionProposalAction, ...] = ()

    def __post_init__(self) -> None:
        if self.label not in DISEASE_LABELS:
            raise ValueError(f"Unsupported proposal-context label: {self.label!r}")
        if self.vision_status not in {LabelStatus.PRESENT, LabelStatus.ABSENT}:
            raise ValueError("vision_status must be present or absent")
        if not isfinite(float(self.vision_score)) or not 0 <= self.vision_score <= 1:
            raise ValueError("vision_score must be finite and within [0, 1]")
        if (
            not isfinite(float(self.vision_threshold))
            or not 0 <= self.vision_threshold <= 1
        ):
            raise ValueError("vision_threshold must be finite and within [0, 1]")
        counts = (
            self.positive_count,
            self.negative_count,
            self.uncertain_count,
            self.unmentioned_count,
        )
        if any(int(value) != value or value < 0 for value in counts):
            raise ValueError("Evidence-summary counts must be non-negative integers")
        weights = (
            self.positive_weight,
            self.negative_weight,
            self.uncertain_weight,
            self.informative_weight,
        )
        if any(not isfinite(float(value)) or value < 0 for value in weights):
            raise ValueError("Evidence-summary weights must be finite and non-negative")
        expected_informative_weight = (
            self.positive_weight + self.negative_weight + self.uncertain_weight
        )
        if not isclose(
            self.informative_weight,
            expected_informative_weight,
            rel_tol=1e-9,
            abs_tol=1e-12,
        ):
            raise ValueError(
                "informative_weight must equal positive + negative + uncertain weight"
            )
        if (
            not isfinite(float(self.dominant_weight_share))
            or not 0 <= self.dominant_weight_share <= 1
        ):
            raise ValueError("dominant_weight_share must be within [0, 1]")
        if self.consensus_status not in {
            "present",
            "absent",
            "uncertain",
            "insufficient",
        }:
            raise ValueError("Unsupported consensus_status")
        if len(set(self.allowed_actions)) != len(self.allowed_actions):
            raise ValueError("allowed_actions cannot contain duplicates")
        if any(
            not isinstance(action, FusionProposalAction)
            for action in self.allowed_actions
        ):
            raise ValueError("allowed_actions must contain FusionProposalAction values")
        if (
            FusionProposalAction.PROMOTE in self.allowed_actions
            and self.vision_status is not LabelStatus.ABSENT
        ):
            raise ValueError("promote can only be allowed when vision is absent")
        if (
            FusionProposalAction.DEMOTE in self.allowed_actions
            and self.vision_status is not LabelStatus.PRESENT
        ):
            raise ValueError("demote can only be allowed when vision is present")


@dataclass(frozen=True)
class LabelFusionProposal:
    """One auditable proposal; it has no authority to change a prediction."""

    label: str
    action: FusionProposalAction
    current_status: LabelStatus
    proposed_status: LabelStatus
    confidence: FusionProposalConfidence
    evidence_case_id: str
    evidence_quote: str
    source_section: ReportSection
    supporting_case_ids: tuple[str, ...]
    contradicting_case_ids: tuple[str, ...]
    rationale: str

    def __post_init__(self) -> None:
        if self.label not in DISEASE_LABELS:
            raise ValueError(f"Unsupported fusion-proposal label: {self.label!r}")
        if self.current_status not in {LabelStatus.PRESENT, LabelStatus.ABSENT}:
            raise ValueError("current_status must be present or absent")
        if self.proposed_status not in {
            LabelStatus.PRESENT,
            LabelStatus.ABSENT,
            LabelStatus.UNCERTAIN,
        }:
            raise ValueError("proposed_status cannot be unmentioned")
        if not self.rationale.strip():
            raise ValueError("Fusion proposal rationale must be non-empty")
        if any(not case_id.strip() for case_id in self.supporting_case_ids):
            raise ValueError("supporting_case_ids cannot contain blank IDs")
        if any(not case_id.strip() for case_id in self.contradicting_case_ids):
            raise ValueError("contradicting_case_ids cannot contain blank IDs")
        if len(set(self.supporting_case_ids)) != len(self.supporting_case_ids):
            raise ValueError("supporting_case_ids cannot contain duplicates")
        if len(set(self.contradicting_case_ids)) != len(self.contradicting_case_ids):
            raise ValueError("contradicting_case_ids cannot contain duplicates")

        quote = self.evidence_quote.strip()
        case_id = self.evidence_case_id.strip()
        if quote:
            if not case_id or self.source_section is ReportSection.NONE:
                raise ValueError(
                    "Quoted evidence requires evidence_case_id and a report section"
                )
        elif case_id or self.source_section is not ReportSection.NONE:
            raise ValueError(
                "Empty evidence requires blank evidence_case_id and "
                "source_section='none'"
            )
        if self.action is not FusionProposalAction.KEEP and not quote:
            raise ValueError("Non-keep proposals require quoted evidence")


@dataclass(frozen=True)
class FusionProposalResult:
    """Complete Phase 3 proposal output for one study and all 12 labels."""

    study_key: str
    proposals: tuple[LabelFusionProposal, ...]

    def __post_init__(self) -> None:
        if not self.study_key.strip():
            raise ValueError("study_key must be non-empty")
        actual = [item.label for item in self.proposals]
        missing = sorted(set(DISEASE_LABELS) - set(actual))
        unexpected = sorted(set(actual) - set(DISEASE_LABELS))
        duplicates = sorted({label for label in actual if actual.count(label) > 1})
        if missing or unexpected or duplicates or len(actual) != len(DISEASE_LABELS):
            raise ValueError(
                "Fusion proposals must contain each disease label exactly once; "
                f"missing={missing}, unexpected={unexpected}, "
                f"duplicates={duplicates}"
            )

    def proposal_map(self) -> dict[str, LabelFusionProposal]:
        return {item.label: item for item in self.proposals}


FUSION_PROPOSAL_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["study_key", "proposals"],
    "properties": {
        "study_key": {"type": "string"},
        "proposals": {
            "type": "array",
            "minItems": len(DISEASE_LABELS),
            "maxItems": len(DISEASE_LABELS),
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "label",
                    "action",
                    "current_status",
                    "proposed_status",
                    "confidence",
                    "evidence_case_id",
                    "evidence_quote",
                    "source_section",
                    "supporting_case_ids",
                    "contradicting_case_ids",
                    "rationale",
                ],
                "properties": {
                    "label": {"type": "string", "enum": list(DISEASE_LABELS)},
                    "action": {
                        "type": "string",
                        "enum": [item.value for item in FusionProposalAction],
                    },
                    "current_status": {
                        "type": "string",
                        "enum": ["present", "absent"],
                    },
                    "proposed_status": {
                        "type": "string",
                        "enum": ["present", "absent", "uncertain"],
                    },
                    "confidence": {
                        "type": "string",
                        "enum": [item.value for item in FusionProposalConfidence],
                    },
                    "evidence_case_id": {"type": "string"},
                    "evidence_quote": {"type": "string"},
                    "source_section": {
                        "type": "string",
                        "enum": [item.value for item in ReportSection],
                    },
                    "supporting_case_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "contradicting_case_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "rationale": {"type": "string"},
                },
            },
        },
    },
}


_ROOT_FIELDS = {"study_key", "proposals"}
_PROPOSAL_FIELDS = {
    "label",
    "action",
    "current_status",
    "proposed_status",
    "confidence",
    "evidence_case_id",
    "evidence_quote",
    "source_section",
    "supporting_case_ids",
    "contradicting_case_ids",
    "rationale",
}


def _require_exact_fields(
    payload: Mapping[str, Any], expected: set[str], context: str
) -> None:
    missing = sorted(expected - set(payload))
    unexpected = sorted(set(payload) - expected)
    if missing or unexpected:
        raise FusionProposalValidationError(
            f"{context} fields do not match schema; "
            f"missing={missing}, unexpected={unexpected}"
        )


def _string_tuple(values: Any, field_name: str) -> tuple[str, ...]:
    if not isinstance(values, list):
        raise FusionProposalValidationError(f"{field_name} must be a list")
    return tuple(str(value).strip() for value in values)


def parse_fusion_proposal_payload(
    payload: Mapping[str, Any],
) -> FusionProposalResult:
    """Parse raw LLM JSON without granting authority to apply proposals."""
    if not isinstance(payload, Mapping):
        raise FusionProposalValidationError(
            "Fusion proposal response must be an object"
        )
    _require_exact_fields(payload, _ROOT_FIELDS, "response")
    raw_proposals = payload.get("proposals")
    if not isinstance(raw_proposals, list):
        raise FusionProposalValidationError("proposals must be a list")

    parsed: list[LabelFusionProposal] = []
    for index, item in enumerate(raw_proposals):
        if not isinstance(item, Mapping):
            raise FusionProposalValidationError(f"proposals[{index}] must be an object")
        _require_exact_fields(item, _PROPOSAL_FIELDS, f"proposals[{index}]")
        try:
            parsed.append(
                LabelFusionProposal(
                    label=str(item["label"]).strip(),
                    action=FusionProposalAction(str(item["action"]).strip().lower()),
                    current_status=LabelStatus(
                        str(item["current_status"]).strip().lower()
                    ),
                    proposed_status=LabelStatus(
                        str(item["proposed_status"]).strip().lower()
                    ),
                    confidence=FusionProposalConfidence(
                        str(item["confidence"]).strip().lower()
                    ),
                    evidence_case_id=str(item["evidence_case_id"]).strip(),
                    evidence_quote=str(item["evidence_quote"]).strip(),
                    source_section=ReportSection(
                        str(item["source_section"]).strip().lower()
                    ),
                    supporting_case_ids=_string_tuple(
                        item["supporting_case_ids"], "supporting_case_ids"
                    ),
                    contradicting_case_ids=_string_tuple(
                        item["contradicting_case_ids"],
                        "contradicting_case_ids",
                    ),
                    rationale=str(item["rationale"]).strip(),
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise FusionProposalValidationError(
                f"proposals[{index}] has an invalid value: {exc}"
            ) from exc

    try:
        by_label = {item.label: item for item in parsed}
        FusionProposalResult(
            study_key=str(payload["study_key"]).strip(),
            proposals=tuple(parsed),
        )
    except (KeyError, ValueError) as exc:
        raise FusionProposalValidationError(str(exc)) from exc
    if len(by_label) != len(parsed):
        raise FusionProposalValidationError("Fusion proposal contains duplicate labels")
    return FusionProposalResult(
        study_key=str(payload["study_key"]).strip(),
        proposals=tuple(by_label[label] for label in DISEASE_LABELS),
    )


def validate_fusion_proposal_guardrails(
    result: FusionProposalResult,
    *,
    expected_study_key: str,
    label_contexts: Mapping[str, FusionProposalLabelContext],
    evidence_by_case: Mapping[str, ReportEvidenceExtraction],
) -> None:
    """Validate bounded transitions, case IDs, and evidence provenance."""
    if result.study_key != expected_study_key:
        raise FusionProposalValidationError(
            f"study_key mismatch: {result.study_key!r} != {expected_study_key!r}"
        )
    missing = sorted(set(DISEASE_LABELS) - set(label_contexts))
    unexpected = sorted(set(label_contexts) - set(DISEASE_LABELS))
    if missing or unexpected:
        raise FusionProposalValidationError(
            "label_contexts must contain exactly the canonical labels; "
            f"missing={missing}, unexpected={unexpected}"
        )
    known_case_ids = set(evidence_by_case)
    for proposal in result.proposals:
        context = label_contexts[proposal.label]
        if proposal.current_status is not context.vision_status:
            raise FusionProposalValidationError(
                f"{proposal.label} current_status does not match vision status"
            )
        if context.allowed_actions and proposal.action not in context.allowed_actions:
            allowed = [action.value for action in context.allowed_actions]
            raise FusionProposalValidationError(
                f"{proposal.label} action={proposal.action.value!r} is not allowed "
                f"by weighted consensus; allowed={allowed}"
            )
        referenced = (
            set(proposal.supporting_case_ids)
            | set(proposal.contradicting_case_ids)
            | ({proposal.evidence_case_id} if proposal.evidence_case_id else set())
        )
        unknown = sorted(referenced - known_case_ids)
        if unknown:
            raise FusionProposalValidationError(
                f"{proposal.label} references unknown case IDs: {unknown}"
            )
        evidence_status = _validate_primary_evidence(
            proposal, evidence_by_case=evidence_by_case
        )
        _validate_action_transition(proposal, context, evidence_status)


def _validate_primary_evidence(
    proposal: LabelFusionProposal,
    *,
    evidence_by_case: Mapping[str, ReportEvidenceExtraction],
) -> LabelStatus | None:
    if not proposal.evidence_case_id:
        return None
    item = evidence_by_case[proposal.evidence_case_id].label_map()[proposal.label]
    if (
        proposal.evidence_quote != item.evidence_quote
        or proposal.source_section is not item.source_section
    ):
        raise FusionProposalValidationError(
            f"{proposal.label} evidence must exactly match its retrieved case"
        )
    return item.status


def _validate_action_transition(
    proposal: LabelFusionProposal,
    context: FusionProposalLabelContext,
    evidence_status: LabelStatus | None,
) -> None:
    if proposal.action is FusionProposalAction.KEEP:
        if proposal.proposed_status is not proposal.current_status:
            raise FusionProposalValidationError(
                f"{proposal.label} keep must preserve current_status"
            )
        return
    if proposal.action is FusionProposalAction.PROMOTE:
        valid = (
            proposal.current_status is LabelStatus.ABSENT
            and proposal.proposed_status is LabelStatus.PRESENT
            and evidence_status is LabelStatus.PRESENT
            and context.positive_count > 0
        )
    elif proposal.action is FusionProposalAction.DEMOTE:
        valid = (
            proposal.current_status is LabelStatus.PRESENT
            and proposal.proposed_status is LabelStatus.ABSENT
            and evidence_status is LabelStatus.ABSENT
            and context.negative_count > 0
        )
    elif proposal.action is FusionProposalAction.UNCERTAIN:
        mixed = context.positive_count > 0 and context.negative_count > 0
        valid = proposal.proposed_status is LabelStatus.UNCERTAIN and (
            evidence_status is LabelStatus.UNCERTAIN or mixed
        )
    else:
        raise FusionProposalValidationError(
            f"Unsupported proposal action: {proposal.action!r}"
        )
    if not valid:
        raise FusionProposalValidationError(
            f"{proposal.label} action={proposal.action.value!r} is inconsistent "
            "with vision status or retrieved evidence"
        )


def validate_case_ids_unique(case_ids: Sequence[str]) -> None:
    """Reject duplicated/blank retrieved cases before building a prompt."""
    normalized = [str(case_id).strip() for case_id in case_ids]
    if any(not case_id for case_id in normalized):
        raise FusionProposalValidationError("Retrieved case IDs must be non-empty")
    if len(set(normalized)) != len(normalized):
        raise FusionProposalValidationError("Retrieved case IDs must be unique")
