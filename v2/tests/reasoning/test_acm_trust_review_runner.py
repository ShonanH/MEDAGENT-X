"""Integration checks for resumable reviewer output and isolated scoring."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

from medagentx.cli.run_acm_trust_freer_review import main as run_review
from medagentx.cli.run_acm_trust_freer_review import sha256_file
from medagentx.cli.score_acm_trust_freer_review import main as score_review
from medagentx.labels.constants import DISEASE_LABELS
from medagentx.labels.schema import snake_label


class FakeBackend:
    provenance = {"model_id": "fake-model"}

    def generate(self, *, system_prompt, user_prompt, response_schema):
        return SimpleNamespace(
            raw_text=json.dumps({"decisions": [{
                "label": "Edema", "final_status": "present",
                "rationale": "Neighbor report mentions edema.",
                "citations": [{"case_id": "neighbor", "quote": "edema"}],
            }]}),
            metadata={"input_tokens": 5, "output_tokens": 12},
        )


class ReviewRunnerTests(unittest.TestCase):
    def test_resume_and_offline_scoring(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            input_dir = root / "input"
            output_dir = root / "output"
            input_dir.mkdir()
            record = {
                "study_key": "val-study", "split": "val",
                "labels": [{
                    "label": label,
                    "vision_score": 0.45 if label == "Edema" else 0.1,
                    "threshold": 0.5,
                    "vision_status": "absent",
                    "deterministic_status": "absent",
                    "in_gray_zone": label == "Edema",
                    "positive_count": 0,
                    "negative_count": 0,
                    "deterministic_reason": "test",
                } for label in DISEASE_LABELS],
                "retrieved_cases": [{
                    "rank": 1, "case_id": "neighbor", "similarity": 0.9,
                    "report_text": "Findings: edema present.",
                }],
            }
            input_path = input_dir / "review_inputs.jsonl"
            input_path.write_text(json.dumps(record) + "\n")
            (input_dir / "manifest.json").write_text(json.dumps({
                "version": "test-input-v1", "split": "val", "study_count": 1,
                "checkpoint_sha256": "test-hash", "retrieval_top_k": 10,
                "gray_zone_margin": 0.15,
                "review_inputs_sha256": sha256_file(input_path),
            }))
            args = [
                "--review-input-dir", str(input_dir),
                "--output-dir", str(output_dir),
                "--backend", "ollama", "--model-id", "fake-model",
            ]
            with patch("medagentx.cli.run_acm_trust_freer_review._make_backend", return_value=FakeBackend()) as factory:
                self.assertEqual(run_review(args), 0)
                self.assertEqual(factory.call_count, 1)
                self.assertEqual(run_review(args), 0)
                self.assertEqual(factory.call_count, 1)
            summary = json.loads((output_dir / "review_summary.json").read_text())
            self.assertEqual(summary["applied_edits"], 1)

            label_row = {"study_key": "val-study"}
            for label in DISEASE_LABELS:
                slug = snake_label(label)
                label_row[f"status_{slug}"] = "present" if label == "Edema" else "absent"
                label_row[f"training_mask_{slug}"] = 1
                label_row[f"training_target_{slug}"] = 1 if label == "Edema" else 0
            labels_path = root / "study_labels.csv"
            pd.DataFrame([label_row]).to_csv(labels_path, index=False)
            self.assertEqual(score_review([
                "--review-input-dir", str(input_dir),
                "--review-output-dir", str(output_dir),
                "--study-labels-csv", str(labels_path),
            ]), 0)
            judged = json.loads((output_dir / "judge_summary.json").read_text())
            runs = {run["name"]: run for run in judged["runs"]}
            self.assertEqual(runs["freer_llm_explicit_full"]["macro_f1"], 1.0)
            self.assertIsNone(runs["deterministic_explicit_full"]["macro_f1"])


if __name__ == "__main__":
    unittest.main()
