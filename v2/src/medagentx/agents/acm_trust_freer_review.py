"""Audited gray-zone LLM decisions without the old confidence veto policy."""

from __future__ import annotations

import json
import re
import time
from typing import Any, Mapping, Protocol


POLICY_VERSION = "acm_trust_audited_gray_zone_editor_v1"
AUDIT_ONLY_POLICY_VERSION = "acm_trust_audited_gray_zone_editor_v2"
CITATION_FAILURES = frozenset({
    "citations-not-array",
    "changed-status-without-citation",
    "citation-not-object",
    "unknown-case-id",
    "empty-quote",
    "quote-not-in-report",
})


class FatalReviewBackendError(RuntimeError):
    """Stop a run when the persistent model service is unavailable."""

RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["decisions"],
    "properties": {
        "decisions": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["label", "final_status", "rationale", "citations"],
                "properties": {
                    "label": {"type": "string"},
                    "final_status": {
                        "type": "string",
                        "enum": ["present", "absent", "uncertain"],
                    },
                    "rationale": {"type": "string"},
                    "citations": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["case_id", "quote"],
                            "properties": {
                                "case_id": {"type": "string"},
                                "quote": {"type": "string"},
                            },
                        },
                    },
                },
            },
        }
    },
}

SYSTEM_PROMPT = (
    "You are the MEDAGENT-X evidence-based label editor. Decide the final "
    "status for every listed gray-zone finding. You may keep or change the "
    "deterministic result, including a finding the deterministic rule kept "
    "unchanged. Possible final statuses are present, absent, and uncertain. "
    "The reports are from visually similar TRAINING patients, not the target "
    "patient; they are indirect evidence and must not be treated as the target "
    "patient's report. Weigh the vision score, threshold, deterministic rule, "
    "and retrieved evidence. Give a concise label-specific rationale for "
    "every decision. For a status different from the deterministic result, "
    "cite at least one exact passage from a supplied case, with its case ID. "
    "Do not invent a case ID or quotation. Return only one JSON object matching "
    "the requested schema."
)

AUDIT_ONLY_SYSTEM_PROMPT = (
    "You are the MEDAGENT-X evidence-based label editor. Decide the final "
    "status for every listed gray-zone finding. You may keep or change the "
    "deterministic result, including a finding the deterministic rule kept "
    "unchanged. Possible final statuses are present, absent, and uncertain. "
    "The reports are from visually similar TRAINING patients, not the target "
    "patient; they are indirect evidence and must not be treated as the target "
    "patient's report. Weigh the vision score, threshold, deterministic rule, "
    "and retrieved evidence. Give a concise label-specific rationale for "
    "every decision. You may change a status based on your judgment even when "
    "you cannot cite an exact report passage; use an empty citations array in "
    "that case. When citing a report, provide its case ID and an exact passage "
    "from that report. Do not invent a case ID or quotation. Return only one "
    "JSON object matching the requested schema."
)


def policy_version(citation_policy: str) -> str:
    if citation_policy == "enforce":
        return POLICY_VERSION
    if citation_policy == "audit_only":
        return AUDIT_ONLY_POLICY_VERSION
    raise ValueError(f"Unknown citation policy: {citation_policy}")


def system_prompt(citation_policy: str) -> str:
    policy_version(citation_policy)
    return SYSTEM_PROMPT if citation_policy == "enforce" else AUDIT_ONLY_SYSTEM_PROMPT


class ReviewBackend(Protocol):
    def generate(
        self, *, system_prompt: str, user_prompt: str, response_schema: Mapping[str, Any]
    ) -> Any: ...


