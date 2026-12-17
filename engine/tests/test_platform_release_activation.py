import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import socket
import subprocess

import pytest


def module(name):
    path = Path(__file__).parents[1] / "harbor/scripts" / (name + ".py")
    spec = importlib.util.spec_from_file_location(name, path)
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def release(tmp_path, label):
    root = tmp_path / label
    root.mkdir()
    bootstrap = root / "bootstrap.py"
    bootstrap.write_text("# sealed " + label)
    installer = root / "installer.py"
    installer.write_text("# installer " + label)
    archive = root / "sources.tar.gz"
    archive.write_bytes(b"sealed fixture archive")
    asset = root / "bundle.tar.zst"
    asset.write_bytes(b"sealed fixture asset")
    config = root / "runtime.env"
    config.write_text("export RELEASE=" + label + "\n")
    deployment = root / "deployment.json"
    deployment.write_text(
        json.dumps(
            {
                "hostname_prefix": socket.gethostname(),
                "local_root": str(tmp_path / "local"),
                "bootstrap": {
                    "file": str(bootstrap),
                    "sha256": digest(bootstrap),
                    "installer_file": str(installer),
                    "installer_sha256": digest(installer),
                },
                "configuration": str(config),
                "configuration_sha256": digest(config),
                "sources": {
                    "file": str(archive),
                    "sha256": digest(archive),
                    "target": str(root / "installed-source"),
                },
                "runtime": {
                    "file": str(archive),
                    "sha256": digest(archive),
                    "target": str(root / "installed-runtime"),
                },
                "runtime_files": [
                    {
                        "file": str(asset),
                        "sha256": digest(asset),
                        "target": str(root / "installed-bundle"),
                    }
                ],
                "system_packages": [],
            }
        )
    )
    return deployment


def test_onstart_resolves_only_the_selected_verified_installer(tmp_path):
    dispatcher = module("start_current_platform")
    first = release(tmp_path, "r187")
    second = release(tmp_path, "r188")
    for path in (first, second):
        installer = path.parent / "installer.py"
        installer.write_text("# " + path.parent.name)
        data = json.loads(path.read_bytes())
        data["bootstrap"].update(
            installer_file=str(installer), installer_sha256=digest(installer)
        )
        path.write_text(json.dumps(data))
    current = tmp_path / "current.json"
    installer = module("install_platform_service")
    installer.publish_current(first, current)
    installer.publish_current(second, current)
    assert dispatcher.selected_installer(current).parent.name == "r188"
    (second.parent / "installer.py").write_text("changed")
    with pytest.raises(ValueError, match="pinned digest"):
        dispatcher.selected_installer(current)


def test_cold_boot_system_python_can_promote_and_dispatch(tmp_path):
    python = Path("/usr/bin/python3")
    if not python.is_file():
        pytest.skip("DSW system interpreter is Linux-specific")
    path = release(tmp_path, "r188")
    current = tmp_path / "current.json"
    scripts = Path(__file__).parents[1] / "harbor/scripts"
    command = (
        "import sys;from pathlib import Path;sys.path.insert(0,sys.argv[1]);"
        "from install_platform_service import publish_current;"
        "publish_current(Path(sys.argv[2]),Path(sys.argv[3]))"
    )
    subprocess.run(
        [str(python), "-c", command, str(scripts), str(path), str(current)], check=True
    )
    subprocess.run(
        [
            str(python),
            str(scripts / "start_current_platform.py"),
            "--deployment",
            str(current),
        ],
        check=True,
    )


def test_current_pointer_selects_latest_release_after_local_state_loss(tmp_path):
    installer = module("install_platform_service")
    first = release(tmp_path, "r187")
    second = release(tmp_path, "r188")
    current = tmp_path / "persistent/current.json"
    installer.publish_current(first, current)
    installer.publish_current(second, current)
    local = tmp_path / "local"
    local.mkdir()
    (local / "stale-version").write_text("r181")
    shutil.rmtree(local)
    selected, command = installer.deployment_command(current)
    assert current.resolve() == second
    assert "r188/bootstrap.py" in command
    assert str(current) in command
    assert selected["configuration"].endswith("r188/runtime.env")


