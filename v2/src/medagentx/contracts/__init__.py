"""Stable serialization contracts for MEDAGENT-X outputs.

Exports are loaded lazily so a lightweight contract does not import the vision
stack and its optional runtime dependencies.
"""

from __future__ import annotations

from importlib import import_module
from typing import Any


_EXPORT_MODULES = {
    "FUSION_PROPOSAL_RESPONSE_SCHEMA": "fusion_proposal",
    "FusionProposalAction": "fusion_proposal",
    "FusionProposalConfidence": "fusion_proposal",
    "FusionProposalEvidenceCase": "fusion_proposal",
    "FusionProposalLabelContext": "fusion_proposal",
    "FusionProposalResult": "fusion_proposal",
    "FusionProposalValidationError": "fusion_proposal",
    "LabelFusionProposal": "fusion_proposal",
    "parse_fusion_proposal_payload": "fusion_proposal",
    "validate_case_ids_unique": "fusion_proposal",
    "validate_fusion_proposal_guardrails": "fusion_proposal",
    "EVIDENCE_VERIFICATION_COLUMNS": "evidence_verification",
    "EvidenceVerificationRow": "evidence_verification",
    "evidence_snippet_to_dict": "evidence_verification",
    "label_verification_to_detail": "evidence_verification",
    "labeled_evidence_snippet_to_dict": "evidence_verification",
    "study_verification_to_json_dict": "evidence_verification",
    "study_verification_to_row": "evidence_verification",
    "study_verifications_to_csv_rows": "evidence_verification",
    "FUSION_LLM_REVIEW_SCHEMA": "label_fusion",
    "FusionChangedLabelContext": "label_fusion",
    "FusionEvidenceAssessment": "label_fusion",
    "FusionLabelReview": "label_fusion",
    "FusionLLMReviewResult": "label_fusion",
    "FusionReviewAction": "label_fusion",
    "FusionReviewConfidence": "label_fusion",
    "FusionReviewValidationError": "label_fusion",
    "parse_fusion_llm_review_payload": "label_fusion",
    "validate_fusion_review_guardrails": "label_fusion",
    "EVIDENCE_VERIFICATION_LLM_REVIEW_SCHEMA": "evidence_verification_llm",
    "EvidenceReviewAssessment": "evidence_verification_llm",
    "EvidenceReviewConfidence": "evidence_verification_llm",
    "EvidenceReviewSupportLevel": "evidence_verification_llm",
    "EvidenceVerificationLabelContext": "evidence_verification_llm",
    "EvidenceVerificationLabelReview": "evidence_verification_llm",
    "EvidenceVerificationLLMReviewResult": "evidence_verification_llm",
    "EvidenceVerificationReviewValidationError": "evidence_verification_llm",
    "parse_evidence_verification_llm_review_payload": "evidence_verification_llm",
    "validate_evidence_verification_review_guardrails": "evidence_verification_llm",
}

__all__ = list(_EXPORT_MODULES)


def __getattr__(name: str) -> Any:
    module_name = _EXPORT_MODULES.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = import_module(f"{__name__}.{module_name}")
    value = getattr(module, name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
