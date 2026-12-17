"""Self-service model registration: validation and credential isolation."""
import io
import json
import os
import stat

import pytest
from dotenv import dotenv_values

from lifeworld.model_service import user_models as um

FORM = {"alias": "eval-alias", "api_base": "http://203.0.113.10:18000/v1",
        "upstream_model": "example-model", "max_input_tokens": 524288}


def test_form_builds_a_standard_definition():
    model = um.build_definition(FORM)
    assert model["model_name"] == "eval-alias"
    assert model["litellm_params"]["model"] == "custom_openai/example-model"
    assert model["litellm_params"]["api_key"] == "os.environ/" + um.ANONYMOUS_KEY
    assert model["model_info"]["max_input_tokens"] == 524288
    assert model["model_info"]["max_request_bytes"] == um.DEFAULT_MAX_REQUEST_BYTES
    assert um.credential_owned_by(model)


def test_max_request_bytes_can_be_overridden_or_omitted():
    custom = um.build_definition({**FORM, "max_request_bytes": 8 * 1024 * 1024})
    assert custom["model_info"]["max_request_bytes"] == 8 * 1024 * 1024
    unbounded = um.build_definition({**FORM, "max_request_bytes": None})
    assert "max_request_bytes" not in unbounded["model_info"]
    with pytest.raises(ValueError):
        um.build_definition({**FORM, "max_request_bytes": 1024})


def test_a_key_is_referenced_by_its_own_alias_variable():
    model = um.build_definition({**FORM, "api_key": "sk-secret"})
    assert model["litellm_params"]["api_key"] == "os.environ/" + um.key_variable("eval-alias")


@pytest.mark.parametrize("patch", [
    {"alias": "x"}, {"alias": "bad name"}, {"api_base": "ftp://h"}, {"api_base": "nope"},
    {"max_input_tokens": 10}, {"max_input_tokens": "512k"},
    {"max_output_tokens": 999999, "max_input_tokens": 4096},
    {"supported_endpoints": ["/v1/evil"]}, {"max_parallel_requests": 0},
])
def test_invalid_forms_are_rejected(patch):
    with pytest.raises(ValueError):
        um.build_definition({**FORM, **patch})


def test_user_model_cannot_borrow_an_operator_secret():
    model = um.build_definition(FORM)
    model["litellm_params"]["api_key"] = "os.environ/DEEPSEEK_MAAS_API_KEY"
    assert not um.credential_owned_by(model)


def test_key_file_is_private_and_round_trips(tmp_path):
    path = tmp_path / "user-models.env"
    um.store_key(path, "m1", 'a"b\\c$d#e =x')
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    values = dotenv_values(stream=io.StringIO(path.read_text()), interpolate=False)
    assert values[um.key_variable("m1")] == 'a"b\\c$d#e =x'
    assert values[um.ANONYMOUS_KEY] == um.ANONYMOUS_VALUE
    um.store_key(path, "m1", 'a"b\\c$d#e =x')  # idempotent for the same key
    with pytest.raises(ValueError):
        um.store_key(path, "m1", "different")  # an alias key is never replaced


def test_public_view_never_contains_a_key():
    model = um.build_definition({**FORM, "api_key": "sk-very-secret"})
    view = um.public_view(model, {"protocols": ["openai"], "unavailable_reason": None})
    assert "sk-very-secret" not in json.dumps(view)
    assert view["credential"] == "configured" and view["user_registered"]
    assert um.public_view(um.build_definition(FORM), None)["credential"] == "anonymous"


def test_gateway_resolves_user_keys_without_shadowing_operator_secrets(tmp_path, monkeypatch):
    from lifeworld.model_service.registry import resolved_model
    operator = tmp_path / "models.env"
    operator.write_text(um.key_variable("m2") + '="operator-wins"\nOTHER="x"\n')
    os.chmod(operator, 0o600)
    user = tmp_path / "user.env"
    um.store_key(user, "m2", "user-key")
    um.store_key(user, "m3", "only-user")
    monkeypatch.setenv("LIFEWORLD_MODEL_CREDENTIAL_ENV", str(operator))
    monkeypatch.setenv("LIFEWORLD_USER_MODEL_CREDENTIAL_ENV", str(user))
    m3 = um.build_definition({**FORM, "alias": "m3", "api_key": "only-user"})
    assert resolved_model(m3)["litellm_params"]["api_key"] == "only-user"
    m2 = um.build_definition({**FORM, "alias": "m2", "api_key": "user-key"})
    assert resolved_model(m2)["litellm_params"]["api_key"] == "operator-wins"
