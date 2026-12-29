from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

import pytest

from medagentx.cli.run_phase3_proposals import (
    _extract_evidence,
    load_phase2_evidence_cache,
    normalize_unsafe_evidence_values,
    validate_phase3_run_parameters,
)
from medagentx.labels.constants import DISEASE_LABELS


@dataclass(frozen=True)
class _Response:
    raw_text: str
    metadata: Mapping[str, Any]


class _ScriptedBackend:
    backend_name = "scripted"
    model_id = "scripted-v1"

    def __init__(self, responses: list[str]) -> None:
        self.responses = responses
        self.calls = 0

    def generate(self, **_: Any) -> _Response:
        raw = self.responses[min(self.calls, len(self.responses) - 1)]
        self.calls += 1
        return _Response(raw, {"call": self.calls})


def test_phase3_policy_rejects_non_five_top_k() -> None:
    validate_phase3_run_parameters(
        retrieval_top_k=5,
        max_studies=3,
        evidence_max_attempts=2,
    )
    with pytest.raises(ValueError, match="requires --retrieval-top-k 5"):
        validate_phase3_run_parameters(
            retrieval_top_k=1,
            max_studies=3,
            evidence_max_attempts=2,
        )


def test_phase3_policy_rejects_negative_start_index() -> None:
    with pytest.raises(ValueError, match="start-index must be zero or greater"):
        validate_phase3_run_parameters(
            retrieval_top_k=5,
            max_studies=3,
            evidence_max_attempts=2,
            start_index=-1,
        )


def _payload(*, atelectasis_status: str = "uncertain") -> dict[str, object]:
    return {
        "labels": [
            {
                "label": label,
                "status": atelectasis_status
                if label == "Atelectasis"
                else "unmentioned",
                "certainty": "moderate" if label == "Atelectasis" else "high",
                "evidence_quote": (
                    "PROBABLE RIGHT BASE ATELECTASIS." if label == "Atelectasis" else ""
                ),
                "source_section": "impression" if label == "Atelectasis" else "none",
            }
            for label in DISEASE_LABELS
        ]
    }


def test_inline_evidence_conservatively_repairs_semantic_failure() -> None:
    backend = _ScriptedBackend(
        [
            json.dumps(_payload(atelectasis_status="present")),
            json.dumps(_payload()),
        ]
    )
    extraction, audit = _extract_evidence(
        backend,
        case_id="patient1/study1",
        document=(
            "Findings: Clear.\n\n" "Impression: PROBABLE RIGHT BASE ATELECTASIS."
        ),
    )
    assert backend.calls == 1
    assert extraction.label_map()["Atelectasis"].status.value == "uncertain"
    assert [row["validation_succeeded"] for row in audit["attempts"]] == [True]
    assert (
        "corrected_hedged_status_to_uncertain:Atelectasis"
        in audit["response_transformations"]
    )


def test_unmentioned_none_certainty_is_normalized_without_retry() -> None:
    payload = _payload()
    for item in payload["labels"]:
        if item["status"] == "unmentioned":
            item["certainty"] = "none"
    backend = _ScriptedBackend([json.dumps(payload)])

    extraction, audit = _extract_evidence(
        backend,
        case_id="patient1/study1",
        document=(
            "Findings: Clear.\n\n" "Impression: PROBABLE RIGHT BASE ATELECTASIS."
        ),
    )

    assert backend.calls == 1
    assert all(
        item.certainty.value == "low"
        for item in extraction.labels
        if item.status.value == "unmentioned"
    )
    repairs = [
        value
        for value in audit["response_transformations"]
        if value.startswith("normalized_unmentioned_certainty_to_low:")
    ]
    assert len(repairs) == len(DISEASE_LABELS) - 1
    assert audit["attempts"][0]["validation_succeeded"] is True


def test_none_certainty_is_not_normalized_for_asserted_finding() -> None:
    payload = _payload()
    payload["labels"][0]["certainty"] = "none"
    repaired, transformations = normalize_unsafe_evidence_values(
        payload,
        findings="",
        impression="PROBABLE RIGHT BASE ATELECTASIS.",
    )
    assert repaired["labels"][0]["certainty"] == "none"
    assert not any(
        value.startswith("normalized_unmentioned_certainty_to_low:Atelectasis")
        for value in transformations
    )


def test_validated_phase2_jsonl_can_be_reused(tmp_path: Path) -> None:
    path = tmp_path / "phase2_report_extractions.jsonl"
    path.write_text(
        json.dumps({"study_key": "patient1/study1", **_payload()}) + "\n",
        encoding="utf-8",
    )
    cache = load_phase2_evidence_cache(path)
    assert (
        cache["patient1/study1"].label_map()["Atelectasis"].status.value == "uncertain"
    )


def test_conservative_evidence_normalization_is_label_specific() -> None:
    report = (
        "PATCHY OPACIFICATION IN THE LEFT MID ZONE. THIS LIKELY REFLECTS "
        "FIBROTIC CHANGE, WITH POSSIBLE SUPERIMPOSED CONSOLIDATION, "
        "ATELECTASIS, OR ASPIRATION."
    )
    payload = _payload(atelectasis_status="present")
    rows = payload["labels"]
    for label in ("Atelectasis", "Consolidation", "Lung Opacity"):
        item = next(row for row in rows if row["label"] == label)
        item.update(
            {
                "status": "present",
                "certainty": "high",
                "evidence_quote": report,
                "source_section": "impression",
            }
        )
    repaired, transformations = normalize_unsafe_evidence_values(
        payload, findings="", impression=report
    )
    status = {row["label"]: row["status"] for row in repaired["labels"]}
    assert status["Atelectasis"] == "uncertain"
    assert status["Consolidation"] == "uncertain"
    assert status["Lung Opacity"] == "present"
    assert len(transformations) == 2


def test_nonverbatim_evidence_is_downgraded_to_unmentioned() -> None:
    payload = _payload()
    item = next(row for row in payload["labels"] if row["label"] == "Atelectasis")
    item["evidence_quote"] = "invented quote"
    repaired, transformations = normalize_unsafe_evidence_values(
        payload,
        findings="",
        impression="PROBABLE RIGHT BASE ATELECTASIS.",
    )
    repaired_item = next(
        row for row in repaired["labels"] if row["label"] == "Atelectasis"
    )
    assert repaired_item["status"] == "unmentioned"
    assert repaired_item["evidence_quote"] == ""
    assert transformations == ("downgraded_nonverbatim_to_unmentioned:Atelectasis",)
