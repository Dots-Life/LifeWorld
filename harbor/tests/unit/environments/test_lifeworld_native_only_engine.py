import logging

import pytest

from harbor.environments.lifeworld.engine_runtime import (
    EngineRuntimeConfig,
    LifeWorldEngineRuntime,
)


def settings(tmp_path):
    return {
        "engine_image": "registry.invalid/engine:test",
        "engine_task_artifact_root": str(tmp_path / "artifacts"),
        "engine_app_interfaces": {},
        "engine_gui_apps": [],
        "engine_gui_hosts": {},
    }


def test_native_only_engine_retains_time_auth_and_exposes_no_product(tmp_path):
    config = EngineRuntimeConfig.from_kwargs(settings(tmp_path))
    runtime = LifeWorldEngineRuntime(
        session_id="native-only",
        environment_dir=tmp_path,
        config=config,
        logger=logging.getLogger("test"),
    )
    gateway = runtime.render_gateway_config()
    assert config.gui_apps == ()
    assert config.app_interfaces == {}
    assert "listen 8083;" in gateway
    assert f"Bearer {runtime.native_token}" in gateway
    assert "location / { return 404; }" in gateway
    assert "location ^~ /gui/" not in gateway


@pytest.mark.parametrize(
    "field,value",
    [
        ("engine_app_interfaces", {"visa": ["cli"]}),
        ("engine_gui_hosts", {"visa": "qiantong.cn"}),
    ],
)
def test_empty_product_set_does_not_accept_partial_declarations(tmp_path, field, value):
    kwargs = settings(tmp_path)
    kwargs[field] = value
    with pytest.raises(ValueError):
        EngineRuntimeConfig.from_kwargs(kwargs)