def _normalize_text(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip().casefold()


def _json_from_response(raw_text: str) -> dict[str, Any]:
    cleaned = raw_text.strip()
    for marker in ("<unused95>", "<end_of_turn>"):
        cleaned = cleaned.replace(marker, "")
    cleaned = cleaned.strip()
    if cleaned.startswith("```") and cleaned.endswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    payload = json.loads(cleaned)
    if not isinstance(payload, dict):
        raise ValueError("Reviewer response must be a JSON object")
    if not isinstance(payload.get("decisions"), list):
        raise ValueError("Reviewer response must contain a decisions array")
    return payload


def review_user_prompt(record: Mapping[str, Any]) -> str:
    eligible = [label for label in record["labels"] if label["in_gray_zone"]]
    payload = {
        "task": "Decide all and only these gray-zone findings for the target study.",
        "study_key": record["study_key"],
        "eligible_labels": eligible,
        "retrieved_cases": record["retrieved_cases"],
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _validate_one(
    decision: Any,
    *,
    expected_label: str,
    deterministic_status: str,
    documents: Mapping[str, str],
) -> tuple[bool, str]:
    if not isinstance(decision, dict):
        return False, "decision-not-object"
    if decision.get("label") != expected_label:
        return False, "label-mismatch"
    status = decision.get("final_status")
    if not isinstance(status, str) or status not in {"present", "absent", "uncertain"}:
        return False, "invalid-final-status"
    rationale = decision.get("rationale")
    if not isinstance(rationale, str) or not rationale.strip():
        return False, "missing-rationale"
    citations = decision.get("citations")
    if not isinstance(citations, list):
        return False, "citations-not-array"
    if status != deterministic_status and not citations:
        return False, "changed-status-without-citation"
    for citation in citations:
        if not isinstance(citation, dict):
            return False, "citation-not-object"
        case_id = citation.get("case_id")
        quote = citation.get("quote")
        if not isinstance(case_id, str) or case_id not in documents:
            return False, "unknown-case-id"
        if not isinstance(quote, str) or not quote.strip():
            return False, "empty-quote"
        if _normalize_text(quote) not in _normalize_text(documents[case_id]):
            return False, "quote-not-in-report"
    return True, "accepted"


def _decisions_with_fallbacks(
    record: Mapping[str, Any], payload: Mapping[str, Any] | None, *, citation_policy: str
) -> tuple[list[dict[str, Any]], list[str]]:
    eligible = [label for label in record["labels"] if label["in_gray_zone"]]
    documents = {
        case["case_id"]: case["report_text"] for case in record["retrieved_cases"]
    }
    raw_decisions = payload.get("decisions", []) if payload is not None else []
    by_label: dict[str, list[Any]] = {}
    unexpected: list[str] = []
    for item in raw_decisions:
        if not isinstance(item, dict):
            unexpected.append("non-object-decision")
            continue
        label_name = item.get("label")
        if not isinstance(label_name, str):
            unexpected.append("decision-without-label")
            continue
        by_label.setdefault(label_name, []).append(item)
    eligible_names = {label["label"] for label in eligible}
    unexpected.extend(
        f"unexpected-label:{name}" for name in by_label if name not in eligible_names
    )
    decisions = []
    for label in eligible:
        name = label["label"]
        candidates = by_label.get(name, [])
        if len(candidates) == 0:
            candidate = None
            valid, reason = False, "missing-decision"
        elif len(candidates) > 1:
            candidate = candidates[0]
            valid, reason = False, "duplicate-decision"
        else:
            candidate = candidates[0]
            valid, reason = _validate_one(
                candidate,
                expected_label=name,
                deterministic_status=label["deterministic_status"],
                documents=documents,
            )
        citation_issue = reason if reason in CITATION_FAILURES else ""
        if citation_policy == "audit_only" and citation_issue:
            valid = True
        decisions.append({
            "label": name,
            "vision_status": label["vision_status"],
            "deterministic_status": label["deterministic_status"],
            "model_status": candidate.get("final_status") if isinstance(candidate, dict) else None,
            "final_status": candidate["final_status"] if valid else label["deterministic_status"],
            "rationale": candidate.get("rationale") if isinstance(candidate, dict) else "",
            "citations": candidate.get("citations") if isinstance(candidate, dict) else [],
            "applied": valid,
            "fallback_reason": "" if valid else reason,
            "citation_issue": citation_issue,
        })
    return decisions, unexpected


def review_study(
    record: Mapping[str, Any], backend: ReviewBackend, *, max_attempts: int = 2,
    citation_policy: str = "enforce",
) -> dict[str, Any]:
    if max_attempts <= 0:
        raise ValueError("max_attempts must be positive")
    version = policy_version(citation_policy)
    prompt_text = system_prompt(citation_policy)
    eligible = [label for label in record["labels"] if label["in_gray_zone"]]
    if not eligible:
        return {
            "study_key": record["study_key"],
            "policy_version": version,
            "llm_called": False,
            "attempts": [],
            "decisions": [],
            "unexpected_response_items": [],
            "elapsed_seconds": 0.0,
        }
    original_prompt = review_user_prompt(record)
    attempts: list[dict[str, Any]] = []
    payload: dict[str, Any] | None = None
    started = time.perf_counter()
    for number in range(1, max_attempts + 1):
        raw_text = ""
        metadata: dict[str, Any] = {}
        prompt = original_prompt if number == 1 else json.dumps({
            "task": "Repair the response as one valid JSON object with a decisions array.",
            "original_task": json.loads(original_prompt),
            "previous_error": attempts[-1]["error"],
        }, ensure_ascii=False, separators=(",", ":"))
        try:
            response = backend.generate(
                system_prompt=prompt_text,
                user_prompt=prompt,
                response_schema=RESPONSE_SCHEMA,
            )
            raw_text = str(response.raw_text)
            metadata = dict(response.metadata)
            payload = _json_from_response(raw_text)
        except FatalReviewBackendError:
            raise
        except Exception as exc:
            attempts.append({
                "attempt": number,
                "raw_response": raw_text,
                "backend_metadata": metadata,
                "valid_json": False,
                "error": f"{type(exc).__name__}: {exc}",
            })
            continue
        attempts.append({
            "attempt": number,
            "raw_response": raw_text,
            "backend_metadata": metadata,
            "valid_json": True,
            "error": "",
        })
        break
    decisions, unexpected = _decisions_with_fallbacks(
        record, payload, citation_policy=citation_policy
    )
    return {
        "study_key": record["study_key"],
        "policy_version": version,
        "llm_called": True,
        "attempts": attempts,
        "decisions": decisions,
        "unexpected_response_items": unexpected,
        "elapsed_seconds": time.perf_counter() - started,
    }
