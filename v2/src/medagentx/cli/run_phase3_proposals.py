"""Run a validation-only Phase 3 proposal pilot with retrieved report evidence."""

from __future__ import annotations

import argparse
import copy
import json
import re
import unicodedata
from pathlib import Path
from typing import Any

from medagentx.agents.fusion_proposal import (
    FUSION_VOTING_POLICY_VERSION,
    MIN_DIRECTIONAL_SUPPORT_CASES,
    MIN_DOMINANT_WEIGHT_SHARE,
    REQUIRED_RETRIEVAL_TOP_K,
    FusionProposalAgent,
    sort_retrieved_cases,
)
from medagentx.contracts.fusion_proposal import FusionProposalEvidenceCase
from medagentx.contracts.report_evidence import (
    REPORT_EVIDENCE_RESPONSE_SCHEMA,
    ReportEvidenceExtraction,
    evidence_quote_is_explicitly_hedged,
    parse_report_evidence_payload,
    validate_evidence_semantics,
    validate_evidence_quotes,
)
from medagentx.llm.report_evidence_runner import (
    normalize_report_evidence_response,
    select_repair_candidate,
)
from medagentx.reasoning.report_evidence_extraction import (
    report_evidence_repair_user_prompt,
    report_evidence_system_prompt,
    report_evidence_user_prompt,
)


class EvidenceExtractionFailure(ValueError):
    """Evidence failure carrying the untouched model response for audit."""

    def __init__(self, message: str, audit: dict[str, Any]) -> None:
        super().__init__(message)
        self.audit = audit


def build_parser() -> argparse.ArgumentParser:
    from medagentx.retrieval.constants import DEFAULT_COLLECTION_NAME

    parser = argparse.ArgumentParser(
        description="Run Phase 3 proposals on validation data."
    )
    parser.add_argument("--vision-outputs-cache", type=Path, required=True)
    parser.add_argument("--vector-db-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--collection-name", default=DEFAULT_COLLECTION_NAME)
    parser.add_argument(
        "--retrieval-top-k",
        type=int,
        default=REQUIRED_RETRIEVAL_TOP_K,
        help="Locked Phase 3 policy requires exactly five retrieved cases.",
    )
    parser.add_argument("--max-studies", type=int, default=5)
    parser.add_argument(
        "--start-index",
        type=int,
        default=0,
        help=(
            "Zero-based validation-study offset. Use with --max-studies to "
            "resume into a new output directory without repeating completed studies."
        ),
    )
    parser.add_argument("--model-id", default="google/medgemma-1.5-4b-it")
    parser.add_argument("--model-revision", default=None)
    parser.add_argument("--device", default="cuda")
    parser.add_argument("--dtype", choices=("bfloat16", "float16"), default="bfloat16")
    parser.add_argument(
        "--attention-implementation", choices=("eager", "sdpa"), default="eager"
    )
    parser.add_argument("--max-new-tokens", type=int, default=3072)
    parser.add_argument("--model-cache-dir", type=Path, default=None)
    parser.add_argument(
        "--phase2-extractions-jsonl",
        type=Path,
        default=None,
        help="Validated Phase 2 extractions to reuse before calling MedGemma.",
    )
    parser.add_argument("--evidence-max-attempts", type=int, default=2)
    return parser


def validate_phase3_run_parameters(
    *,
    retrieval_top_k: int,
    max_studies: int,
    evidence_max_attempts: int,
    start_index: int = 0,
) -> None:
    """Fail before model loading when the locked Phase 3 policy is violated."""
    if max_studies <= 0 or evidence_max_attempts <= 0:
        raise ValueError("max-studies and evidence-max-attempts must be positive")
    if start_index < 0:
        raise ValueError("start-index must be zero or greater")
    if retrieval_top_k != REQUIRED_RETRIEVAL_TOP_K:
        raise ValueError(
            "Phase 3 weighted voting requires --retrieval-top-k "
            f"{REQUIRED_RETRIEVAL_TOP_K}; got {retrieval_top_k}"
        )


def split_retrieval_document(document: str) -> tuple[str, str]:
    """Reverse the locked `Findings`/`Impression` retrieval document format."""
    findings = impression = ""
    for block in str(document).split("\n\n"):
        cleaned = block.strip()
        prefix, separator, value = cleaned.partition(":")
        if not separator:
            continue
        if prefix.strip().casefold() == "findings":
            findings = value.strip()
        elif prefix.strip().casefold() == "impression":
            impression = value.strip()
    if not findings and not impression:
        raise ValueError("Retrieved document has no Findings or Impression section")
    return findings, impression


