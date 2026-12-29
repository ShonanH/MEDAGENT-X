"""Tests of editable decisions and evidence-preserving fallbacks."""

from __future__ import annotations

import json
import unittest
from types import SimpleNamespace

from medagentx.agents.acm_trust_freer_review import (
    AUDIT_ONLY_POLICY_VERSION,
    FatalReviewBackendError,
    POLICY_VERSION,
    review_study,
)


class FakeBackend:
    def __init__(self, payload):
        self.payload = payload
        self.calls = 0

    def generate(self, *, system_prompt, user_prompt, response_schema):
        self.calls += 1
        self.system_prompt = system_prompt
        return SimpleNamespace(raw_text=json.dumps(self.payload), metadata={"input_tokens": 100})


def study_record():
    return {
        "study_key": "test-study",
        "labels": [
            {
                "label": "Edema", "in_gray_zone": True,
                "vision_status": "absent", "deterministic_status": "absent",
                "vision_score": 0.4, "threshold": 0.5,
                "positive_count": 0, "negative_count": 0,
                "deterministic_reason": "insufficient evidence",
            },
            {
                "label": "Fracture", "in_gray_zone": False,
                "vision_status": "absent", "deterministic_status": "absent",
                "vision_score": 0.1, "threshold": 0.5,
                "positive_count": 0, "negative_count": 0,
                "deterministic_reason": "strong zone",
            },
        ],
        "retrieved_cases": [
            {"rank": 1, "case_id": "train-study", "similarity": 0.9,
             "report_text": "Findings: Mild pulmonary edema is present."}
        ],
    }


class FreerReviewerTests(unittest.TestCase):
    def test_new_gray_zone_change_is_applied_with_real_citation(self):
        backend = FakeBackend({"decisions": [{
            "label": "Edema", "final_status": "present",
            "rationale": "Similar case supports edema near the threshold.",
            "citations": [{"case_id": "train-study", "quote": "Mild pulmonary edema"}],
        }]})
        audit = review_study(study_record(), backend)
        self.assertEqual(backend.calls, 1)
        self.assertEqual(audit["decisions"][0]["final_status"], "present")
        self.assertTrue(audit["decisions"][0]["applied"])
        self.assertEqual(len(audit["decisions"]), 1)

    def test_fabricated_quote_falls_back_to_deterministic(self):
        backend = FakeBackend({"decisions": [{
            "label": "Edema", "final_status": "present",
            "rationale": "Claimed support.",
            "citations": [{"case_id": "train-study", "quote": "No edema anywhere"}],
        }]})
        audit = review_study(study_record(), backend)
        self.assertEqual(audit["decisions"][0]["final_status"], "absent")
        self.assertEqual(audit["decisions"][0]["fallback_reason"], "quote-not-in-report")

    def test_audit_only_applies_change_without_citation_and_records_issue(self):
        backend = FakeBackend({"decisions": [{
            "label": "Edema", "final_status": "present",
            "rationale": "The borderline vision score favors edema.",
            "citations": [],
        }]})
        audit = review_study(study_record(), backend, citation_policy="audit_only")
        decision = audit["decisions"][0]
        self.assertEqual(decision["final_status"], "present")
        self.assertTrue(decision["applied"])
        self.assertEqual(decision["citation_issue"], "changed-status-without-citation")
        self.assertEqual(decision["fallback_reason"], "")
        self.assertEqual(audit["policy_version"], AUDIT_ONLY_POLICY_VERSION)
        self.assertIn("may change a status", backend.system_prompt)

    def test_audit_only_applies_change_with_bad_quote_and_records_issue(self):
        backend = FakeBackend({"decisions": [{
            "label": "Edema", "final_status": "present",
            "rationale": "The retrieved examples suggest edema.",
            "citations": [{"case_id": "train-study", "quote": "No edema anywhere"}],
        }]})
        audit = review_study(study_record(), backend, citation_policy="audit_only")
        decision = audit["decisions"][0]
        self.assertEqual(decision["final_status"], "present")
        self.assertTrue(decision["applied"])
        self.assertEqual(decision["citation_issue"], "quote-not-in-report")

    def test_audit_only_still_requires_a_rationale(self):
        backend = FakeBackend({"decisions": [{
            "label": "Edema", "final_status": "present",
            "rationale": "", "citations": [],
        }]})
        audit = review_study(study_record(), backend, citation_policy="audit_only")
        decision = audit["decisions"][0]
        self.assertEqual(decision["final_status"], "absent")
        self.assertFalse(decision["applied"])
        self.assertEqual(decision["fallback_reason"], "missing-rationale")

    def test_audit_only_records_missing_citation_array(self):
        backend = FakeBackend({"decisions": [{
            "label": "Edema", "final_status": "present",
            "rationale": "The borderline vision score favors edema.",
        }]})
        audit = review_study(study_record(), backend, citation_policy="audit_only")
        decision = audit["decisions"][0]
        self.assertEqual(decision["final_status"], "present")
        self.assertEqual(decision["citation_issue"], "citations-not-array")

    def test_enforced_policy_retains_original_version(self):
        backend = FakeBackend({"decisions": [{
            "label": "Edema", "final_status": "present",
            "rationale": "The vision score favors edema.",
            "citations": [],
        }]})
        audit = review_study(study_record(), backend)
        self.assertEqual(audit["policy_version"], POLICY_VERSION)
        self.assertFalse(audit["decisions"][0]["applied"])

    def test_service_failure_stops_run_instead_of_falling_back(self):
        class UnavailableBackend:
            def generate(self, **kwargs):
                raise FatalReviewBackendError("service stopped")

        with self.assertRaises(FatalReviewBackendError):
            review_study(study_record(), UnavailableBackend(), citation_policy="audit_only")

    def test_outside_gray_zone_is_never_sent(self):
        record = study_record()
        record["labels"] = record["labels"][1:]
        backend = FakeBackend({"decisions": []})
        audit = review_study(record, backend)
        self.assertFalse(audit["llm_called"])
        self.assertEqual(backend.calls, 0)


if __name__ == "__main__":
    unittest.main()
