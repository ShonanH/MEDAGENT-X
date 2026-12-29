"""Dependency-light contract tests for the MedGemma backend module."""

from __future__ import annotations

from medagentx.llm.medgemma import (
    DEFAULT_MEDGEMMA_MODEL_ID,
    GENERATION_STRATEGY,
    MINIMUM_TORCH_VERSION,
    MINIMUM_TRANSFORMERS_VERSION,
    _response_contract_text,
    _version_tuple,
)
from medagentx.cli.run_phase2_report_extraction import build_parser


def test_official_model_identifier_is_locked() -> None:
    assert DEFAULT_MEDGEMMA_MODEL_ID == "google/medgemma-1.5-4b-it"


def test_transformers_minimum_support_version() -> None:
    assert MINIMUM_TRANSFORMERS_VERSION == "4.50.0"
    assert _version_tuple("4.50.0") > _version_tuple("4.46.3")
    assert _version_tuple("4.57.1.dev0") >= _version_tuple("4.50.0")


def test_torch_minimum_support_version() -> None:
    assert MINIMUM_TORCH_VERSION == "2.6.0"
    assert _version_tuple("2.5.1+cu121") < _version_tuple(MINIMUM_TORCH_VERSION)
    assert _version_tuple("2.6.0+cu124") >= _version_tuple(MINIMUM_TORCH_VERSION)


def test_phase2_cli_locks_eager_attention() -> None:
    args = build_parser().parse_args(
        ["--reports-csv", "reports.csv", "--output-dir", "output"]
    )
    assert args.attention_implementation == "eager"


def test_medgemma_generation_strategy_is_auditable() -> None:
    assert GENERATION_STRATEGY == "forced_final_channel_schema_prompt_v2"


def test_response_schema_is_serialized_into_generation_prompt() -> None:
    contract = _response_contract_text(
        {"type": "object", "required": ["labels"]}
    )
    assert contract == '{"type":"object","required":["labels"]}'
