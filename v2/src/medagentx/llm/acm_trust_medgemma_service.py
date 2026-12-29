"""Keep one MedGemma instance loaded for repeated ACM TRUST experiments.

The HTTP listener binds to loopback inside the pod. Experiments send prompts
from the same pod; this service never reads reference labels or runs the Judge.
"""

from __future__ import annotations

import argparse
import json
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

from medagentx.llm.medgemma import TransformersMedGemmaReportEvidenceBackend


MAX_REQUEST_BYTES = 8 * 1024 * 1024


class MedGemmaService(HTTPServer):
    backend: TransformersMedGemmaReportEvidenceBackend
    server_id: str
    generation_count: int
    started_at_utc: str


class Handler(BaseHTTPRequestHandler):
    server: MedGemmaService

    def log_message(self, format: str, *args: Any) -> None:
        print("[MedGemmaService] " + format % args, flush=True)

    def _reply(self, status: int, payload: dict[str, Any]) -> None:
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def do_GET(self) -> None:
        if self.path != "/ready":
            self._reply(404, {"error": "not-found"})
            return
        self._reply(200, {
            "ready": True,
            "server_id": self.server.server_id,
            "started_at_utc": self.server.started_at_utc,
            "generation_count": self.server.generation_count,
            "model_provenance": dict(self.server.backend.provenance),
        })

    def do_POST(self) -> None:
        if self.path != "/generate":
            self._reply(404, {"error": "not-found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_REQUEST_BYTES:
                raise ValueError("invalid request size")
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError("request must be a JSON object")
            system_prompt = payload.get("system_prompt")
            user_prompt = payload.get("user_prompt")
            response_schema = payload.get("response_schema")
            max_new_tokens = payload.get("max_new_tokens", self.server.backend.max_new_tokens)
            if not isinstance(system_prompt, str) or not system_prompt:
                raise ValueError("system_prompt must be nonempty text")
            if not isinstance(user_prompt, str) or not user_prompt:
                raise ValueError("user_prompt must be nonempty text")
            if not isinstance(response_schema, dict):
                raise ValueError("response_schema must be an object")
            if type(max_new_tokens) is not int or not 0 < max_new_tokens <= 8192:
                raise ValueError("max_new_tokens must be an integer from 1 to 8192")
        except (ValueError, UnicodeDecodeError) as exc:
            self._reply(400, {"error": str(exc)})
            return

        backend = self.server.backend
        previous_limit = backend.max_new_tokens
        started = time.perf_counter()
        try:
            backend.max_new_tokens = max_new_tokens
            response = backend.generate(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                response_schema=response_schema,
            )
        except Exception as exc:
            print(f"[MedGemmaService] generation error: {type(exc).__name__}: {exc}", flush=True)
            self._reply(500, {"error": f"{type(exc).__name__}: {exc}"})
            return
        finally:
            backend.max_new_tokens = previous_limit

        self.server.generation_count += 1
        metadata = dict(response.metadata)
        metadata["server_id"] = self.server.server_id
        metadata["generation_index"] = self.server.generation_count
        metadata["request_elapsed_seconds"] = time.perf_counter() - started
        self._reply(200, {"raw_text": response.raw_text, "metadata": metadata})
        print(
            f"[MedGemmaService] completed generation={self.server.generation_count} "
            f"seconds={metadata['request_elapsed_seconds']:.1f}",
            flush=True,
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-id", default="google/medgemma-1.5-4b-it")
    parser.add_argument("--cache-dir", type=Path)
    parser.add_argument("--device", default="cuda")
    parser.add_argument("--dtype", default="bfloat16")
    parser.add_argument("--max-new-tokens", type=int, default=3072)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--ready-file", type=Path, default=Path("/tmp/medagentx-service.ready"))
    args = parser.parse_args(argv)
    args.ready_file.unlink(missing_ok=True)
    backend = TransformersMedGemmaReportEvidenceBackend(
        model_id=args.model_id,
        cache_dir=args.cache_dir,
        device=args.device,
        dtype=args.dtype,
        max_new_tokens=args.max_new_tokens,
    )
    server = MedGemmaService(("127.0.0.1", args.port), Handler)
    server.backend = backend
    server.server_id = str(uuid.uuid4())
    server.generation_count = 0
    server.started_at_utc = datetime.now(timezone.utc).isoformat()
    args.ready_file.write_text(json.dumps({
        "server_id": server.server_id,
        "started_at_utc": server.started_at_utc,
        "model_provenance": dict(backend.provenance),
    }, sort_keys=True) + "\n")
    print(
        f"[MedGemmaService] ready server_id={server.server_id} "
        f"port={args.port} model={args.model_id}",
        flush=True,
    )
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        args.ready_file.unlink(missing_ok=True)
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
