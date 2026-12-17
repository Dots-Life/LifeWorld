from pathlib import Path

import pytest

from lifeworld.time_runtime.host_resources import prepare_host_resources


def test_mapping_capacity_scales_and_never_lowers_host_limit(tmp_path):
    setting = tmp_path / "sys/vm/max_map_count"
    setting.parent.mkdir(parents=True)
    setting.write_text("65530\n")
    result = prepare_host_resources(4096, proc=tmp_path)
    assert result["max_map_count_before"] == 65530
    assert int(setting.read_text()) >= 4096 * 256 + 65536
    setting.write_text("4000000\n")
    assert prepare_host_resources(8192, proc=tmp_path)["max_map_count"] == 4000000


def test_unchangeable_mapping_capacity_fails_before_guest_start(tmp_path, monkeypatch):
    setting = tmp_path / "sys/vm/max_map_count"
    setting.parent.mkdir(parents=True)
    setting.write_text("65530\n")

    def denied(*args, **kwargs):
        raise PermissionError("read-only host setting")

    monkeypatch.setattr(Path, "write_text", denied)
    with pytest.raises(RuntimeError, match="requires vm.max_map_count"):
        prepare_host_resources(4096, proc=tmp_path)
