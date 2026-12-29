"""Direct Transformers backend for report-only MedGemma extraction."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Mapping

from medagentx.llm.report_evidence_runner import ReportEvidenceModelResponse


DEFAULT_MEDGEMMA_MODEL_ID = "google/medgemma-1.5-4b-it"
MINIMUM_TRANSFORMERS_VERSION = "4.50.0"
MINIMUM_TORCH_VERSION = "2.6.0"
GENERATION_STRATEGY = "forced_final_channel_schema_prompt_v2"


def _response_contract_text(response_schema: Mapping[str, Any]) -> str:
    """Serialize the requested schema into a compact, model-visible contract."""
    return json.dumps(response_schema, ensure_ascii=False, separators=(",", ":"))


class _ForceFirstGeneratedToken:
    """Force only the first generated token, leaving all later logits untouched."""

    def __init__(self, *, prompt_length: int, token_id: int) -> None:
        self.prompt_length = int(prompt_length)
        self.token_id = int(token_id)

    def __call__(self, input_ids: Any, scores: Any) -> Any:
        if int(input_ids.shape[-1]) != self.prompt_length:
            return scores
        forced_scores = scores.new_full(scores.shape, float("-inf"))
        forced_scores[:, self.token_id] = 0
        return forced_scores


def _version_tuple(value: str) -> tuple[int, ...]:
    numbers: list[int] = []
    for component in value.split("."):
        digits = "".join(character for character in component if character.isdigit())
        if not digits:
            break
        numbers.append(int(digits))
    return tuple(numbers)


class TransformersMedGemmaReportEvidenceBackend:
    """Generate deterministic report evidence JSON with MedGemma 1.5 4B."""

    backend_name = "transformers_medgemma"

    def __init__(
        self,
        *,
        model_id: str = DEFAULT_MEDGEMMA_MODEL_ID,
        revision: str | None = None,
        device: str = "cuda",
        dtype: str = "bfloat16",
        attention_implementation: str = "eager",
        max_new_tokens: int = 3072,
        cache_dir: Path | None = None,
    ) -> None:
        if max_new_tokens <= 0:
            raise ValueError("max_new_tokens must be > 0")
        if attention_implementation not in {"eager", "sdpa"}:
            raise ValueError(
                "attention_implementation must be 'eager' or 'sdpa'"
            )
        try:
            import sentencepiece
            import torch
            import transformers
            from transformers import AutoModelForImageTextToText, AutoProcessor
        except ImportError as exc:
            raise RuntimeError(
                "The MedGemma backend requires torch, transformers>=4.50.0, "
                "and sentencepiece. Install requirements-medgemma-nrp.txt."
            ) from exc

        if _version_tuple(transformers.__version__) < _version_tuple(
            MINIMUM_TRANSFORMERS_VERSION
        ):
            raise RuntimeError(
                "MedGemma 1.5 requires transformers>=4.50.0; "
                f"installed={transformers.__version__}"
            )
        if _version_tuple(torch.__version__) < _version_tuple(MINIMUM_TORCH_VERSION):
            raise RuntimeError(
                "MedGemma 1.5 with Transformers 4.57.6 requires torch>=2.6.0 "
                "for Gemma 3 hybrid attention masks; "
                f"installed={torch.__version__}. Install "
                "requirements-medgemma-nrp.txt."
            )
        if device.startswith("cuda") and not torch.cuda.is_available():
            raise RuntimeError("CUDA requested but torch.cuda.is_available() is false")
        if not hasattr(torch, dtype):
            raise ValueError(f"Unsupported torch dtype: {dtype}")

        self.model_id = str(model_id)
        self.requested_revision = revision
        self.device = torch.device(device)
        self.dtype_name = dtype
        self.torch_dtype = getattr(torch, dtype)
        self.attention_implementation = attention_implementation
        self.max_new_tokens = int(max_new_tokens)
        self.cache_dir = Path(cache_dir) if cache_dir is not None else None
        self._torch = torch
        self._transformers_version = transformers.__version__
        self._sentencepiece_version = sentencepiece.__version__

        token = os.getenv("HF_TOKEN") or None
        load_kwargs: dict[str, Any] = {
            "dtype": self.torch_dtype,
            "attn_implementation": self.attention_implementation,
            "revision": revision,
            "cache_dir": str(self.cache_dir) if self.cache_dir is not None else None,
            "token": token,
        }
        load_kwargs = {
            key: value for key, value in load_kwargs.items() if value is not None
        }

        print(
            f"[MedGemma] loading model={self.model_id} device={self.device} "
            f"dtype={self.dtype_name} attention={self.attention_implementation} "
            f"revision={revision or 'default'}"
        )
        load_started = time.perf_counter()
        try:
            self.processor = AutoProcessor.from_pretrained(
                self.model_id,
                revision=revision,
                cache_dir=(str(self.cache_dir) if self.cache_dir is not None else None),
                token=token,
                use_fast=False,
            )
            self.model = AutoModelForImageTextToText.from_pretrained(
                self.model_id,
                **load_kwargs,
            )
        except Exception as exc:
            raise RuntimeError(
                "Unable to load MedGemma. Confirm that the model terms were "
                "accepted for the Hugging Face account and HF_TOKEN is available. "
                f"Original error: {exc}"
            ) from exc
        self.model.to(self.device)
        self.model.eval()
        tokenizer = self.processor.tokenizer
        final_channel_id = tokenizer.convert_tokens_to_ids("<unused95>")
        unknown_id = getattr(tokenizer, "unk_token_id", None)
        self.final_channel_token_id = (
            int(final_channel_id)
            if final_channel_id is not None and final_channel_id != unknown_id
            else None
        )
        self.load_elapsed_seconds = time.perf_counter() - load_started
        self.resolved_revision = str(
            getattr(self.model.config, "_commit_hash", None)
            or revision
            or "unknown"
        )
        print(
            f"[MedGemma] model ready elapsed={self.load_elapsed_seconds:.1f}s "
            f"resolved_revision={self.resolved_revision}"
        )

    @property
    def provenance(self) -> Mapping[str, Any]:
        """Return immutable model/runtime settings captured by the run manifest."""
        return {
            "model_id": self.model_id,
            "requested_revision": self.requested_revision,
            "resolved_revision": self.resolved_revision,
            "device": str(self.device),
            "dtype": self.dtype_name,
            "attention_implementation": self.attention_implementation,
            "max_new_tokens": self.max_new_tokens,
            "do_sample": False,
            "generation_strategy": GENERATION_STRATEGY,
            "force_final_channel": self.final_channel_token_id is not None,
            "processor_use_fast": False,
            "transformers_version": self._transformers_version,
            "sentencepiece_version": self._sentencepiece_version,
            "torch_version": self._torch.__version__,
        }

    def generate(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        response_schema: Mapping[str, Any],
    ) -> ReportEvidenceModelResponse:
        """Generate one deterministic text-only response from the multimodal model."""
        combined_prompt = (
            "SYSTEM INSTRUCTIONS\n"
            f"{system_prompt}\n\n"
            "TASK INPUT\n"
            f"{user_prompt}\n\n"
            "REQUIRED FINAL JSON SCHEMA\n"
            f"{_response_contract_text(response_schema)}\n\n"
            "Return only one JSON value matching this schema. Do not emit analysis, "
            "Markdown, or a bare array."
        )
        messages = [
            {
                "role": "user",
                "content": [{"type": "text", "text": combined_prompt}],
            }
        ]
        inputs = self.processor.apply_chat_template(
            messages,
            add_generation_prompt=True,
            tokenize=True,
            return_dict=True,
            return_tensors="pt",
        )
        inputs = {
            key: value.to(self.device) if hasattr(value, "to") else value
            for key, value in inputs.items()
        }
        input_tokens = int(inputs["input_ids"].shape[-1])
        logits_processors: list[Any] = []
        if self.final_channel_token_id is not None:
            logits_processors.append(
                _ForceFirstGeneratedToken(
                    prompt_length=input_tokens,
                    token_id=self.final_channel_token_id,
                )
            )

        if self.device.type == "cuda":
            self._torch.cuda.synchronize(self.device)
            self._torch.cuda.reset_peak_memory_stats(self.device)
        started = time.perf_counter()
        with self._torch.inference_mode():
            generated = self.model.generate(
                **inputs,
                max_new_tokens=self.max_new_tokens,
                do_sample=False,
                use_cache=True,
                disable_compile=True,
                logits_processor=logits_processors,
            )
        if self.device.type == "cuda":
            self._torch.cuda.synchronize(self.device)
        elapsed = time.perf_counter() - started

        generated_tokens = generated[0][input_tokens:]
        raw_text = self.processor.decode(
            generated_tokens,
            skip_special_tokens=True,
        ).strip()
        output_tokens = int(generated_tokens.shape[-1])
        metadata: dict[str, Any] = {
            "model_id": self.model_id,
            "resolved_revision": self.resolved_revision,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "generation_elapsed_seconds": elapsed,
            "tokens_per_second": output_tokens / elapsed if elapsed > 0 else None,
            "do_sample": False,
            "disable_compile": True,
            "generation_strategy": GENERATION_STRATEGY,
            "attention_implementation": self.attention_implementation,
            "max_new_tokens": self.max_new_tokens,
            "final_channel_forced": bool(logits_processors),
            "hit_max_new_tokens": output_tokens >= self.max_new_tokens,
        }
        if self.device.type == "cuda":
            metadata.update(
                {
                    "cuda_device_name": self._torch.cuda.get_device_name(self.device),
                    "cuda_peak_allocated_bytes": self._torch.cuda.max_memory_allocated(
                        self.device
                    ),
                    "cuda_peak_reserved_bytes": self._torch.cuda.max_memory_reserved(
                        self.device
                    ),
                }
            )
        return ReportEvidenceModelResponse(raw_text=raw_text, metadata=metadata)
