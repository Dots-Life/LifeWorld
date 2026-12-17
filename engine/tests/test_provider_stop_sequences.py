"""v3.6 I-3: declared provider end tokens are sent as ``stop``."""
import pytest

from lifeworld.model_service.callback import apply_provider_stop
from lifeworld.model_service.configuration import (
    configured_model_catalog,
    provider_stop_sequences,
    validate_models,
)
from pathlib import Path

END = "<|endofassistant|>"
ROOT = Path(__file__).resolve().parents[1]


def test_declared_stop_is_added_once_and_client_stops_are_kept():
    data = {"model": "x", "stop": ["\nUser:"]}
    assert apply_provider_stop(data, [END]) == [END]
    assert data["stop"] == ["\nUser:", END]
    assert apply_provider_stop(data, [END]) is None  # idempotent
    assert data["stop"] == ["\nUser:", END]


def test_string_client_stop_and_absent_stop():
    data = {"stop": "STOP"}
    apply_provider_stop(data, [END])
    assert data["stop"] == ["STOP", END]
    data = {}
    apply_provider_stop(data, [END])
    assert data["stop"] == [END]


def test_client_stops_win_when_the_union_exceeds_four():
    data = {"stop": ["a", "b", "c", "d"]}
    assert apply_provider_stop(data, [END]) is None
    assert data["stop"] == ["a", "b", "c", "d"]


def test_models_without_declaration_are_untouched():
    data = {"stop": ["a"]}
    assert apply_provider_stop(data, None) is None and data == {"stop": ["a"]}


def _row(stops):
    return {
        "model_name": "m",
        "litellm_params": {"model": "custom_openai/example-model", "api_key": "os.environ/X"},
        "model_info": {"supported_endpoints": ["/v1/chat/completions"], "provider_stop_sequences": stops},
    }


@pytest.mark.parametrize("bad", [[], [""], "x", ["a", "b", "c", "d", "e"], [1]])
def test_declaration_is_validated(bad):
    with pytest.raises(ValueError, match="provider_stop_sequences"):
        validate_models([_row(bad)])


def test_provider_stop_sequences_extracted_from_model_rows():
    rows = [
        {**_row([END]), "model_name": "eval-a"},
        {**_row([END]), "model_name": "eval-b"},
    ]
    assert provider_stop_sequences(rows) == {"eval-a": [END], "eval-b": [END]}