def _normalize_quote_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", str(value or ""))
    return re.sub(r"\s+", " ", normalized).strip().casefold()


def restore_missing_source_sections(
    payload: dict[str, Any], *, findings: str, impression: str
) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Restore only an omitted section that one exact quote uniquely identifies."""
    repaired = copy.deepcopy(payload)
    transformations: list[str] = []
    sections = {
        "findings": _normalize_quote_text(findings),
        "impression": _normalize_quote_text(impression),
    }
    labels = repaired.get("labels")
    if not isinstance(labels, list):
        return repaired, ()
    for item in labels:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status", "")).casefold()
        raw_quote = item.get("evidence_quote")
        quote_missing = raw_quote is None or not str(raw_quote).strip()
        if status == "unmentioned":
            source = str(item.get("source_section", "")).casefold()
            if not quote_missing or source != "none":
                item["evidence_quote"] = ""
                item["source_section"] = "none"
                transformations.append(
                    f"cleared_unmentioned_evidence:{item.get('label', '')}"
                )
            elif raw_quote is None:
                item["evidence_quote"] = ""
            continue
        if quote_missing:
            item["status"] = "unmentioned"
            item["evidence_quote"] = ""
            item["source_section"] = "none"
            transformations.append(
                f"downgraded_unsupported_{status}_to_unmentioned:"
                f"{item.get('label', '')}"
            )
            continue
        if str(item.get("source_section", "")).casefold() != "none":
            continue
        quote = _normalize_quote_text(str(raw_quote))
        matches = [name for name, text in sections.items() if quote in text]
        if len(matches) == 1:
            item["source_section"] = matches[0]
            transformations.append(
                f"restored_source_section:{item.get('label', '')}:{matches[0]}"
            )
    return repaired, tuple(transformations)


def normalize_unsafe_evidence_values(
    payload: dict[str, Any], *, findings: str, impression: str
) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Apply only conservative repairs: uncertain or unmentioned, never present/absent."""
    repaired = copy.deepcopy(payload)
    transformations: list[str] = []
    sections = {
        "findings": _normalize_quote_text(findings),
        "impression": _normalize_quote_text(impression),
    }
    labels = repaired.get("labels")
    if not isinstance(labels, list):
        return repaired, ()
    for item in labels:
        if not isinstance(item, dict):
            continue
        label = str(item.get("label", ""))
        status = str(item.get("status", "")).casefold()
        if status == "unmentioned":
            certainty = str(item.get("certainty", "")).strip().casefold()
            if certainty not in {"low", "moderate", "high"}:
                item["certainty"] = "low"
                transformations.append(
                    f"normalized_unmentioned_certainty_to_low:{label}"
                )
            continue
        quote = str(item.get("evidence_quote") or "")
        source = str(item.get("source_section", "")).casefold()
        if (
            source not in sections
            or _normalize_quote_text(quote) not in sections[source]
        ):
            item["status"] = "unmentioned"
            item["evidence_quote"] = ""
            item["source_section"] = "none"
            transformations.append(f"downgraded_nonverbatim_to_unmentioned:{label}")
            continue
        if status in {"present", "absent"} and evidence_quote_is_explicitly_hedged(
            label, quote
        ):
            item["status"] = "uncertain"
            transformations.append(f"corrected_hedged_status_to_uncertain:{label}")
    return repaired, tuple(transformations)


def _parse_and_validate_evidence(
    candidate_text: str, *, findings: str, impression: str
) -> tuple[ReportEvidenceExtraction, tuple[str, ...]]:
    payload = json.loads(candidate_text)
    if not isinstance(payload, dict):
        raise ValueError("Phase 2 evidence response root must be an object")
    payload, section_repairs = restore_missing_source_sections(
        payload, findings=findings, impression=impression
    )
    payload, safety_repairs = normalize_unsafe_evidence_values(
        payload, findings=findings, impression=impression
    )
    extraction = parse_report_evidence_payload(payload)
    issues = [
        *validate_evidence_quotes(
            extraction,
            section_findings=findings,
            section_impression=impression,
        ),
        *validate_evidence_semantics(extraction),
    ]
    if issues:
        raise ValueError(
            "Evidence validation failed: "
            + ", ".join(f"{item.label}:{item.reason}" for item in issues)
        )
    return extraction, (*section_repairs, *safety_repairs)


