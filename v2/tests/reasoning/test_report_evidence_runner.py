"""Tests for the model-independent Phase 2 extraction runner."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pandas as pd

from medagentx.labels.constants import DISEASE_LABELS
from medagentx.llm.report_evidence_runner import (
    ReportEvidenceModelResponse,
    normalize_report_evidence_response,
    run_report_evidence_extraction,
)


def _valid_payload() -> dict[str, object]:
    return {
        "labels": [
            {
                "label": label,
                "status": "present" if label == "Pleural Effusion" else "unmentioned",
                "certainty": "high",
                "evidence_quote": (
                    "Small left pleural effusion."
                    if label == "Pleural Effusion"
                    else ""
                ),
                "source_section": (
                    "impression" if label == "Pleural Effusion" else "none"
                ),
            }
            for label in DISEASE_LABELS
        ]
    }


class _ScriptedBackend:
    backend_name = "scripted_test"
    model_id = "scripted-test-v1"

    def __init__(self, responses: list[str]) -> None:
        self.responses = responses
        self.calls = 0
        self.user_prompts: list[str] = []

    def generate(self, *, system_prompt, user_prompt, response_schema):
        del system_prompt, response_schema
        self.user_prompts.append(user_prompt)
        response = self.responses[min(self.calls, len(self.responses) - 1)]
        self.calls += 1
        return ReportEvidenceModelResponse(response, {"call": self.calls})


def _write_reports(path: Path, count: int = 1) -> None:
    rows = []
    for index in range(count):
        document = "Findings: Clear. Impression: Small left pleural effusion."
        rows.append(
            {
                "sample_id": f"phase2-{index + 1:04d}",
                "study_key": f"patient{index}/study1",
                "deid_patient_id": f"patient{index}",
                "section_findings": "Clear.",
                "section_impression": "Small left pleural effusion.",
                "retrieval_document": document,
                "document_sha256": hashlib.sha256(document.encode()).hexdigest(),
            }
        )
    pd.DataFrame(rows).to_csv(path, index=False)


def test_runner_writes_validated_outputs(tmp_path: Path) -> None:
    reports = tmp_path / "reports.csv"
    output = tmp_path / "output"
    _write_reports(reports)
    backend = _ScriptedBackend([json.dumps(_valid_payload())])

    summary = run_report_evidence_extraction(
        reports_csv=reports,
        output_dir=output,
        backend=backend,
    )

    assert summary.succeeded_reports == 1
    labels = pd.read_csv(output / "phase2_extracted_labels.csv")
    assert len(labels) == 12
    assert labels.loc[labels["label"] == "Pleural Effusion", "status"].item() == "present"
    manifest = json.loads((output / "phase2_run_manifest.json").read_text())
    assert manifest["contract"]["weak_reference_exposed_to_model"] is False


def test_medgemma_final_channel_is_normalized_without_discarding_raw() -> None:
    payload = json.dumps(_valid_payload())
    raw = (
        "<unused94>thought\nThis section can contain {example JSON}.\n"
        f"<unused95>\n```json\n{payload}\n```\n<end_of_turn>"
    )

    result = normalize_report_evidence_response(raw)

    assert result.candidate_text == payload
    assert result.raw_response_is_json is False
    assert result.candidate_response_is_json is True
    assert result.transformations == (
        "selected_medgemma_final_channel",
        "removed_end_of_turn_marker",
        "removed_json_markdown_fence",
    )


def test_bare_label_array_is_safely_wrapped() -> None:
    labels = _valid_payload()["labels"]
    raw = f"<unused95>{json.dumps(labels)}<end_of_turn>"

    result = normalize_report_evidence_response(raw)

    assert json.loads(result.candidate_text) == {"labels": labels}
    assert result.transformations == (
        "selected_medgemma_final_channel",
        "removed_end_of_turn_marker",
        "wrapped_bare_labels_array",
    )


def test_runner_validates_final_channel_and_audits_normalization(
    tmp_path: Path,
) -> None:
    reports = tmp_path / "reports.csv"
    output = tmp_path / "output"
    _write_reports(reports)
    payload = json.dumps(_valid_payload())
    raw = f"<unused94>thought\nanalysis\n<unused95>```json\n{payload}\n```<end_of_turn>"
    backend = _ScriptedBackend([raw])

    summary = run_report_evidence_extraction(
        reports_csv=reports,
        output_dir=output,
        backend=backend,
        max_attempts=1,
    )

    assert summary.succeeded_reports == 1
    event = json.loads(
        (output / "phase2_raw_model_responses.jsonl").read_text().strip()
    )
    assert event["raw_response"] == raw
    assert event["candidate_response"] == payload
    assert event["response_normalization"]["raw_response_is_json"] is False
    assert event["response_normalization"]["candidate_response_is_json"] is True
    assert event["validation_succeeded"] is True


def test_normalizer_does_not_guess_json_from_undeclared_reasoning() -> None:
    raw = 'analysis with {"labels": []} but no declared final channel'

    result = normalize_report_evidence_response(raw)

    assert result.candidate_text == raw
    assert result.candidate_response_is_json is False
    assert result.transformations == ()


def test_runner_repairs_invalid_first_response(tmp_path: Path) -> None:
    reports = tmp_path / "reports.csv"
    output = tmp_path / "output"
    _write_reports(reports)
    backend = _ScriptedBackend(["not-json", json.dumps(_valid_payload())])

    summary = run_report_evidence_extraction(
        reports_csv=reports,
        output_dir=output,
        backend=backend,
        max_attempts=2,
    )

    assert summary.succeeded_reports == 1
    assert backend.calls == 2
    assert '"task": "repair_previous_response"' in backend.user_prompts[1]
    repair_payload = json.loads(backend.user_prompts[1])
    assert repair_payload["previous_candidate"] is None
    raw_rows = [
        json.loads(line)
        for line in (output / "phase2_raw_model_responses.jsonl").read_text().splitlines()
    ]
    assert [row["validation_succeeded"] for row in raw_rows] == [False, True]
    assert raw_rows[1]["repair_context_used_for_prompt"] == {
        "policy_version": "structural_failures_only_v2",
        "candidate_included": False,
        "candidate_chars": 0,
        "decision": "omitted_non_json_candidate",
    }


def test_runner_does_not_regenerate_evidence_contract_failures(
    tmp_path: Path,
) -> None:
    reports = tmp_path / "reports.csv"
    output = tmp_path / "output"
    _write_reports(reports)
    payload = _valid_payload()
    payload["labels"][4]["evidence_quote"] = "Large right pleural effusion."
    backend = _ScriptedBackend(
        [json.dumps(payload), json.dumps(_valid_payload())]
    )

    summary = run_report_evidence_extraction(
        reports_csv=reports,
        output_dir=output,
        backend=backend,
        max_attempts=2,
    )

    assert summary.failed_reports == 1
    assert backend.calls == 1
    event = json.loads(
        (output / "phase2_raw_model_responses.jsonl").read_text().strip()
    )
    assert event["failure_category"] == "evidence_contract"
    assert event["retry_allowed"] is False
    assert event["will_retry"] is False


def test_runner_rejects_untraceable_quote_and_records_failure(tmp_path: Path) -> None:
    reports = tmp_path / "reports.csv"
    output = tmp_path / "output"
    _write_reports(reports)
    payload = _valid_payload()
    payload["labels"][4]["evidence_quote"] = "Large right pleural effusion."
    backend = _ScriptedBackend([json.dumps(payload)])

    summary = run_report_evidence_extraction(
        reports_csv=reports,
        output_dir=output,
        backend=backend,
        max_attempts=1,
    )

    assert summary.failed_reports == 1
    failure = json.loads((output / "phase2_report_failures.jsonl").read_text())
    assert "evidence_quote_validation_failed" in failure["error_message"]


def test_resume_skips_previous_successes(tmp_path: Path) -> None:
    reports = tmp_path / "reports.csv"
    output = tmp_path / "output"
    _write_reports(reports)
    first = _ScriptedBackend([json.dumps(_valid_payload())])
    run_report_evidence_extraction(
        reports_csv=reports,
        output_dir=output,
        backend=first,
    )
    second = _ScriptedBackend([json.dumps(_valid_payload())])

    summary = run_report_evidence_extraction(
        reports_csv=reports,
        output_dir=output,
        backend=second,
        resume=True,
    )

    assert summary.skipped_completed_reports == 1
    assert summary.attempted_reports == 0
    assert second.calls == 0


def test_model_input_with_reference_column_is_rejected(tmp_path: Path) -> None:
    reports = tmp_path / "reports.csv"
    _write_reports(reports)
    frame = pd.read_csv(reports)
    frame["weak_reference_status"] = "present"
    frame.to_csv(reports, index=False)

    try:
        run_report_evidence_extraction(
            reports_csv=reports,
            output_dir=tmp_path / "output",
            backend=_ScriptedBackend([json.dumps(_valid_payload())]),
        )
    except ValueError as exc:
        assert "forbidden" in str(exc)
    else:
        raise AssertionError("Reference-label leakage should be rejected")
