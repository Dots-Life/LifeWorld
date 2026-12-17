"""Product argument guidance survives contract validation without changing types."""

import pytest

from lifeworld.apps.package_schema import AppPackageError, _validate_value_schema


def test_nested_text_guidance_is_supported_but_not_treated_as_validation():
    _validate_value_schema(
        {
            "type": "object",
            "properties": {
                "local_time": {
                    "type": "string",
                    "description": "Local time, no UTC offset",
                }
            },
            "required": ["local_time"],
            "additionalProperties": False,
        },
        label="schedule",
    )


@pytest.mark.parametrize("invalid", [7, None, [], {}])
def test_description_must_be_text(invalid):
    with pytest.raises(AppPackageError, match="description"):
        _validate_value_schema({"type": "string", "description": invalid}, label="time")
