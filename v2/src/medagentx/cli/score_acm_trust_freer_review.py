"""Score saved freer-review decisions without exposing labels to the LLM."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pandas as pd

from medagentx.evaluation.fusion_eval import (
    named_judge_summary_payload,
    per_label_metrics_frame,
    run_named_judge_result,
    status_confusion_by_label_frame,
    study_labels_to_ground_truth_strata,
    uncertain_status_metrics_frame,
)
from medagentx.labels.constants import DISEASE_LABELS
from medagentx.labels.statuses import LabelStatus


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--review-input-dir", type=Path, required=True)
    parser.add_argument("--review-output-dir", type=Path, required=True)
    parser.add_argument("--study-labels-csv", type=Path, required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    input_manifest = json.loads((args.review_input_dir / "manifest.json").read_text())
    review_summary = json.loads((args.review_output_dir / "review_summary.json").read_text())
    config = json.loads((args.review_output_dir / "run_config.json").read_text())
    if review_summary["review_input_sha256"] != input_manifest["review_inputs_sha256"]:
        raise ValueError("Reviewer output does not match the frozen input package")
    if config["split"] != input_manifest["split"]:
        raise ValueError("Reviewer output split mismatch")
    with (args.review_input_dir / "review_inputs.jsonl").open() as handle:
        all_inputs = [json.loads(line) for line in handle]
    start = int(config["start_index"])
    selected = all_inputs[start:]
    if config["max_studies"] is not None:
        selected = selected[: int(config["max_studies"])]
    if len(selected) != int(review_summary["study_count"]):
        raise ValueError("Reviewer summary study count mismatch")

    vision: dict[tuple[str, str], LabelStatus] = {}
    deterministic: dict[tuple[str, str], LabelStatus] = {}
    final: dict[tuple[str, str], LabelStatus] = {}
    gray_keys: set[tuple[str, str]] = set()
    prediction_rows = []
    for index, input_record in enumerate(selected, start=start):
        audit_path = args.review_output_dir / f"study_{index:06d}.json"
        audit = json.loads(audit_path.read_text())
        study_key = input_record["study_key"]
        if audit["study_key"] != study_key:
            raise ValueError(f"Review study mismatch at index {index}")
        decisions = {item["label"]: item for item in audit["decisions"]}
        eligible = {
            item["label"] for item in input_record["labels"] if item["in_gray_zone"]
        }
        if set(decisions) != eligible or len(audit["decisions"]) != len(eligible):
            raise ValueError(f"Reviewer decisions do not match gray-zone labels for {study_key}")
        if {item["label"] for item in input_record["labels"]} != set(DISEASE_LABELS):
            raise ValueError(f"Review input lacks the 12 labels for {study_key}")
        for label in input_record["labels"]:
            name = label["label"]
            key = (study_key, name)
            vision_status = LabelStatus(label["vision_status"])
            deterministic_status = LabelStatus(label["deterministic_status"])
            decision = decisions.get(name)
            final_status = (
                LabelStatus(decision["final_status"])
                if decision is not None
                else deterministic_status
            )
            if label["in_gray_zone"]:
                gray_keys.add(key)
            elif final_status is not vision_status:
                raise ValueError(f"Outside-gray-zone edit for {key}")
            vision[key] = vision_status
            deterministic[key] = deterministic_status
            final[key] = final_status
            prediction_rows.append({
                "study_key": study_key,
                "label": name,
                "vision_status": vision_status.value,
                "deterministic_status": deterministic_status.value,
                "final_status": final_status.value,
                "in_gray_zone": bool(label["in_gray_zone"]),
                "llm_called": bool(audit["llm_called"]),
                "llm_applied": bool(decision["applied"]) if decision else False,
                "llm_fallback_reason": decision["fallback_reason"] if decision else "",
                "llm_citation_issue": decision.get("citation_issue", "") if decision else "",
                "llm_rationale": decision["rationale"] if decision else "",
                "llm_citations_json": json.dumps(decision["citations"]) if decision else "[]",
            })

    labels_frame = pd.read_csv(args.study_labels_csv, dtype=str)
    ground_truth = study_labels_to_ground_truth_strata(
        labels_frame, study_keys=[item["study_key"] for item in selected]
    )
    policies = {
        "explicit": ground_truth.explicit,
        "no_finding_derived": ground_truth.no_finding_derived,
        "combined_training_policy": ground_truth.combined,
    }
    methods = {"vision": vision, "deterministic": deterministic, "freer_llm": final}
    runs = []
    for policy_name, records in policies.items():
        gray_records = [
            item for item in records if (item.study_key, item.label) in gray_keys
        ]
        for scope_name, scope_records in (("full", records), ("gray_zone", gray_records)):
            for method_name, statuses in methods.items():
                runs.append(run_named_judge_result(
                    name=f"{method_name}_{policy_name}_{scope_name}",
                    eval_scope=scope_name,
                    ground_truth_records=scope_records,
                    predicted_statuses=statuses,
                    ground_truth_policy=policy_name,
                ))
    output = args.review_output_dir
    pd.DataFrame(prediction_rows).to_csv(output / "final_label_predictions.csv", index=False)
    per_label_metrics_frame(runs).to_csv(output / "per_label_metrics.csv", index=False)
    uncertain_status_metrics_frame(runs).to_csv(output / "uncertain_status_metrics.csv", index=False)
    status_confusion_by_label_frame(runs).to_csv(output / "status_confusion_by_label.csv", index=False)
    summary = {
        "split": input_manifest["split"],
        "study_count": len(selected),
        "review_input_sha256": input_manifest["review_inputs_sha256"],
        "review_policy_version": review_summary["policy_version"],
        "model_id": review_summary["model_id"],
        "ground_truth_scoreable_cells": {
            "explicit": int(ground_truth.provenance["explicit_scoreable"].sum()),
            "no_finding_derived": int(ground_truth.provenance["no_finding_derived_scoreable"].sum()),
            "combined_training_policy": int(ground_truth.provenance["combined_scoreable"].sum()),
        },
        "runs": [named_judge_summary_payload(run) for run in runs],
    }
    (output / "judge_summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    for run in summary["runs"]:
        if run.get("skipped") or run["eval_scope"] != "full":
            continue
        if run["ground_truth_policy"] not in {"explicit", "combined_training_policy"}:
            continue
        macro_f1 = run["macro_f1"]
        macro_text = "n/a" if macro_f1 is None else f"{macro_f1:.4f}"
        print(f"[FreerReviewJudge] {run['name']}: macro_f1={macro_text} coverage={run['coverage']:.4f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
