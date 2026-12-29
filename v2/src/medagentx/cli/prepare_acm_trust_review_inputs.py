"""Freeze label-free review inputs for matched MedGemma and Qwen runs."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import defaultdict
from pathlib import Path
from typing import Any

import pandas as pd

from medagentx.labels.constants import DISEASE_LABELS
from medagentx.labels.statuses import LabelStatus
from medagentx.vision.inference_output import load_vision_study_outputs


REVIEW_INPUT_VERSION = "acm_trust_frozen_review_input_v1"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vision-outputs-cache", type=Path, required=True)
    parser.add_argument("--fusion-predictions-csv", type=Path, required=True)
    parser.add_argument("--retrieval-trace-csv", type=Path, required=True)
    parser.add_argument("--vector-db-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--split", choices=("val", "test"), required=True)
    parser.add_argument("--checkpoint-sha256", required=True)
    parser.add_argument("--retrieval-top-k", type=int, default=10)
    parser.add_argument("--gray-zone-margin", type=float, default=0.15)
    return parser


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _boolean(value: Any) -> bool:
    cleaned = str(value).strip().lower()
    if cleaned not in {"true", "false"}:
        raise ValueError(f"Expected true/false gray-zone value, got {value!r}")
    return cleaned == "true"


def _fusion_by_study(frame: pd.DataFrame, study_keys: set[str]) -> dict[str, dict[str, dict[str, str]]]:
    required = {
        "study_key", "label", "probability", "threshold", "vision_status",
        "deterministic_status", "fused_status", "in_gray_zone",
        "positive_count", "negative_count", "refinement_reason",
    }
    missing = required - set(frame.columns)
    if missing:
        raise ValueError(f"Fusion CSV missing columns: {sorted(missing)}")
    selected = frame[frame["study_key"].isin(study_keys)]
    if len(selected) != len(study_keys) * len(DISEASE_LABELS):
        raise ValueError("Fusion CSV does not contain exactly 12 cells per selected study")
    if selected.duplicated(["study_key", "label"]).any():
        raise ValueError("Fusion CSV contains duplicate study-label cells")
    result: dict[str, dict[str, dict[str, str]]] = defaultdict(dict)
    for row in selected.to_dict("records"):
        result[row["study_key"]][row["label"]] = row
    for study_key, labels in result.items():
        if set(labels) != set(DISEASE_LABELS):
            raise ValueError(f"Fusion labels incomplete for {study_key}")
    return result


def _similar_trace_by_study(
    frame: pd.DataFrame, study_keys: set[str], top_k: int
) -> dict[str, list[dict[str, Any]]]:
    required = {
        "query_study_key", "query_patient_id", "retrieval_method", "rank",
        "neighbor_study_key", "neighbor_patient_id", "similarity", "distance",
    }
    missing = required - set(frame.columns)
    if missing:
        raise ValueError(f"Retrieval trace missing columns: {sorted(missing)}")
    selected = frame[
        frame["query_study_key"].isin(study_keys)
        & frame["retrieval_method"].eq("similar")
    ]
    result: dict[str, list[dict[str, Any]]] = {}
    for study_key, group in selected.groupby("query_study_key", sort=False):
        group = group.copy()
        group["rank"] = pd.to_numeric(group["rank"], errors="raise")
        rows = group.sort_values("rank").to_dict("records")
        ranks = [int(row["rank"]) for row in rows]
        if ranks != list(range(1, top_k + 1)):
            raise ValueError(f"Expected ranks 1..{top_k} for {study_key}; got {ranks}")
        ids = [row["neighbor_study_key"] for row in rows]
        if len(set(ids)) != top_k:
            raise ValueError(f"Duplicate retrieved study for {study_key}")
        for row in rows:
            if row["query_patient_id"] == row["neighbor_patient_id"]:
                raise ValueError(f"Patient leakage in retrieval trace for {study_key}")
            if row["query_study_key"] == row["neighbor_study_key"]:
                raise ValueError(f"Self retrieval in trace for {study_key}")
        result[str(study_key)] = rows
    if set(result) != study_keys:
        raise ValueError("Similar retrieval trace does not cover every selected study")
    return result


def _documents_for_neighbors(collection: Any, study_keys: set[str]) -> dict[str, str]:
    from medagentx.retrieval.index import chroma_document_id

    ordered = sorted(study_keys)
    documents: dict[str, str] = {}
    for start in range(0, len(ordered), 500):
        batch = ordered[start : start + 500]
        payload = collection.get(
            ids=[chroma_document_id(key) for key in batch],
            include=["documents", "metadatas"],
        )
        ids = payload.get("ids") or []
        texts = payload.get("documents") or []
        metas = payload.get("metadatas") or []
        if not (len(ids) == len(texts) == len(metas) == len(batch)):
            raise ValueError("Indexed report lookup returned an incomplete batch")
        for item_id, document, metadata in zip(ids, texts, metas):
            study_key = str(metadata.get("study_key", ""))
            if item_id != chroma_document_id(study_key):
                raise ValueError("Indexed report ID disagrees with its study metadata")
            if not str(document).strip():
                raise ValueError(f"Empty indexed report for {study_key}")
            documents[study_key] = str(document)
    if set(documents) != study_keys:
        raise ValueError("Indexed reports do not cover every retrieved study")
    return documents


def build_review_records(
    outputs: list[Any],
    fusion: dict[str, dict[str, dict[str, str]]],
    trace: dict[str, list[dict[str, Any]]],
    documents: dict[str, str],
    *,
    margin: float,
) -> tuple[list[dict[str, Any]], int, int]:
    records: list[dict[str, Any]] = []
    gray_cells = deterministic_changes = 0
    for output in outputs:
        labels = []
        for vision in output.labels:
            row = fusion[output.study_key][vision.label]
            if row["vision_status"] != vision.status.value:
                raise ValueError(f"Vision status mismatch for {output.study_key}, {vision.label}")
            if abs(float(row["probability"]) - vision.probability) > 1e-6:
                raise ValueError(f"Vision score mismatch for {output.study_key}, {vision.label}")
            if abs(float(row["threshold"]) - vision.threshold) > 1e-6:
                raise ValueError(f"Threshold mismatch for {output.study_key}, {vision.label}")
            in_gray_zone = abs(vision.probability - vision.threshold) <= margin
            if _boolean(row["in_gray_zone"]) != in_gray_zone:
                raise ValueError(f"Gray-zone mismatch for {output.study_key}, {vision.label}")
            deterministic = LabelStatus(row["deterministic_status"])
            if deterministic.value != row["fused_status"]:
                raise ValueError(f"Saved deterministic status mismatch for {output.study_key}, {vision.label}")
            if not in_gray_zone and deterministic is not vision.status:
                raise ValueError(f"Outside-gray-zone change for {output.study_key}, {vision.label}")
            gray_cells += int(in_gray_zone)
            deterministic_changes += int(deterministic is not vision.status)
            labels.append({
                "label": vision.label,
                "vision_score": vision.probability,
                "threshold": vision.threshold,
                "vision_status": vision.status.value,
                "deterministic_status": deterministic.value,
                "in_gray_zone": in_gray_zone,
                "positive_count": int(row["positive_count"]),
                "negative_count": int(row["negative_count"]),
                "deterministic_reason": row["refinement_reason"],
            })
        neighbors = trace[output.study_key]
        if any(row["query_patient_id"] != output.deid_patient_id for row in neighbors):
            raise ValueError(f"Query patient mismatch for {output.study_key}")
        records.append({
            "study_key": output.study_key,
            "split": output.split,
            "labels": labels,
            "retrieved_cases": [
                {
                    "rank": int(row["rank"]),
                    "case_id": row["neighbor_study_key"],
                    "similarity": float(row["similarity"]),
                    "report_text": documents[row["neighbor_study_key"]],
                }
                for row in neighbors
            ],
        })
    return records, gray_cells, deterministic_changes


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.retrieval_top_k != 10 or args.gray_zone_margin != 0.15:
        raise ValueError("The ACM TRUST matched review input is locked to K=10 and margin=0.15")
    required = (
        args.vision_outputs_cache,
        args.vision_outputs_cache.with_suffix(args.vision_outputs_cache.suffix + ".meta.json"),
        args.fusion_predictions_csv,
        args.retrieval_trace_csv,
        args.vector_db_dir,
    )
    for path in required:
        if not path.exists():
            raise FileNotFoundError(path)
    if args.output_dir.exists():
        raise FileExistsError(f"Refusing existing output directory: {args.output_dir}")
    outputs, metadata = load_vision_study_outputs(args.vision_outputs_cache)
    if metadata.get("split") != args.split:
        raise ValueError("Vision cache split mismatch")
    if metadata.get("checkpoint_sha256") != args.checkpoint_sha256:
        raise ValueError("Vision cache checkpoint hash mismatch")
    if metadata.get("threshold_overrides") is not None:
        raise ValueError("Review input requires checkpoint thresholds without overrides")
    if any(output.split != args.split for output in outputs):
        raise ValueError("Vision cache contains a study from another split")
    study_keys = {output.study_key for output in outputs}
    if len(study_keys) != len(outputs):
        raise ValueError("Duplicate vision study keys")
    fusion = _fusion_by_study(pd.read_csv(args.fusion_predictions_csv, dtype=str).fillna(""), study_keys)
    trace = _similar_trace_by_study(pd.read_csv(args.retrieval_trace_csv, dtype=str), study_keys, args.retrieval_top_k)
    neighbor_ids = {row["neighbor_study_key"] for rows in trace.values() for row in rows}
    from medagentx.reasoning.retrieve import open_retrieval_collection

    collection = open_retrieval_collection(args.vector_db_dir)
    documents = _documents_for_neighbors(collection, neighbor_ids)
    records, gray_cells, deterministic_changes = build_review_records(
        outputs, fusion, trace, documents, margin=args.gray_zone_margin
    )

    args.output_dir.mkdir(parents=True)
    output_path = args.output_dir / "review_inputs.jsonl"
    with output_path.open("w") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
    manifest = {
        "version": REVIEW_INPUT_VERSION,
        "split": args.split,
        "study_count": len(records),
        "label_count": len(DISEASE_LABELS),
        "gray_zone_cells": gray_cells,
        "deterministic_changed_cells": deterministic_changes,
        "checkpoint_sha256": args.checkpoint_sha256,
        "retrieval_top_k": args.retrieval_top_k,
        "gray_zone_margin": args.gray_zone_margin,
        "source_sha256": {
            "vision_outputs_cache": sha256_file(args.vision_outputs_cache),
            "fusion_predictions_csv": sha256_file(args.fusion_predictions_csv),
            "retrieval_trace_csv": sha256_file(args.retrieval_trace_csv),
        },
        "review_inputs_sha256": sha256_file(output_path),
    }
    (args.output_dir / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    print(json.dumps(manifest, indent=2, sort_keys=True), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