@pytest.mark.parametrize("changed", ["bootstrap.py", "runtime.env", "installer.py"])
def test_invalid_release_cannot_replace_current(tmp_path, changed):
    installer = module("install_platform_service")
    first = release(tmp_path, "r187")
    second = release(tmp_path, "r188")
    current = tmp_path / "current.json"
    installer.publish_current(first, current)
    (second.parent / changed).write_text("corrupted")
    with pytest.raises(ValueError, match="release digest"):
        installer.publish_current(second, current)
    assert current.resolve() == first


@pytest.mark.parametrize(
    "fault", ["missing_source", "bad_source", "bad_native", "occupied_target"]
)
def test_unrestorable_assets_cannot_replace_current(tmp_path, fault):
    installer = module("install_platform_service")
    first, second = release(tmp_path, "r187"), release(tmp_path, "r188")
    current = tmp_path / "current.json"
    installer.publish_current(first, current)
    if fault == "missing_source":
        (second.parent / "sources.tar.gz").unlink()
    elif fault == "bad_source":
        (second.parent / "sources.tar.gz").write_bytes(b"corrupted")
    elif fault == "bad_native":
        (second.parent / "bundle.tar.zst").write_bytes(b"corrupted")
    else:
        (second.parent / "installed-source").mkdir()
    with pytest.raises((OSError, ValueError)):
        installer.publish_current(second, current)
    assert current.resolve() == first


def test_cold_install_restores_native_assets_and_rejects_corrupt_bytes(tmp_path):
    runner = module("run_platform_deployment")
    original = tmp_path / "source"
    original.mkdir()
    (original / "code.py").write_text("# selected release")
    archive = tmp_path / "source.tar.gz"
    subprocess.run(["tar", "-czf", str(archive), "-C", str(original), "."], check=True)
    config = tmp_path / "config.env"
    config.write_text("export RELEASE=r188\n")
    native = tmp_path / "native.tar.zst"
    native.write_bytes(b"pinned native clients")
    local = tmp_path / "local"
    deployment = {
        "local_root": str(local),
        "configuration": str(config),
        "configuration_sha256": digest(config),
        "sources": {
            "file": str(archive),
            "sha256": digest(archive),
            "target": str(local / "source"),
        },
        "runtime": {
            "file": str(archive),
            "sha256": digest(archive),
            "target": str(local / "runtime"),
        },
        "runtime_files": [
            {
                "file": str(native),
                "sha256": digest(native),
                "target": str(local / "native/bundle.tar.zst"),
            }
        ],
        "system_packages": [],
    }
    runner.prepare_deployment(deployment)
    shutil.rmtree(local)
    runner.prepare_deployment(deployment)
    assert (local / "native/bundle.tar.zst").read_bytes() == native.read_bytes()
    (local / "native/bundle.tar.zst").write_bytes(b"wrong release")
    with pytest.raises(ValueError, match="runtime asset"):
        runner.prepare_deployment(deployment)


def test_asset_digest_failure_does_not_publish_partial_file(tmp_path):
    runner = module("run_platform_deployment")
    source = tmp_path / "source"
    source.write_bytes(b"truncated")
    destination = tmp_path / "local/native"
    with pytest.raises(ValueError, match="pinned digest"):
        runner.install_file(
            {"file": str(source), "sha256": "0" * 64, "target": str(destination)}
        )
    assert not destination.exists()


def test_system_packages_never_fetch_network_and_reject_version_drift(
    tmp_path, monkeypatch
):
    runner = module("run_platform_deployment")
    archive = tmp_path / "render.deb"
    archive.write_bytes(b"verified deb")
    packages = [
        {
            "file": str(archive),
            "sha256": digest(archive),
            "package": "renderer",
            "version": "1.0",
        }
    ]
    calls = []
    monkeypatch.setattr(
        runner.subprocess, "check_output", lambda *a, **k: "renderer\t1.0"
    )

    def run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(
            argv, 1 if argv[0] == "dpkg-query" else 0, stdout=""
        )

    monkeypatch.setattr(runner.subprocess, "run", run)
    runner.install_system_packages(packages)
    assert calls[-1] == ["dpkg", "--install", str(archive)]
    monkeypatch.setattr(
        runner.subprocess,
        "run",
        lambda argv, **kw: subprocess.CompletedProcess(
            argv, 0, stdout="installed\t0.9"
        ),
    )
    with pytest.raises(ValueError, match="release version"):
        runner.install_system_packages(packages)
