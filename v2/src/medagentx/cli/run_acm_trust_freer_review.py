"""Run an audited MedGemma or Qwen editor on frozen review inputs."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping

from medagentx.agents import acm_trust_freer_review as reviewer_module
from medagentx.agents.acm_trust_freer_review import (
    FatalReviewBackendError,
    RESPONSE_SCHEMA,
    policy_version,
    review_study,
    system_prompt,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--review-input-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--backend", choices=("medgemma", "medgemma_service", "ollama"), required=True)
    parser.add_argument("--model-id", required=True)
    parser.add_argument("--model-revision", default=None)
    parser.add_argument("--model-cache-dir", type=Path, default=None)
    parser.add_argument("--device", default="cuda")
    parser.add_argument("--dtype", choices=("bfloat16", "float16"), default="bfloat16")
    parser.add_argument("--max-new-tokens", type=int, default=3072)
    parser.add_argument("--medgemma-service-url", default="http://127.0.0.1:8765")
    parser.add_argument("--medgemma-service-timeout-seconds", type=int, default=900)
    parser.add_argument("--ollama-base-url", default="http://localhost:11434")
    parser.add_argument("--ollama-timeout-seconds", type=int, default=600)
    parser.add_argument("--start-index", type=int, default=0)
    parser.add_argument("--max-studies", type=int, default=None)
    parser.add_argument("--max-attempts", type=int, default=2)
    parser.add_argument("--citation-policy", choices=("enforce", "audit_only"), default="enforce")
    parser.add_argument("--progress-every", type=int, default=10)
    return parser


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class OllamaReviewBackend:
    def __init__(self, *, model_id: str, base_url: str, timeout_seconds: int) -> None:
        from medagentx.llm.ollama import OllamaClient, OllamaConfig

        self.model_id = model_id
        self.client = OllamaClient(OllamaConfig(
            model=model_id,
            base_url=base_url,
            temperature=0.0,
            timeout_seconds=timeout_seconds,
        ))

    @property
    def provenance(self) -> Mapping[str, Any]:
        return {
            "backend": "ollama",
            "model_id": self.model_id,
            "base_url": self.client.config.base_url,
            "temperature": 0.0,
            "timeout_seconds": self.client.config.timeout_seconds,
        }

    def generate(
        self, *, system_prompt: str, user_prompt: str, response_schema: Mapping[str, Any]
    ) -> SimpleNamespace:
        started = time.perf_counter()
        response = self.client._post_json("/api/chat", {
            "model": self.model_id,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "stream": False,
            "format": dict(response_schema),
            "options": {"temperature": 0},
        })
        message = response.get("message")
        if not isinstance(message, dict) or not isinstance(message.get("content"), str):
            raise ValueError("Ollama response has no text content")
        metadata = {
            "model": response.get("model"),
            "prompt_eval_count": response.get("prompt_eval_count"),
            "eval_count": response.get("eval_count"),
            "total_duration_ns": response.get("total_duration"),
            "eval_duration_ns": response.get("eval_duration"),
            "client_elapsed_seconds": time.perf_counter() - started,
        }
        return SimpleNamespace(raw_text=message["content"], metadata=metadata)


class MedGemmaServiceBackend:
    """Send prompts to the already loaded model in the same pod."""

    def __init__(
        self, *, model_id: str, base_url: str, timeout_seconds: int,
        max_new_tokens: int,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("medgemma-service-timeout-seconds must be positive")
        self.model_id = model_id
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.max_new_tokens = max_new_tokens
        with urllib.request.urlopen(self.base_url + "/ready", timeout=10) as response:
            ready = json.load(response)
        if not isinstance(ready, dict) or ready.get("ready") is not True:
            raise RuntimeError("MedGemma service is not ready")
        self.server_id = ready.get("server_id")
        model_provenance = ready.get("model_provenance")
        if not isinstance(self.server_id, str) or not isinstance(model_provenance, dict):
            raise RuntimeError("MedGemma service returned incomplete provenance")
        if model_provenance.get("model_id") != model_id:
            raise ValueError("MedGemma service model differs from requested model")
        self._provenance = {
            "backend": "medgemma_service",
            "base_url": self.base_url,
            "server_id": self.server_id,
            "started_at_utc": ready.get("started_at_utc"),
            "model_provenance": model_provenance,
        }

    @property
    def provenance(self) -> Mapping[str, Any]:
        return self._provenance

    def generate(
        self, *, system_prompt: str, user_prompt: str,
        response_schema: Mapping[str, Any],
    ) -> SimpleNamespace:
        request = urllib.request.Request(
            self.base_url + "/generate",
            data=json.dumps({
                "system_prompt": system_prompt,
                "user_prompt": user_prompt,
                "response_schema": dict(response_schema),
                "max_new_tokens": self.max_new_tokens,
            }, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_seconds) as response:
                payload = json.load(response)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise FatalReviewBackendError(
                f"MedGemma service returned HTTP {exc.code}: {detail}"
            ) from exc
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            raise FatalReviewBackendError(f"MedGemma service request failed: {exc}") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("raw_text"), str):
            raise FatalReviewBackendError("MedGemma service returned no text")
        metadata = payload.get("metadata")
        if not isinstance(metadata, dict) or metadata.get("server_id") != self.server_id:
            raise FatalReviewBackendError("MedGemma service instance changed during this review")
        return SimpleNamespace(raw_text=payload["raw_text"], metadata=metadata)


def _read_inputs(path: Path, expected_count: int) -> list[dict[str, Any]]:
    rows = []
    with path.open() as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                raise ValueError(f"Blank review-input line {line_number}")
            row = json.loads(line)
            if not isinstance(row, dict) or not isinstance(row.get("study_key"), str):
                raise ValueError(f"Invalid review-input line {line_number}")
            rows.append(row)
    if len(rows) != expected_count:
        raise ValueError(f"Review-input count mismatch: {len(rows)} != {expected_count}")
    if len({row["study_key"] for row in rows}) != len(rows):
        raise ValueError("Duplicate review-input study keys")
    return rows


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    temp_path = path.with_name(path.name + ".tmp")
    with temp_path.open("w") as handle:
        json.dump(payload, handle, ensure_ascii=False, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp_path, path)


def _make_backend(args: argparse.Namespace) -> Any:
    if args.backend == "medgemma_service":
        return MedGemmaServiceBackend(
            model_id=args.model_id,
            base_url=args.medgemma_service_url,
            timeout_seconds=args.medgemma_service_timeout_seconds,
            max_new_tokens=args.max_new_tokens,
        )
    if args.backend == "ollama":
        return OllamaReviewBackend(
            model_id=args.model_id,
            base_url=args.ollama_base_url,
            timeout_seconds=args.ollama_timeout_seconds,
        )
    from medagentx.llm.medgemma import TransformersMedGemmaReportEvidenceBackend

    return TransformersMedGemmaReportEvidenceBackend(
        model_id=args.model_id,
        revision=args.model_revision,
        device=args.device,
        dtype=args.dtype,
        max_new_tokens=args.max_new_tokens,
        cache_dir=args.model_cache_dir,
    )


def _run_config(args: argparse.Namespace, manifest: Mapping[str, Any], package_hash: str) -> dict[str, Any]:
    return {
        "policy_version": policy_version(args.citation_policy),
        "citation_policy": args.citation_policy,
        "split": manifest["split"],
        "review_input_version": manifest["version"],
        "review_input_sha256": package_hash,
        "checkpoint_sha256": manifest["checkpoint_sha256"],
        "backend": args.backend,
        "model_id": args.model_id,
        "model_revision": args.model_revision,
        "device": args.device if args.backend in {"medgemma", "medgemma_service"} else None,
        "dtype": args.dtype if args.backend in {"medgemma", "medgemma_service"} else None,
        "max_new_tokens": args.max_new_tokens if args.backend in {"medgemma", "medgemma_service"} else None,
        "medgemma_service_url": args.medgemma_service_url if args.backend == "medgemma_service" else None,
        "medgemma_service_timeout_seconds": args.medgemma_service_timeout_seconds if args.backend == "medgemma_service" else None,
        "ollama_base_url": args.ollama_base_url if args.backend == "ollama" else None,
        "ollama_timeout_seconds": args.ollama_timeout_seconds if args.backend == "ollama" else None,
        "start_index": args.start_index,
        "max_studies": args.max_studies,
        "max_attempts": args.max_attempts,
        "system_prompt_sha256": hashlib.sha256(
            system_prompt(args.citation_policy).encode()
        ).hexdigest(),
        "response_schema_sha256": hashlib.sha256(
            json.dumps(RESPONSE_SCHEMA, sort_keys=True).encode()
        ).hexdigest(),
        "runner_source_sha256": sha256_file(Path(__file__)),
        "reviewer_source_sha256": sha256_file(Path(reviewer_module.__file__)),
    }


def main(argv: list[str] | None = None, *, backend: Any | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.start_index < 0 or args.max_attempts <= 0 or args.progress_every <= 0:
        raise ValueError("start-index, max-attempts, and progress-every must be valid")
    if args.max_studies is not None and args.max_studies <= 0:
        raise ValueError("max-studies must be positive")
    input_path = args.review_input_dir / "review_inputs.jsonl"
    manifest_path = args.review_input_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    package_hash = sha256_file(input_path)
    if package_hash != manifest["review_inputs_sha256"]:
        raise ValueError("Frozen review input hash mismatch")
    if manifest["retrieval_top_k"] != 10 or manifest["gray_zone_margin"] != 0.15:
        raise ValueError("Review input uses an unexpected retrieval or gray-zone setting")
    inputs = _read_inputs(input_path, int(manifest["study_count"]))
    selected = inputs[args.start_index:]
    if args.max_studies is not None:
        selected = selected[: args.max_studies]
    if not selected:
        raise ValueError("No review input studies selected")

    config = _run_config(args, manifest, package_hash)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    config_path = args.output_dir / "run_config.json"
    if config_path.exists():
        if json.loads(config_path.read_text()) != config:
            raise ValueError("Existing reviewer output has incompatible run settings")
    else:
        _write_json_atomic(config_path, config)
    pending = [
        (index, row)
        for index, row in enumerate(selected, start=args.start_index)
        if not (args.output_dir / f"study_{index:06d}.json").exists()
    ]
    print(
        f"[FreerReview] split={manifest['split']} backend={args.backend} "
        f"model={args.model_id} selected={len(selected)} pending={len(pending)}",
        flush=True,
    )
    if pending:
        backend = backend if backend is not None else _make_backend(args)
        _write_json_atomic(args.output_dir / "model_provenance.json", dict(backend.provenance))
        started = time.perf_counter()
        for completed, (index, record) in enumerate(pending, start=1):
            audit = review_study(
                record, backend, max_attempts=args.max_attempts,
                citation_policy=args.citation_policy,
            )
            _write_json_atomic(args.output_dir / f"study_{index:06d}.json", audit)
            if completed == 1 or completed % args.progress_every == 0 or completed == len(pending):
                changed = sum(
                    decision["final_status"] != decision["deterministic_status"]
                    for decision in audit["decisions"]
                )
                print(
                    f"[FreerReview] completed {completed}/{len(pending)} "
                    f"study_index={index} edited_labels={changed} "
                    f"elapsed={time.perf_counter() - started:.1f}s",
                    flush=True,
                )
    paths = [
        args.output_dir / f"study_{index:06d}.json"
        for index in range(args.start_index, args.start_index + len(selected))
    ]
    if not all(path.exists() for path in paths):
        raise RuntimeError("Review output is incomplete")
    audits = [json.loads(path.read_text()) for path in paths]
    if [audit["study_key"] for audit in audits] != [row["study_key"] for row in selected]:
        raise ValueError("Saved reviewer studies do not match frozen input order")
    summary = {
        **config,
        "study_count": len(audits),
        "llm_called_studies": sum(bool(audit["llm_called"]) for audit in audits),
        "llm_attempts": sum(len(audit["attempts"]) for audit in audits),
        "eligible_cells": sum(len(audit["decisions"]) for audit in audits),
        "applied_edits": sum(
            decision["final_status"] != decision["deterministic_status"]
            for audit in audits for decision in audit["decisions"]
        ),
        "fallback_cells": sum(
            not decision["applied"] for audit in audits for decision in audit["decisions"]
        ),
        "citation_issue_cells": sum(
            bool(decision["citation_issue"])
            for audit in audits for decision in audit["decisions"]
        ),
        "edited_cells_with_citation_issue": sum(
            decision["final_status"] != decision["deterministic_status"]
            and bool(decision["citation_issue"])
            for audit in audits for decision in audit["decisions"]
        ),
        "review_elapsed_seconds": sum(float(audit["elapsed_seconds"]) for audit in audits),
    }
    _write_json_atomic(args.output_dir / "review_summary.json", summary)
    print(json.dumps(summary, indent=2, sort_keys=True), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
