"""Model catalog generation budgets are explicit and validated."""

import pytest
import yaml

from lifeworld.model_service.configuration import configured_models, model_token_limits


@pytest.mark.parametrize(
    "info",
    [
        {"max_input_tokens": 524288},
        {"max_output_tokens": 131072},
        {"max_input_tokens": True, "max_output_tokens": 32768},
        {"max_input_tokens": 524288, "max_output_tokens": False},
        {"max_input_tokens": 32768, "max_output_tokens": 32768},
    ],
)
def test_model_token_limits_reject_partial_invalid_or_no_input_room(info):
    with pytest.raises(ValueError, match="model token limits"):
        model_token_limits(info)


def test_models_without_native_budget_do_not_get_an_invented_limit():
    assert model_token_limits({"supported_endpoints": ["/v1/messages"]}) is None


def test_catalog_validates_limits_before_model_service_start(tmp_path):
    path = tmp_path / "invalid.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "model_list": [
                    {
                        "model_name": "reasoning-model",
                        "litellm_params": {
                            "model": "anthropic/reasoning-model",
                            "api_key": "os.environ/FIXTURE_KEY",
                        },
                        "model_info": {
                            "supported_endpoints": ["/v1/messages"],
                            "max_input_tokens": 524288,
                        },
                    }
                ]
            }
        )
    )
    with pytest.raises(ValueError, match="model token limits"):
        configured_models(path)
