"""Agent implementations for MEDAGENT-X, loaded lazily by feature."""

from __future__ import annotations

from importlib import import_module
from typing import Any


_EXPORT_MODULES = {
    "EvidenceLevel": "evidence_verification",
    "EvidenceSnippet": "evidence_verification",
    "EvidenceVerificationAgent": "evidence_verification",
    "LabelVerificationResult": "evidence_verification",
    "LabeledEvidenceSnippet": "evidence_verification",
    "StudyEvidenceVerificationResult": "evidence_verification",
    "verify_study_evidence": "evidence_verification",
    "LabelFusionAgent": "label_fusion",
    "LabelFusionAgentResult": "label_fusion",
    "FusionProposalAgent": "fusion_proposal",
    "FusionProposalAgentResult": "fusion_proposal",
    "FusionProposalBackend": "fusion_proposal",
    "build_fusion_proposal_contexts": "fusion_proposal",
    "normalize_fusion_proposal_response": "fusion_proposal",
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
