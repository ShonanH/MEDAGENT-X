"""Strict contracts for LLM extraction of evidence from one radiology report."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping

from medagentx.labels.constants import DISEASE_LABELS
from medagentx.labels.statuses import LabelStatus


class ReportEvidenceValidationError(ValueError):
    """Raised when an LLM report-evidence response violates the contract."""


class ReportEvidenceCertainty(str, Enum):
    """How certain the extractor is about a label assessment."""

    LOW = "low"
    MODERATE = "moderate"
    HIGH = "high"


class ReportSection(str, Enum):
    """Report section containing the quoted evidence."""

    FINDINGS = "findings"
    IMPRESSION = "impression"
    NONE = "none"


@dataclass(frozen=True)
class ReportLabelEvidence:
    """One disease-label assessment extracted from a single report."""

    label: str
    status: LabelStatus
    certainty: ReportEvidenceCertainty
    evidence_quote: str
    source_section: ReportSection

    def __post_init__(self) -> None:
        if self.label not in DISEASE_LABELS:
            raise ValueError(f"Unsupported report-evidence label: {self.label!r}")

        quote = self.evidence_quote.strip()
        if self.status is LabelStatus.UNMENTIONED:
            if quote:
                raise ValueError("Unmentioned labels must have an empty evidence quote")
            if self.source_section is not ReportSection.NONE:
                raise ValueError("Unmentioned labels must use source_section='none'")
        else:
            if not quote:
                raise ValueError(
                    f"{self.status.value} labels require a non-empty evidence quote"
                )
            if self.source_section is ReportSection.NONE:
                raise ValueError(
                    f"{self.status.value} labels require findings or impression"
                )


@dataclass(frozen=True)
class ReportEvidenceExtraction:
    """Complete canonical evidence extraction for all 12 disease labels."""

    labels: tuple[ReportLabelEvidence, ...]

    def __post_init__(self) -> None:
        actual = [item.label for item in self.labels]
        missing = sorted(set(DISEASE_LABELS) - set(actual))
        unexpected = sorted(set(actual) - set(DISEASE_LABELS))
        duplicates = sorted({label for label in actual if actual.count(label) > 1})
        if missing or unexpected or duplicates or len(actual) != len(DISEASE_LABELS):
            raise ValueError(
                "Report evidence must contain each disease label exactly once; "
                f"missing={missing}, unexpected={unexpected}, duplicates={duplicates}"
            )

    def label_map(self) -> dict[str, ReportLabelEvidence]:
        """Return evidence keyed by canonical disease label."""
        return {item.label: item for item in self.labels}


@dataclass(frozen=True)
class EvidenceQuoteIssue:
    """A quote that cannot be traced to the declared source section."""

    label: str
    source_section: ReportSection
    evidence_quote: str
    reason: str


REPORT_EVIDENCE_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["labels"],
    "properties": {
        "labels": {
            "type": "array",
            "minItems": len(DISEASE_LABELS),
            "maxItems": len(DISEASE_LABELS),
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "label",
                    "status",
                    "certainty",
                    "evidence_quote",
                    "source_section",
                ],
                "properties": {
                    "label": {"type": "string", "enum": list(DISEASE_LABELS)},
                    "status": {
                        "type": "string",
                        "enum": [item.value for item in LabelStatus],
                    },
                    "certainty": {
                        "type": "string",
                        "enum": [item.value for item in ReportEvidenceCertainty],
                    },
                    "evidence_quote": {"type": "string"},
                    "source_section": {
                        "type": "string",
                        "enum": [item.value for item in ReportSection],
                    },
                },
            },
        }
    },
}


_ROOT_FIELDS = {"labels"}
_LABEL_FIELDS = {
    "label",
    "status",
    "certainty",
    "evidence_quote",
    "source_section",
}


def _require_exact_fields(
    payload: Mapping[str, Any],
    expected: set[str],
    context: str,
) -> None:
    missing = sorted(expected - set(payload))
    unexpected = sorted(set(payload) - expected)
    if missing or unexpected:
        raise ReportEvidenceValidationError(
            f"{context} fields do not match schema; "
            f"missing={missing}, unexpected={unexpected}"
        )


def parse_report_evidence_payload(
    payload: Mapping[str, Any],
) -> ReportEvidenceExtraction:
    """Parse a raw LLM JSON object into a canonical extraction result."""
    if not isinstance(payload, Mapping):
        raise ReportEvidenceValidationError("Report evidence response must be an object")
    _require_exact_fields(payload, _ROOT_FIELDS, "response")

    raw_labels = payload.get("labels")
    if not isinstance(raw_labels, list):
        raise ReportEvidenceValidationError("labels must be a list")

    parsed: list[ReportLabelEvidence] = []
    for index, item in enumerate(raw_labels):
        if not isinstance(item, Mapping):
            raise ReportEvidenceValidationError(f"labels[{index}] must be an object")
        _require_exact_fields(item, _LABEL_FIELDS, f"labels[{index}]")
        try:
            parsed.append(
                ReportLabelEvidence(
                    label=str(item["label"]).strip(),
                    status=LabelStatus(str(item["status"]).strip().lower()),
                    certainty=ReportEvidenceCertainty(
                        str(item["certainty"]).strip().lower()
                    ),
                    evidence_quote=str(item["evidence_quote"]).strip(),
                    source_section=ReportSection(
                        str(item["source_section"]).strip().lower()
                    ),
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ReportEvidenceValidationError(
                f"labels[{index}] has an invalid value: {exc}"
            ) from exc

    try:
        by_label = {item.label: item for item in parsed}
        extraction = ReportEvidenceExtraction(
            labels=tuple(by_label[label] for label in DISEASE_LABELS)
        )
    except (KeyError, ValueError) as exc:
        raise ReportEvidenceValidationError(str(exc)) from exc

    if len(by_label) != len(parsed):
        raise ReportEvidenceValidationError("Report evidence contains duplicate labels")
    return extraction


def _normalize_for_quote_match(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", str(value or ""))
    return re.sub(r"\s+", " ", normalized).strip().casefold()


def validate_evidence_quotes(
    extraction: ReportEvidenceExtraction,
    *,
    section_findings: str,
    section_impression: str,
) -> tuple[EvidenceQuoteIssue, ...]:
    """Return every non-verbatim or incorrectly attributed evidence quote."""
    section_text = {
        ReportSection.FINDINGS: _normalize_for_quote_match(section_findings),
        ReportSection.IMPRESSION: _normalize_for_quote_match(section_impression),
    }
    issues: list[EvidenceQuoteIssue] = []
    for item in extraction.labels:
        if item.status is LabelStatus.UNMENTIONED:
            continue
        quote = _normalize_for_quote_match(item.evidence_quote)
        source = section_text[item.source_section]
        if quote not in source:
            issues.append(
                EvidenceQuoteIssue(
                    label=item.label,
                    source_section=item.source_section,
                    evidence_quote=item.evidence_quote,
                    reason="quote_not_found_in_declared_section",
                )
            )
    return tuple(issues)


_HEDGE_PATTERN = re.compile(
    r"\b(?:possible|possibly|probable|probably|likely|unlikely|may|might|could)\b"
    r"|\b(?:cannot|can't|difficult\s+to)\s+exclude\b"
    r"|\b(?:suspicious\s+for|suggestive\s+of)\b",
    flags=re.IGNORECASE,
)

_LABEL_MENTION_PATTERNS = {
    "Atelectasis": re.compile(r"\batelect\w*", re.IGNORECASE),
    "Cardiomegaly": re.compile(r"\bcardiomegal\w*|\benlarged heart\b", re.IGNORECASE),
    "Consolidation": re.compile(r"\bconsolidat\w*", re.IGNORECASE),
    "Edema": re.compile(r"\bedema\w*", re.IGNORECASE),
    "Pleural Effusion": re.compile(r"\beffusion\w*", re.IGNORECASE),
    "Pneumonia": re.compile(r"\bpneumoni\w*", re.IGNORECASE),
    "Pneumothorax": re.compile(r"\bpneumothora\w*", re.IGNORECASE),
    "Fracture": re.compile(r"\bfractur\w*", re.IGNORECASE),
    "Lung Lesion": re.compile(r"\b(?:nodule|mass|lesion)s?\b", re.IGNORECASE),
    "Lung Opacity": re.compile(r"\bopacit\w*|\binfiltrat\w*", re.IGNORECASE),
    "Enlarged Cardiomediastinum": re.compile(
        r"\bcardiomediastin\w*|\bwidened mediastin\w*", re.IGNORECASE
    ),
    "Pleural Other": re.compile(
        r"\bpleural\s+(?:thicken\w*|plaque\w*|calcif\w*)", re.IGNORECASE
    ),
}

_DISJUNCTIVE_FINDINGS_PATTERN = re.compile(
    r"\b(?:atelect\w*|consolidat\w*|edema\w*|effusion\w*|pneumoni\w*|"
    r"pneumothora\w*|fractur\w*|nodule|mass|lesion|opacit\w*|infiltrat\w*)\b"
    r"\s+or\s+"
    r"\b(?:atelect\w*|consolidat\w*|edema\w*|effusion\w*|pneumoni\w*|"
    r"pneumothora\w*|fractur\w*|nodule|mass|lesion|opacit\w*|infiltrat\w*)\b",
    re.IGNORECASE,
)
_NEGATION_PATTERN = re.compile(
    r"\b(?:no|without|absence\s+of|negative\s+for)\b", re.IGNORECASE
)


def evidence_quote_is_explicitly_hedged(label: str, quote: str) -> bool:
    """Detect a hedge close enough before the named target to govern it."""
    target_pattern = _LABEL_MENTION_PATTERNS.get(label)
    if target_pattern is None:
        return False
    for target in target_pattern.finditer(str(quote)):
        for disjunction in _DISJUNCTIVE_FINDINGS_PATTERN.finditer(str(quote)):
            if disjunction.start() <= target.start() < disjunction.end():
                prefix = str(quote)[max(0, disjunction.start() - 32) : disjunction.start()]
                if not _NEGATION_PATTERN.search(prefix):
                    return True
        prefix = str(quote)[max(0, target.start() - 72) : target.start()]
        hedge_matches = list(_HEDGE_PATTERN.finditer(prefix))
        if hedge_matches and target.start() - max(0, target.start() - 72) - hedge_matches[-1].end() <= 48:
            return True
    return False


def validate_evidence_semantics(
    extraction: ReportEvidenceExtraction,
) -> tuple[EvidenceQuoteIssue, ...]:
    """Reject deterministic polarity errors caused by explicit hedge language."""
    issues: list[EvidenceQuoteIssue] = []
    for item in extraction.labels:
        if item.status not in {LabelStatus.PRESENT, LabelStatus.ABSENT}:
            continue
        if evidence_quote_is_explicitly_hedged(item.label, item.evidence_quote):
            issues.append(
                EvidenceQuoteIssue(
                    label=item.label,
                    source_section=item.source_section,
                    evidence_quote=item.evidence_quote,
                    reason="hedged_evidence_must_be_uncertain",
                )
            )
    return tuple(issues)
