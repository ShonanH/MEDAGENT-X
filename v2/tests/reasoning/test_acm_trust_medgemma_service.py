"""Check that repeated review requests use one loaded model instance."""

from __future__ import annotations

import threading
import unittest
from types import SimpleNamespace

from medagentx.cli.run_acm_trust_freer_review import MedGemmaServiceBackend
from medagentx.llm.acm_trust_medgemma_service import Handler, MedGemmaService


class FakeLoadedModel:
    max_new_tokens = 3072
    provenance = {"model_id": "test-medgemma", "resolved_revision": "test-revision"}

    def generate(self, *, system_prompt, user_prompt, response_schema):
        return SimpleNamespace(
            raw_text='{"decisions":[]}',
            metadata={"input_tokens": 10, "output_tokens": 5},
        )


class MedGemmaServiceTests(unittest.TestCase):
    def test_two_requests_share_model_instance(self):
        server = MedGemmaService(("127.0.0.1", 0), Handler)
        server.backend = FakeLoadedModel()
        server.server_id = "test-server"
        server.started_at_utc = "test-time"
        server.generation_count = 0
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = MedGemmaServiceBackend(
                model_id="test-medgemma",
                base_url=f"http://127.0.0.1:{server.server_port}",
                timeout_seconds=10,
                max_new_tokens=128,
            )
            first = client.generate(
                system_prompt="instructions", user_prompt="first task",
                response_schema={"type": "object"},
            )
            second = client.generate(
                system_prompt="instructions", user_prompt="second task",
                response_schema={"type": "object"},
            )
            self.assertEqual(first.metadata["server_id"], "test-server")
            self.assertEqual(second.metadata["server_id"], "test-server")
            self.assertEqual(first.metadata["generation_index"], 1)
            self.assertEqual(second.metadata["generation_index"], 2)
            self.assertEqual(server.backend.max_new_tokens, 3072)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
