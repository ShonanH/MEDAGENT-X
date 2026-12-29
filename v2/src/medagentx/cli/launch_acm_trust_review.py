"""Start one resumable review run without keeping kubectl exec attached."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from medagentx.cli.run_acm_trust_freer_review import MedGemmaServiceBackend


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--review-input-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--model-id", default="google/medgemma-1.5-4b-it")
    parser.add_argument("--citation-policy", choices=("enforce", "audit_only"), default="audit_only")
    parser.add_argument("--max-new-tokens", type=int, default=3072)
    parser.add_argument("--start-index", type=int, default=0)
    parser.add_argument("--max-studies", type=int)
    parser.add_argument("--progress-every", type=int, default=1)
    parser.add_argument("--medgemma-service-url", default="http://127.0.0.1:8765")
    return parser


def _pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    MedGemmaServiceBackend(
        model_id=args.model_id,
        base_url=args.medgemma_service_url,
        timeout_seconds=10,
        max_new_tokens=args.max_new_tokens,
    )
    output = args.output_dir
    output.mkdir(parents=True, exist_ok=True)
    if (output / "review" / "review_summary.json").exists():
        print(f"Review already completed: {output}")
        return 0
    launch_path = output / "launch.json"
    if launch_path.exists():
        previous = json.loads(launch_path.read_text())
        if _pid_running(int(previous["pid"])):
            raise RuntimeError(f"Review is already running with PID {previous['pid']}")

    command = [
        sys.executable, "-u", "-m", "medagentx.cli.run_acm_trust_freer_review",
        "--review-input-dir", str(args.review_input_dir),
        "--output-dir", str(output / "review"),
        "--backend", "medgemma_service",
        "--model-id", args.model_id,
        "--citation-policy", args.citation_policy,
        "--max-new-tokens", str(args.max_new_tokens),
        "--start-index", str(args.start_index),
        "--progress-every", str(args.progress_every),
        "--medgemma-service-url", args.medgemma_service_url,
    ]
    if args.max_studies is not None:
        command.extend(["--max-studies", str(args.max_studies)])
    log_path = output / "review.log"
    with log_path.open("a", buffering=1) as log:
        child = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )
    launch_path.write_text(json.dumps({
        "pid": child.pid,
        "command": command,
        "started_at_utc": datetime.now(timezone.utc).isoformat(),
        "log_path": str(log_path),
    }, indent=2) + "\n")
    print(f"Started review PID {child.pid}; log: {log_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
