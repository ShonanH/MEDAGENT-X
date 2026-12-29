"""Tests for the frozen reviewer-input handoff."""

from __future__ import annotations

import unittest

import pandas as pd

from medagentx.cli.prepare_acm_trust_review_inputs import (
    _fusion_by_study,
    _similar_trace_by_study,
    build_review_records,
)
from medagentx.labels.constants import DISEASE_LABELS
from medagentx.vision.inference_output import VisionLabelOutput, VisionStudyOutput


class FrozenReviewInputTests(unittest.TestCase):
    def test_numeric_ranks_and_patient_exclusion(self) -> None:
        rows = [
            {
                "query_study_key": "study-a",
                "query_patient_id": "patient-a",
                "retrieval_method": "similar",
                "rank": str(rank),
                "neighbor_study_key": f"neighbor-{rank}",
                "neighbor_patient_id": f"patient-{rank}",
                "similarity": "0.5",
                "distance": "0.5",
            }
            for rank in range(1, 11)
        ]
        result = _similar_trace_by_study(pd.DataFrame(rows[::-1]), {"study-a"}, 10)
        self.assertEqual(
            [int(row["rank"]) for row in result["study-a"]], list(range(1, 11))
        )
        rows[0]["neighbor_patient_id"] = "patient-a"
        with self.assertRaisesRegex(ValueError, "Patient leakage"):
            _similar_trace_by_study(pd.DataFrame(rows), {"study-a"}, 10)

    def test_frozen_statuses_and_gray_zone(self) -> None:
        labels = tuple(
            VisionLabelOutput.from_probability(
                label, 0.4 if index == 0 else 0.9, 0.5
            )
            for index, label in enumerate(DISEASE_LABELS)
        )
        output = VisionStudyOutput(
            study_key="study-a",
            deid_patient_id="patient-a",
            split="val",
            view_count=1,
            dicom_paths=("image-a",),
            vision_backend_id="test",
            study_embedding=(0.1, 0.2),
            labels=labels,
        )
        fusion_rows = [
            {
                "study_key": "study-a",
                "label": item.label,
                "probability": str(item.probability),
                "threshold": str(item.threshold),
                "vision_status": item.status.value,
                "deterministic_status": "present",
                "fused_status": "present",
                "in_gray_zone": "True" if index == 0 else "False",
                "positive_count": "3" if index == 0 else "0",
                "negative_count": "0",
                "refinement_reason": "test reason",
            }
            for index, item in enumerate(labels)
        ]
        fusion = _fusion_by_study(pd.DataFrame(fusion_rows), {"study-a"})
        trace = {
            "study-a": [
                {
                    "rank": 1,
                    "query_patient_id": "patient-a",
                    "neighbor_study_key": "neighbor-a",
                    "similarity": "0.8",
                }
            ]
        }
        records, gray_count, changed_count = build_review_records(
            [output], fusion, trace, {"neighbor-a": "Findings: opacity."}, margin=0.15
        )
        self.assertEqual((gray_count, changed_count), (1, 1))
        self.assertEqual(records[0]["labels"][0]["vision_status"], "absent")
        self.assertEqual(records[0]["labels"][0]["deterministic_status"], "present")
        fusion_rows[1]["deterministic_status"] = "absent"
        fusion_rows[1]["fused_status"] = "absent"
        with self.assertRaisesRegex(ValueError, "Outside-gray-zone change"):
            build_review_records(
                [output],
                _fusion_by_study(pd.DataFrame(fusion_rows), {"study-a"}),
                trace,
                {"neighbor-a": "Findings: opacity."},
                margin=0.15,
            )


if __name__ == "__main__":
    unittest.main()
