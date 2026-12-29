"""Auditable, resumable orchestration for Phase 2 report evidence extraction."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence

import pandas as pd

from medagentx.contracts.report_evidence import (
    REPORT_EVIDENCE_RESPONSE_SCHEMA,
    ReportEvidenceExtraction,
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


REPORT_EVIDENCE_RUNNER_VERSION = "report_evidence_runner_v4"
RESPONSE_NORMALIZATION_VERSION = "medgemma_final_channel_v2"
REPAIR_CONTEXT_POLICY_VERSION = "structural_failures_only_v2"
MAX_REPAIR_CANDIDATE_CHARS = 24_000
RAW_RESPONSES_FILENAME = "phase2_raw_model_responses.jsonl"
EXTRACTIONS_FILENAME = "phase2_report_extractions.jsonl"
FAILURES_FILENAME = "phase2_report_failures.jsonl"
LABELS_CSV_FILENAME = "phase2_extracted_labels.csv"
RUN_RECORDS_FILENAME = "phase2_run_records.csv"
RUN_MANIFEST_FILENAME = "phase2_run_manifest.json"

REQUIRED_REPORT_COLUMNS = {
    "sample_id",
    "study_key",
    "deid_patient_id",
    "section_findings",
    "section_impression",
    "retrieval_document",
    "document_sha256",
}
FORBIDDEN_INPUT_COLUMN_MARKERS = (
    "ground_truth",
    "probability",
    "reference",
    "status",
    "threshold",
)


@dataclass(frozen=True)
class ReportEvidenceModelResponse:
    """One raw generation plus backend-specific non-sensitive metadata."""

    raw_text: str
    metadata: Mapping[str, Any]


@dataclass(frozen=True)
class NormalizedReportEvidenceResponse:
    """Auditable candidate JSON isolated from an untouched model generation."""

    candidate_text: str
    transformations: tuple[str, ...]
    raw_response_is_json: bool
    candidate_response_is_json: bool


_MEDGEMMA_FINAL_CHANNEL_MARKER = "<unused95>"
_MEDGEMMA_END_OF_TURN_MARKER = "<end_of_turn>"
_JSON_FENCE_PATTERN = re.compile(
    r"\A```(?:json)?\s*(.*?)\s*```\Z",
    flags=re.IGNORECASE | re.DOTALL,
)


class ReportEvidenceBackend(Protocol):
    """Minimal backend interface used by the model-independent runner."""

    @property
    def backend_name(self) -> str: ...

    @property
    def model_id(self) -> str: ...

    def generate(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        response_schema: Mapping[str, Any],
    ) -> ReportEvidenceModelResponse: ...


class MockUnmentionedReportEvidenceBackend:
    """Schema-valid CPU-only backend for plumbing tests, never model evaluation."""

    backend_name = "mock_unmentioned"
    model_id = "mock-unmentioned-v1"

    @property
    def provenance(self) -> Mapping[str, Any]:
        return {"mock_backend": True, "purpose": "pipeline_validation_only"}

    def generate(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        response_schema: Mapping[str, Any],
    ) -> ReportEvidenceModelResponse:
        del system_prompt, user_prompt, response_schema
        payload = {
            "labels": [
                {
                    "label": label,
                    "status": "unmentioned",
                    "certainty": "high",
                    "evidence_quote": "",
                    "source_section": "none",
                }
                for label in DISEASE_LABELS
            ]
        }
        return ReportEvidenceModelResponse(
            raw_text=json.dumps(payload, ensure_ascii=False),
            metadata={"mock_backend": True},
        )


@dataclass(frozen=True)
class ReportEvidenceRunSummary:
    """Outcome counts for one runner invocation."""

    input_reports: int
    attempted_reports: int
    succeeded_reports: int
    failed_reports: int
    skipped_completed_reports: int
    output_dir: str


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _sha256_text(value: str) -> str:
    return _sha256_bytes(value.encode("utf-8"))


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _json_safe(value: Any) -> Any:
    """Convert backend metadata to JSON-safe values without hiding failures."""
    try:
        json.dumps(value)
    except (TypeError, ValueError):
        if isinstance(value, Mapping):
            return {str(key): _json_safe(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [_json_safe(item) for item in value]
        return str(value)
    return value


def _is_json(value: str) -> bool:
    try:
        json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return False
    return True


def normalize_report_evidence_response(
    raw_text: str,
) -> NormalizedReportEvidenceResponse:
    """Isolate a declared final channel without guessing JSON from reasoning text.

    The raw generation remains untouched in the audit log. Normalization is limited
    to MedGemma's explicit final-channel delimiter, its end-of-turn delimiter, and
    one optional Markdown JSON fence. A bare JSON array is safely wrapped in the
    required ``{"labels": ...}`` root object without changing label content. We
    intentionally do not search arbitrary text for the first brace because a
    reasoning section may contain example JSON.
    """
    raw = str(raw_text)
    candidate = raw.strip()
    transformations: list[str] = []

    if _MEDGEMMA_FINAL_CHANNEL_MARKER in candidate:
        candidate = candidate.rsplit(_MEDGEMMA_FINAL_CHANNEL_MARKER, 1)[1].strip()
        transformations.append("selected_medgemma_final_channel")

    if _MEDGEMMA_END_OF_TURN_MARKER in candidate:
        candidate = candidate.split(_MEDGEMMA_END_OF_TURN_MARKER, 1)[0].strip()
        transformations.append("removed_end_of_turn_marker")

    fence_match = _JSON_FENCE_PATTERN.fullmatch(candidate)
    if fence_match is not None:
        candidate = fence_match.group(1).strip()
        transformations.append("removed_json_markdown_fence")

    try:
        parsed_candidate = json.loads(candidate)
    except (json.JSONDecodeError, TypeError):
        parsed_candidate = None
    if isinstance(parsed_candidate, list):
        candidate = json.dumps(
            {"labels": parsed_candidate},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        transformations.append("wrapped_bare_labels_array")

    return NormalizedReportEvidenceResponse(
        candidate_text=candidate,
        transformations=tuple(transformations),
        raw_response_is_json=_is_json(raw.strip()),
        candidate_response_is_json=_is_json(candidate),
    )


def select_repair_candidate(
    response: NormalizedReportEvidenceResponse,
) -> tuple[str, str]:
    """Keep only bounded valid JSON for repair; never echo reasoning loops."""
    if not response.candidate_response_is_json:
        return "", "omitted_non_json_candidate"
    if len(response.candidate_text) > MAX_REPAIR_CANDIDATE_CHARS:
        return "", "omitted_oversize_json_candidate"
    return response.candidate_text, "included_valid_json_candidate"


def _validation_failure_category(error: Exception) -> str:
    """Classify failures so semantic/evidence errors are never regenerated."""
    message = str(error).casefold()
    evidence_markers = (
        "evidence_quote_validation_failed",
        "evidence quote",
        "non-empty evidence quote",
        "source_section='none'",
        "require findings or impression",
    )
    if any(marker in message for marker in evidence_markers):
        return "evidence_contract"
    return "structural_contract"


def _append_jsonl(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"Invalid JSONL at {path}:{line_number}: {exc}"
                ) from exc
            if not isinstance(payload, dict):
                raise ValueError(f"JSONL row at {path}:{line_number} is not an object")
            rows.append(payload)
    return rows


def load_phase2_reports(path: Path) -> pd.DataFrame:
    """Load and validate the model-only Phase 2 input boundary."""
    if not path.exists():
        raise FileNotFoundError(f"Phase 2 reports file missing: {path}")
    frame = pd.read_csv(path, dtype=str, keep_default_na=False)
    missing = sorted(REQUIRED_REPORT_COLUMNS - set(frame.columns))
    if missing:
        raise ValueError(f"Phase 2 reports file is missing columns: {missing}")
    forbidden = sorted(
        column
        for column in frame.columns
        if any(marker in column.casefold() for marker in FORBIDDEN_INPUT_COLUMN_MARKERS)
    )
    if forbidden:
        raise ValueError(
            "Phase 2 model input contains forbidden reference/prediction columns: "
            f"{forbidden}"
        )
    for column in ("sample_id", "study_key", "deid_patient_id"):
        if frame[column].str.strip().eq("").any():
            raise ValueError(f"Phase 2 reports contain an empty {column}")
        if frame[column].duplicated().any():
            raise ValueError(f"Phase 2 reports contain duplicate {column} values")
    for _, row in frame.iterrows():
        document = str(row["retrieval_document"])
        if not document.strip():
            raise ValueError(f"Empty report document for sample_id={row['sample_id']}")
        actual = _sha256_text(document)
        expected = str(row["document_sha256"]).strip().lower()
        if actual != expected:
            raise ValueError(
                f"Document hash mismatch for sample_id={row['sample_id']}: "
                f"expected={expected}, actual={actual}"
            )
    return frame.reset_index(drop=True)


def _parse_and_validate_response(
    raw_text: str,
    *,
    section_findings: str,
    section_impression: str,
) -> ReportEvidenceExtraction:
    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"response_not_valid_json: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("response_json_root_must_be_object")
    extraction = parse_report_evidence_payload(payload)
    quote_issues = validate_evidence_quotes(
        extraction,
        section_findings=section_findings,
        section_impression=section_impression,
    )
    if quote_issues:
        details = "; ".join(
            f"{issue.label}:{issue.reason}:{issue.source_section.value}"
            for issue in quote_issues
        )
        raise ValueError(f"evidence_quote_validation_failed: {details}")
    semantic_issues = validate_evidence_semantics(extraction)
    if semantic_issues:
        details = "; ".join(
            f"{issue.label}:{issue.reason}:{issue.source_section.value}"
            for issue in semantic_issues
        )
        raise ValueError(f"evidence_semantic_validation_failed: {details}")
    return extraction


def _extraction_payload(
    extraction: ReportEvidenceExtraction,
    *,
    sample_id: str,
    study_key: str,
    deid_patient_id: str,
    document_sha256: str,
    backend: ReportEvidenceBackend,
    attempts: int,
    elapsed_seconds: float,
) -> dict[str, Any]:
    return {
        "runner_version": REPORT_EVIDENCE_RUNNER_VERSION,
        "response_normalization_version": RESPONSE_NORMALIZATION_VERSION,
        "repair_context_policy_version": REPAIR_CONTEXT_POLICY_VERSION,
        "max_repair_candidate_chars": MAX_REPAIR_CANDIDATE_CHARS,
        "prompt_version": REPORT_EVIDENCE_PROMPT_VERSION,
        "sample_id": sample_id,
        "study_key": study_key,
        "deid_patient_id": deid_patient_id,
        "document_sha256": document_sha256,
        "backend_name": backend.backend_name,
        "model_id": backend.model_id,
        "attempts": attempts,
        "elapsed_seconds": elapsed_seconds,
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


def _latest_successes(path: Path) -> dict[str, dict[str, Any]]:
    return {str(row["sample_id"]): row for row in _load_jsonl(path)}


def _write_tabular_outputs(
    *,
    output_dir: Path,
    input_frame: pd.DataFrame,
) -> None:
    successes = _latest_successes(output_dir / EXTRACTIONS_FILENAME)
    failure_events = _load_jsonl(output_dir / FAILURES_FILENAME)
    latest_failure = {str(row["sample_id"]): row for row in failure_events}

    label_rows: list[dict[str, Any]] = []
    run_rows: list[dict[str, Any]] = []
    for _, input_row in input_frame.iterrows():
        sample_id = str(input_row["sample_id"])
        success = successes.get(sample_id)
        if success is not None:
            for item in success["labels"]:
                label_rows.append(
                    {
                        "sample_id": sample_id,
                        "study_key": success["study_key"],
                        **item,
                    }
                )
            run_rows.append(
                {
                    "sample_id": sample_id,
                    "study_key": success["study_key"],
                    "run_status": "succeeded",
                    "attempts": success["attempts"],
                    "elapsed_seconds": success["elapsed_seconds"],
                    "error_type": "",
                    "error_message": "",
                }
            )
            continue
        failure = latest_failure.get(sample_id)
        if failure is not None:
            run_rows.append(
                {
                    "sample_id": sample_id,
                    "study_key": failure["study_key"],
                    "run_status": "failed",
                    "attempts": failure["attempts"],
                    "elapsed_seconds": failure["elapsed_seconds"],
                    "error_type": failure["error_type"],
                    "error_message": failure["error_message"],
                }
            )
        else:
            run_rows.append(
                {
                    "sample_id": sample_id,
                    "study_key": input_row["study_key"],
                    "run_status": "pending",
                    "attempts": 0,
                    "elapsed_seconds": 0.0,
                    "error_type": "",
                    "error_message": "",
                }
            )

    label_columns = (
        "sample_id",
        "study_key",
        "label",
        "status",
        "certainty",
        "evidence_quote",
        "source_section",
    )
    pd.DataFrame(label_rows, columns=label_columns).to_csv(
        output_dir / LABELS_CSV_FILENAME, index=False
    )
    pd.DataFrame(run_rows).to_csv(output_dir / RUN_RECORDS_FILENAME, index=False)


def _manifest_contract(
    *,
    reports_csv: Path,
    input_count: int,
    backend: ReportEvidenceBackend,
    max_attempts: int,
) -> dict[str, Any]:
    system_prompt = report_evidence_system_prompt()
    schema_json = json.dumps(
        REPORT_EVIDENCE_RESPONSE_SCHEMA, sort_keys=True, separators=(",", ":")
    )
    return {
        "runner_version": REPORT_EVIDENCE_RUNNER_VERSION,
        "response_normalization_version": RESPONSE_NORMALIZATION_VERSION,
        "repair_context_policy_version": REPAIR_CONTEXT_POLICY_VERSION,
        "max_repair_candidate_chars": MAX_REPAIR_CANDIDATE_CHARS,
        "prompt_version": REPORT_EVIDENCE_PROMPT_VERSION,
        "reports_csv": str(reports_csv),
        "reports_csv_sha256": _sha256_file(reports_csv),
        "input_report_count": input_count,
        "weak_reference_exposed_to_model": False,
        "backend_name": backend.backend_name,
        "model_id": backend.model_id,
        "backend_provenance": _json_safe(getattr(backend, "provenance", {})),
        "max_attempts": max_attempts,
        "system_prompt": system_prompt,
        "system_prompt_sha256": _sha256_text(system_prompt),
        "response_schema": REPORT_EVIDENCE_RESPONSE_SCHEMA,
        "response_schema_sha256": _sha256_text(schema_json),
    }


def _prepare_manifest(
    *,
    output_dir: Path,
    contract: Mapping[str, Any],
    resume: bool,
) -> dict[str, Any]:
    path = output_dir / RUN_MANIFEST_FILENAME
    if path.exists():
        existing = json.loads(path.read_text(encoding="utf-8"))
        if not resume:
            raise FileExistsError(
                f"Phase 2 outputs already exist at {output_dir}; pass --resume"
            )
        if existing.get("contract") != dict(contract):
            raise ValueError(
                "Cannot resume because the Phase 2 run contract changed"
            )
        return existing
    if any(output_dir.iterdir()):
        raise ValueError(
            "Phase 2 output directory is non-empty but lacks "
            "phase2_run_manifest.json; use a new directory"
        )
    manifest = {
        "contract": dict(contract),
        "created_at_utc": _utc_now(),
        "invocations": [],
        "outputs": {
            "raw_responses": RAW_RESPONSES_FILENAME,
            "extractions": EXTRACTIONS_FILENAME,
            "failures": FAILURES_FILENAME,
            "labels_csv": LABELS_CSV_FILENAME,
            "run_records_csv": RUN_RECORDS_FILENAME,
        },
    }
    _atomic_write_json(path, manifest)
    return manifest


def run_report_evidence_extraction(
    *,
    reports_csv: Path,
    output_dir: Path,
    backend: ReportEvidenceBackend,
    max_attempts: int = 2,
    resume: bool = False,
    max_reports: int | None = None,
    progress_every: int = 10,
) -> ReportEvidenceRunSummary:
    """Run report-only extraction with strict validation and durable audit logs."""
    if max_attempts <= 0:
        raise ValueError("max_attempts must be > 0")
    if max_reports is not None and max_reports <= 0:
        raise ValueError("max_reports must be > 0")
    if progress_every <= 0:
        raise ValueError("progress_every must be > 0")

    reports_csv = Path(reports_csv)
    output_dir = Path(output_dir)
    frame = load_phase2_reports(reports_csv)
    if max_reports is not None:
        frame = frame.head(max_reports).copy()
    output_dir.mkdir(parents=True, exist_ok=True)

    contract = _manifest_contract(
        reports_csv=reports_csv,
        input_count=len(frame),
        backend=backend,
        max_attempts=max_attempts,
    )
    manifest = _prepare_manifest(
        output_dir=output_dir,
        contract=contract,
        resume=resume,
    )
    completed = _latest_successes(output_dir / EXTRACTIONS_FILENAME)
    invocation_id = str(uuid.uuid4())
    invocation_started = _utc_now()
    attempted = succeeded = failed = skipped = 0
    raw_path = output_dir / RAW_RESPONSES_FILENAME
    extraction_path = output_dir / EXTRACTIONS_FILENAME
    failure_path = output_dir / FAILURES_FILENAME
    system_prompt = report_evidence_system_prompt()

    for input_index, (_, row) in enumerate(frame.iterrows(), start=1):
        sample_id = str(row["sample_id"])
        study_key = str(row["study_key"])
        if sample_id in completed:
            skipped += 1
            continue
        attempted += 1
        report_started = time.perf_counter()
        last_error: Exception | None = None
        previous_candidate = ""
        previous_candidate_decision = "not_available"
        extraction: ReportEvidenceExtraction | None = None
        attempts_used = 0

        for attempt in range(1, max_attempts + 1):
            attempts_used = attempt
            prompt_kind = "initial" if attempt == 1 else "repair"
            repair_context = {
                "policy_version": REPAIR_CONTEXT_POLICY_VERSION,
                "candidate_included": bool(previous_candidate) if attempt > 1 else False,
                "candidate_chars": len(previous_candidate) if attempt > 1 else 0,
                "decision": (
                    previous_candidate_decision
                    if attempt > 1
                    else "not_applicable_initial_attempt"
                ),
            }
            if attempt == 1:
                user_prompt = report_evidence_user_prompt(
                    study_key=study_key,
                    section_findings=str(row["section_findings"]),
                    section_impression=str(row["section_impression"]),
                )
            else:
                user_prompt = report_evidence_repair_user_prompt(
                    study_key=study_key,
                    section_findings=str(row["section_findings"]),
                    section_impression=str(row["section_impression"]),
                    invalid_response=previous_candidate,
                    validation_error=str(last_error),
                )

            generation_started = time.perf_counter()
            raw_text = ""
            metadata: Mapping[str, Any] = {}
            normalization = normalize_report_evidence_response("")
            error_type = error_message = ""
            failure_category = ""
            valid = False
            generation_completed = False
            try:
                response = backend.generate(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    response_schema=REPORT_EVIDENCE_RESPONSE_SCHEMA,
                )
                raw_text = str(response.raw_text)
                metadata = response.metadata
                generation_completed = True
                normalization = normalize_report_evidence_response(raw_text)
                extraction = _parse_and_validate_response(
                    normalization.candidate_text,
                    section_findings=str(row["section_findings"]),
                    section_impression=str(row["section_impression"]),
                )
                valid = True
            except Exception as exc:  # logged and retried at the report boundary
                last_error = exc
                error_type = type(exc).__name__
                error_message = str(exc)
                failure_category = (
                    _validation_failure_category(exc)
                    if generation_completed
                    else "backend_error"
                )
            retry_allowed = failure_category in {
                "backend_error",
                "structural_contract",
            }
            will_retry = (
                not valid and attempt < max_attempts and retry_allowed
            )
            generation_elapsed = time.perf_counter() - generation_started
            _append_jsonl(
                raw_path,
                {
                    "event_version": "report_evidence_raw_response_v4",
                    "invocation_id": invocation_id,
                    "recorded_at_utc": _utc_now(),
                    "sample_id": sample_id,
                    "study_key": study_key,
                    "attempt": attempt,
                    "prompt_kind": prompt_kind,
                    "system_prompt_sha256": _sha256_text(system_prompt),
                    "user_prompt_sha256": _sha256_text(user_prompt),
                    "elapsed_seconds": generation_elapsed,
                    "raw_response": raw_text,
                    "candidate_response": normalization.candidate_text,
                    "repair_context_used_for_prompt": repair_context,
                    "response_normalization": {
                        "version": RESPONSE_NORMALIZATION_VERSION,
                        "transformations": list(normalization.transformations),
                        "raw_response_is_json": normalization.raw_response_is_json,
                        "candidate_response_is_json": (
                            normalization.candidate_response_is_json
                        ),
                    },
                    "backend_metadata": _json_safe(metadata),
                    "validation_succeeded": valid,
                    "error_type": error_type,
                    "error_message": error_message,
                    "failure_category": failure_category,
                    "retry_allowed": retry_allowed,
                    "will_retry": will_retry,
                },
            )
            previous_candidate, previous_candidate_decision = (
                select_repair_candidate(normalization)
            )
            if valid:
                break
            if not will_retry:
                break

        report_elapsed = time.perf_counter() - report_started
        if extraction is not None:
            success_payload = _extraction_payload(
                extraction,
                sample_id=sample_id,
                study_key=study_key,
                deid_patient_id=str(row["deid_patient_id"]),
                document_sha256=str(row["document_sha256"]),
                backend=backend,
                attempts=attempts_used,
                elapsed_seconds=report_elapsed,
            )
            _append_jsonl(extraction_path, success_payload)
            completed[sample_id] = success_payload
            succeeded += 1
        else:
            assert last_error is not None
            _append_jsonl(
                failure_path,
                {
                    "event_version": "report_evidence_failure_v1",
                    "invocation_id": invocation_id,
                    "recorded_at_utc": _utc_now(),
                    "sample_id": sample_id,
                    "study_key": study_key,
                    "document_sha256": str(row["document_sha256"]),
                    "attempts": attempts_used,
                    "elapsed_seconds": report_elapsed,
                    "error_type": type(last_error).__name__,
                    "error_message": str(last_error),
                },
            )
            failed += 1

        if input_index == 1 or input_index % progress_every == 0 or input_index == len(frame):
            print(
                f"[Phase2Extract] processed={input_index}/{len(frame)} "
                f"succeeded={succeeded} failed={failed} skipped={skipped}"
            )

    _write_tabular_outputs(output_dir=output_dir, input_frame=frame)
    summary = ReportEvidenceRunSummary(
        input_reports=len(frame),
        attempted_reports=attempted,
        succeeded_reports=succeeded,
        failed_reports=failed,
        skipped_completed_reports=skipped,
        output_dir=str(output_dir),
    )
    invocation = {
        "invocation_id": invocation_id,
        "started_at_utc": invocation_started,
        "completed_at_utc": _utc_now(),
        "summary": asdict(summary),
        "runtime": {
            "python_version": platform.python_version(),
            "platform": platform.platform(),
        },
    }
    manifest["invocations"].append(invocation)
    manifest["latest_summary"] = asdict(summary)
    for filename in (
        RAW_RESPONSES_FILENAME,
        EXTRACTIONS_FILENAME,
        FAILURES_FILENAME,
        LABELS_CSV_FILENAME,
        RUN_RECORDS_FILENAME,
    ):
        path = output_dir / filename
        if path.exists():
            manifest["outputs"][f"{filename}_sha256"] = _sha256_file(path)
    _atomic_write_json(output_dir / RUN_MANIFEST_FILENAME, manifest)
    return summary
