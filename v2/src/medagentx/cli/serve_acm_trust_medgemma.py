"""Keep one MedGemma instance resident while processing frozen review jobs."""

from __future__ import annotations

import hashlib
import importlib
import json
import re
import time
import traceback
from pathlib import Path

from medagentx.llm.medgemma import TransformersMedGemmaReportEvidenceBackend


ROOT = Path("/runs/medagentx/evaluation/acm-trust-medgemma-worker-v1")
REQUESTS = ROOT / "requests"
STATUS = ROOT / "status"
SOURCE_ROOT = Path("/workspace/src/medagentx")
SOURCE_FILES = (
    SOURCE_ROOT / "agents/acm_trust_freer_review.py",
    SOURCE_ROOT / "cli/run_acm_trust_freer_review.py",
    SOURCE_ROOT / "cli/serve_acm_trust_medgemma.py",
)


def source_hashes() -> dict[str, str]:
    return {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in SOURCE_FILES
    }


def write_status(request_id: str, payload: dict) -> None:
    path = STATUS / f"{request_id}.json"
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    temporary.replace(path)


def run_request(request: dict, backend: object) -> None:
    request_id = request["id"]
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,79}", request_id):
        raise ValueError("Request id must use lowercase letters, digits, or hyphens")
    input_dir = Path(request["review_input_dir"])
    output_dir = Path(request["output_dir"])
    if not str(input_dir).startswith("/runs/medagentx/evaluation/acm-trust-"):
        raise ValueError("Input must be a frozen acm-trust package under /runs")
    if not str(output_dir).startswith("/runs/medagentx/evaluation/acm-trust-"):
        raise ValueError("Output must be an acm-trust directory under /runs")
    if request.get("citation_policy", "audit_only") not in {"enforce", "audit_only"}:
        raise ValueError("Unsupported citation policy")
    from medagentx.agents import acm_trust_freer_review
    from medagentx.cli import run_acm_trust_freer_review

    importlib.reload(acm_trust_freer_review)
    runner = importlib.reload(run_acm_trust_freer_review)
    args = [
        "--review-input-dir", str(input_dir),
        "--output-dir", str(output_dir),
        "--backend", "medgemma",
        "--model-id", "google/medgemma-1.5-4b-it",
        "--device", "cuda",
        "--dtype", "bfloat16",
        "--max-new-tokens", "3072",
        "--citation-policy", request.get("citation_policy", "audit_only"),
        "--progress-every", "1",
    ]
    if "start_index" in request:
        args.extend(("--start-index", str(request["start_index"])))
    if "max_studies" in request:
        args.extend(("--max-studies", str(request["max_studies"])))
    if "max_attempts" in request:
        args.extend(("--max-attempts", str(request["max_attempts"])))
    hashes = source_hashes()
    started = time.time()
    write_status(request_id, {
        "state": "running", "started_unix": started,
        "source_sha256": hashes, "request": request,
    })
    print(f"[Worker] starting {request_id} source_sha256={hashes}", flush=True)
    try:
        runner.main(args, backend=backend)
    except Exception as exc:
        write_status(request_id, {
            "state": "failed", "started_unix": started,
            "finished_unix": time.time(), "source_sha256": hashes,
            "error": f"{type(exc).__name__}: {exc}",
            "traceback": traceback.format_exc(), "request": request,
        })
        print(f"[Worker] failed {request_id}: {exc}", flush=True)
        return
    write_status(request_id, {
        "state": "completed", "started_unix": started,
        "finished_unix": time.time(), "source_sha256": hashes,
        "request": request,
    })
    print(f"[Worker] completed {request_id}", flush=True)


def main() -> None:
    REQUESTS.mkdir(parents=True, exist_ok=True)
    STATUS.mkdir(parents=True, exist_ok=True)
    print("[Worker] loading MedGemma once", flush=True)
    backend = TransformersMedGemmaReportEvidenceBackend(
        model_id="google/medgemma-1.5-4b-it",
        revision=None,
        device="cuda",
        dtype="bfloat16",
        max_new_tokens=3072,
        cache_dir=None,
    )
    print("[Worker] ready; watching requests", flush=True)
    while True:
        for path in sorted(REQUESTS.glob("*.json")):
            request_id = path.stem
            if (STATUS / f"{request_id}.json").exists():
                continue
            try:
                request = json.loads(path.read_text())
            except json.JSONDecodeError:
                continue  # A kubectl copy may still be writing this small file.
            if request.get("id") != request_id:
                write_status(request_id, {
                    "state": "failed", "error": "Request id does not match filename"
                })
                continue
            try:
                run_request(request, backend)
            except Exception as exc:
                write_status(request_id, {
                    "state": "failed", "error": f"{type(exc).__name__}: {exc}",
                    "traceback": traceback.format_exc(), "request": request,
                })
                print(f"[Worker] rejected {request_id}: {exc}", flush=True)
        time.sleep(2)


if __name__ == "__main__":
    main()