def load_phase2_evidence_cache(path: Path) -> dict[str, ReportEvidenceExtraction]:
    """Load only contract-valid Phase 2 JSONL rows, keyed by study identifier."""
    loaded: dict[str, ReportEvidenceExtraction] = {}
    with Path(path).open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            row = json.loads(line)
            study_key = str(row.get("study_key") or row.get("case_id") or "").strip()
            labels = row.get("labels")
            if not study_key or not isinstance(labels, list):
                continue
            try:
                loaded[study_key] = parse_report_evidence_payload({"labels": labels})
            except Exception as exc:
                raise ValueError(
                    f"Invalid Phase 2 cache row {line_number} for {study_key}: {exc}"
                ) from exc
    return loaded


def _extract_evidence(
    backend: Any,
    *,
    case_id: str,
    document: str,
    max_attempts: int = 2,
) -> tuple[ReportEvidenceExtraction, dict[str, Any]]:
    if max_attempts <= 0:
        raise ValueError("max_attempts must be positive")
    findings, impression = split_retrieval_document(document)
    audit: dict[str, Any] = {
        "case_id": case_id,
        "section_findings": findings,
        "section_impression": impression,
        "attempts": [],
    }
    previous_candidate = ""
    last_error: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        user_prompt = (
            report_evidence_user_prompt(
                study_key=case_id,
                section_findings=findings,
                section_impression=impression,
            )
            if attempt == 1
            else report_evidence_repair_user_prompt(
                study_key=case_id,
                section_findings=findings,
                section_impression=impression,
                invalid_response=previous_candidate,
                validation_error=str(last_error),
            )
        )
        try:
            response = backend.generate(
                system_prompt=report_evidence_system_prompt(),
                user_prompt=user_prompt,
                response_schema=REPORT_EVIDENCE_RESPONSE_SCHEMA,
            )
        except Exception as exc:
            last_error = exc
            audit["attempts"].append(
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
        normalized = normalize_report_evidence_response(str(response.raw_text))
        attempt_audit: dict[str, Any] = {
            "attempt": attempt,
            "prompt_kind": "initial" if attempt == 1 else "repair",
            "raw_response": str(response.raw_text),
            "response_transformations": list(normalized.transformations),
            "backend_metadata": dict(response.metadata),
        }
        audit["attempts"].append(attempt_audit)
        audit.update(
            {
                "raw_response": str(response.raw_text),
                "response_transformations": list(normalized.transformations),
                "backend_metadata": dict(response.metadata),
            }
        )
        try:
            extraction, section_repairs = _parse_and_validate_evidence(
                normalized.candidate_text,
                findings=findings,
                impression=impression,
            )
            audit["response_transformations"].extend(section_repairs)
            attempt_audit["response_transformations"].extend(section_repairs)
        except Exception as exc:
            last_error = exc
            attempt_audit.update(
                {
                    "validation_succeeded": False,
                    "error_type": type(exc).__name__,
                    "error_message": str(exc),
                }
            )
            previous_candidate, _ = select_repair_candidate(normalized)
            continue
        attempt_audit["validation_succeeded"] = True
        audit.update(
            {
                "validation_succeeded": True,
                "labels": [
                    {
                        "label": item.label,
                        "status": item.status.value,
                        "certainty": item.certainty.value,
                        "evidence_quote": item.evidence_quote,
                        "source_section": item.source_section.value,
                    }
                    for item in extraction.labels
                ],
            }
        )
        return extraction, audit

    assert last_error is not None
    audit.update(
        {
            "validation_succeeded": False,
            "error_type": type(last_error).__name__,
            "error_message": str(last_error),
        }
    )
    raise EvidenceExtractionFailure(str(last_error), audit) from last_error


def _append_jsonl(path: Path, payload: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")


def _proposal_payload(
    result: Any, cases: list[FusionProposalEvidenceCase]
) -> dict[str, Any]:
    cases = list(sort_retrieved_cases(cases))
    return {
        "study_key": result.study_key,
        "raw_llm_valid": result.raw_llm_valid,
        "llm_succeeded": result.llm_succeeded,
        "reconciled_succeeded": result.llm_succeeded,
        "fallback_used": result.fallback_used,
        "failure_reason": result.failure_reason,
        "retrieved_cases": [
            {
                "rank": rank,
                "case_id": case.case_id,
                "similarity": case.similarity,
            }
            for rank, case in enumerate(cases, start=1)
        ],
        "label_contexts": [
            {
                "label": label,
                "vision_status": context.vision_status.value,
                "vision_score": context.vision_score,
                "vision_threshold": context.vision_threshold,
                "positive_count": context.positive_count,
                "negative_count": context.negative_count,
                "uncertain_count": context.uncertain_count,
                "unmentioned_count": context.unmentioned_count,
                "positive_weight": context.positive_weight,
                "negative_weight": context.negative_weight,
                "uncertain_weight": context.uncertain_weight,
                "informative_weight": context.informative_weight,
                "dominant_weight_share": context.dominant_weight_share,
                "consensus_status": context.consensus_status,
                "allowed_actions": [action.value for action in context.allowed_actions],
            }
            for label, context in result.label_contexts.items()
        ],
        "proposals": [
            {
                "label": item.label,
                "initial_llm_action": result.initial_llm_actions.get(item.label, ""),
                "initial_llm_action_allowed": result.initial_llm_actions.get(
                    item.label, ""
                )
                in {
                    action.value
                    for action in result.label_contexts[item.label].allowed_actions
                },
                "action": item.action.value,
                "current_status": item.current_status.value,
                "proposed_status": item.proposed_status.value,
                "confidence": item.confidence.value,
                "evidence_case_id": item.evidence_case_id,
                "evidence_quote": item.evidence_quote,
                "source_section": item.source_section.value,
                "supporting_case_ids": list(item.supporting_case_ids),
                "contradicting_case_ids": list(item.contradicting_case_ids),
                "rationale": item.rationale,
            }
            for item in result.final_proposal.proposals
        ],
        "raw_response": result.raw_response,
        "response_transformations": list(result.response_transformations),
        "backend_metadata": dict(result.backend_metadata),
        "attempt_audits": [dict(item) for item in result.attempt_audits],
        "deterministic_action_override_count": sum(
            value.startswith("deterministic_action_override:")
            for value in result.response_transformations
        ),
    }


def main(argv: list[str] | None = None) -> int:
    from medagentx.reasoning.retrieve import (
        open_retrieval_collection,
        retrieve_similar_reports,
    )
    from medagentx.reasoning.vision_adapter import fusion_vision_inputs
    from medagentx.vision.inference_output import load_vision_study_outputs

    args = build_parser().parse_args(argv)
    validate_phase3_run_parameters(
        retrieval_top_k=args.retrieval_top_k,
        max_studies=args.max_studies,
        evidence_max_attempts=args.evidence_max_attempts,
        start_index=args.start_index,
    )
    outputs, vision_metadata = load_vision_study_outputs(args.vision_outputs_cache)
    validation = [
        item for item in outputs if item.split.casefold() in {"val", "validation"}
    ]
    if not validation:
        raise ValueError("Vision cache contains no validation studies")
    selected = validation[args.start_index : args.start_index + args.max_studies]
    if not selected:
        raise ValueError(
            f"start-index {args.start_index} is outside the validation cohort "
            f"of {len(validation)} studies"
        )

    from medagentx.llm.medgemma import TransformersMedGemmaReportEvidenceBackend

    backend = TransformersMedGemmaReportEvidenceBackend(
        model_id=args.model_id,
        revision=args.model_revision,
        device=args.device,
        dtype=args.dtype,
        attention_implementation=args.attention_implementation,
        max_new_tokens=args.max_new_tokens,
        cache_dir=args.model_cache_dir,
    )
    agent = FusionProposalAgent(backend=backend)
    collection = open_retrieval_collection(
        args.vector_db_dir, collection_name=args.collection_name
    )
    args.output_dir.mkdir(parents=True, exist_ok=False)
    evidence_path = args.output_dir / "phase3_retrieved_evidence.jsonl"
    proposal_path = args.output_dir / "phase3_proposals.jsonl"
    failure_path = args.output_dir / "phase3_failures.jsonl"
    evidence_cache = (
        load_phase2_evidence_cache(args.phase2_extractions_jsonl)
        if args.phase2_extractions_jsonl is not None
        else {}
    )
    precomputed_case_ids = set(evidence_cache)

    succeeded = 0
    raw_llm_proposals_accepted = 0
    deterministic_action_overrides = 0
    invalid_initial_llm_actions = 0
    for index, output in enumerate(selected, start=1):
        try:
            neighbors = retrieve_similar_reports(
                collection, output, top_k=args.retrieval_top_k
            )
            neighbors = sorted(
                neighbors,
                key=lambda neighbor: (
                    -float(neighbor.similarity),
                    neighbor.study_key,
                ),
            )
            if len(neighbors) != REQUIRED_RETRIEVAL_TOP_K:
                raise ValueError(
                    "Retrieval returned "
                    f"{len(neighbors)} cases; expected {REQUIRED_RETRIEVAL_TOP_K}"
                )
            cases: list[FusionProposalEvidenceCase] = []
            for neighbor in neighbors:
                extraction = evidence_cache.get(neighbor.study_key)
                if extraction is not None:
                    findings, impression = split_retrieval_document(neighbor.document)
                    cache_issues = (
                        *validate_evidence_quotes(
                            extraction,
                            section_findings=findings,
                            section_impression=impression,
                        ),
                        *validate_evidence_semantics(extraction),
                    )
                    if cache_issues:
                        _append_jsonl(
                            evidence_path,
                            {
                                "case_id": neighbor.study_key,
                                "source": "phase2_cache",
                                "validation_succeeded": False,
                                "error_message": ", ".join(
                                    f"{item.label}:{item.reason}"
                                    for item in cache_issues
                                ),
                            },
                        )
                        evidence_cache.pop(neighbor.study_key, None)
                        extraction = None
                if extraction is None:
                    try:
                        extraction, audit = _extract_evidence(
                            backend,
                            case_id=neighbor.study_key,
                            document=neighbor.document,
                            max_attempts=args.evidence_max_attempts,
                        )
                    except EvidenceExtractionFailure as exc:
                        _append_jsonl(evidence_path, exc.audit)
                        raise
                    evidence_cache[neighbor.study_key] = extraction
                    _append_jsonl(evidence_path, audit)
                cases.append(
                    FusionProposalEvidenceCase(
                        case_id=neighbor.study_key,
                        similarity=neighbor.similarity,
                        report_text=neighbor.document,
                        evidence=extraction,
                    )
                )
            cases = list(sort_retrieved_cases(cases))
            result = agent.propose(
                study_key=output.study_key,
                vision_predictions=fusion_vision_inputs(output),
                retrieved_cases=cases,
            )
            _append_jsonl(proposal_path, _proposal_payload(result, cases))
            succeeded += int(result.llm_succeeded)
            study_overrides = sum(
                value.startswith("deterministic_action_override:")
                for value in result.response_transformations
            )
            deterministic_action_overrides += study_overrides
            invalid_initial_llm_actions += sum(
                result.initial_llm_actions.get(label, "")
                not in {action.value for action in context.allowed_actions}
                for label, context in result.label_contexts.items()
            )
            raw_llm_proposals_accepted += int(result.raw_llm_valid)
            print(
                f"[Phase3] {index}/{len(selected)} study={output.study_key} "
                f"proposal_valid={result.llm_succeeded}",
                flush=True,
            )
        except Exception as exc:
            _append_jsonl(
                failure_path,
                {
                    "study_key": output.study_key,
                    "error_type": type(exc).__name__,
                    "error_message": str(exc),
                },
            )
            print(f"[Phase3] {index}/{len(selected)} FAILED: {exc}", flush=True)

    manifest = {
        "experiment": "phase3_llm_proposal_pilot_v1",
        "policy_scope": "validation_only",
        "vision_outputs_cache": str(args.vision_outputs_cache),
        "vision_metadata": vision_metadata,
        "vector_db_dir": str(args.vector_db_dir),
        "requested_studies": len(selected),
        "validation_start_index": args.start_index,
        "validation_end_index_exclusive": args.start_index + len(selected),
        "valid_llm_proposals": raw_llm_proposals_accepted,
        "valid_reconciled_proposals": succeeded,
        "deterministic_action_overrides": deterministic_action_overrides,
        "invalid_initial_llm_actions": invalid_initial_llm_actions,
        "failed_or_fallback_studies": len(selected) - succeeded,
        "retrieval_top_k": args.retrieval_top_k,
        "fusion_voting_policy": {
            "version": FUSION_VOTING_POLICY_VERSION,
            "case_order": "similarity_descending",
            "minimum_directional_support_cases": MIN_DIRECTIONAL_SUPPORT_CASES,
            "minimum_dominant_weight_share": MIN_DOMINANT_WEIGHT_SHARE,
            "unmentioned_behavior": "abstain",
        },
        "phase2_extractions_jsonl": (
            str(args.phase2_extractions_jsonl)
            if args.phase2_extractions_jsonl is not None
            else None
        ),
        "precomputed_evidence_count": len(precomputed_case_ids),
        "evidence_max_attempts": args.evidence_max_attempts,
        "model_provenance": dict(backend.provenance),
    }
    (args.output_dir / "phase3_run_manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    )
    return 0 if succeeded == len(selected) else 2


if __name__ == "__main__":
    raise SystemExit(main())
