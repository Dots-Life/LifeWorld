"""Working-tree compiler and image identity checks without Pods or network."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def image_for(root):
    env = dict(os.environ)
    env.pop("TAG", None)
    return subprocess.check_output(
        [
            "bash",
            str(root / "harbor/scripts/build_engine_image.sh"),
            "--print-image",
        ],
        env=env,
        text=True,
    ).strip()


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


@pytest.fixture
def repository(tmp_path):
    repo = tmp_path / "repository"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "release-test@example.invalid")
    git(repo, "config", "user.name", "Release test")
    for name in ("lifeworld", "worldengine_sdk", "packages", "contracts"):
        (repo / name).mkdir()
        (repo / name / "identity.txt").write_text("committed\n")
    (repo / "harbor").mkdir()
    for name in (
        "scripts/build_engine_image.sh",
        "scripts/engine_source_identity.py",
        "scripts/stage_engine_sources.py",
        "scripts/check_engine_image.py",
        "scripts/run_human_ops_pool.sh",
        "scripts/service_owner.sh",
    ):
        (repo / "harbor" / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / "harbor" / name, repo / "harbor" / name)
    task = repo / "demo/task"
    task.mkdir(parents=True)
    (task / "task.json").write_text('{"source":"committed"}\n')
    (repo / ".gitignore").write_text("harbor/runs/\n")
    (repo / "VERSION").write_bytes((ROOT / "VERSION").read_bytes())
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "fixture release")
    return repo


def test_identity_tracks_engine_but_is_independent_of_content_releases(repository):
    original = image_for(repository)
    (repository / "README.md").write_text("documentation only")
    assert image_for(repository) == original
    (repository / "lifeworld/identity.txt").write_text("dirty source")
    changed = image_for(repository)
    assert changed != original
    (repository / "packages/new-app.py").write_text("new app")
    assert image_for(repository) == changed
    shutil.rmtree(repository / "packages")
    assert image_for(repository) == changed
    (repository / "worldengine_sdk/identity.txt").write_text("new capability")
    assert image_for(repository) != changed


@pytest.mark.parametrize("explicit_dataset_root", [True, False])
def test_pool_launch_uses_working_sources_and_matching_image(
    repository, tmp_path, explicit_dataset_root
):
    original = repository / "harbor"
    (original / "scripts/build_cua_suite.py").write_text("""import json,os,sys
from pathlib import Path
out=Path(sys.argv[sys.argv.index('--output')+1]);out.mkdir(parents=True,exist_ok=True)
task=Path(sys.argv[sys.argv.index('--task-packages')+1])
(out/'compiled.json').write_text(json.dumps({'compiler':str(Path(__file__).resolve().parents[2]),'task':str(task),'data_root':os.environ['LIFEWORLD_DATASET_ROOT'],'host_path':os.environ['LIFEWORLD_DATASET_HOST_PATH']}))
""")
    (original / "scripts/render_cua_job.py").write_text("""import os,sys
from pathlib import Path
out=Path(sys.argv[sys.argv.index('--output')+1]);out.parent.mkdir(parents=True,exist_ok=True)
out.write_text(os.environ['LIFEWORLD_ENGINE_IMAGE'])
""")
    (original / "scripts/model_gateway.sh").write_text(
        'start_model_gateway() { export LIFEWORLD_MODEL_GATEWAY_STATE="$HERE/gateway"; }\n'
        "model_proxy_host() { printf '127.0.0.1\\n'; }\n"
        "cleanup_model_proxy() { :; }\n"
    )
    (original / "scripts/render_launch_catalog.py").write_text(
        "import sys\nfrom pathlib import Path\nPath(sys.argv[sys.argv.index('--output')+1]).write_text('{}')\n"
    )
    git(repository, "add", ".")
    git(repository, "commit", "-qm", "launcher fixture scripts")
    (repository / "lifeworld/uncommitted.py").write_text("working source")
    image = image_for(repository)
    harbor = tmp_path / "harbor"
    module = harbor / "src/harbor/human_ops"
    module.mkdir(parents=True)
    (module.parent / "__init__.py").write_text("")
    (module / "__init__.py").write_text("")
    (module / "launch.py").write_text("""import json,os,sys
from pathlib import Path
Path(os.environ['CAPTURE_LAUNCH']).write_text(json.dumps(sys.argv[1:]))
""")
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "aliyun").write_text("#!/bin/sh\nexit 0\n")
    (tools / "aliyun").chmod(0o755)
    (tools / "pdfinfo").write_text("#!/bin/sh\nexit 0\n")
    (tools / "pdfinfo").chmod(0o755)
    (tools / "pdftotext").write_text("#!/bin/sh\nexit 0\n")
    (tools / "pdftotext").chmod(0o755)
    kube = tmp_path / "kubeconfig"
    kube.write_text("offline")
    profile = tmp_path / "model.env"
    profile.write_text(
        "LIFEWORLD_MODEL_PROTOCOL=openai\nLIFEWORLD_MODEL_NAME=offline\n"
    )
    suite = tmp_path / "suite"
    config = tmp_path / "config.env"
    config.write_text(
        "\n".join(
            [
                f"HARBOR_ROOT={harbor}",
                f"HARBOR_PYTHON={sys.executable}",
                f"KUBECONFIG_PATH={kube}",
                "LIFEWORLD_ENGINE_GATEWAY_HOST=127.0.0.1",
                "LIFEWORLD_ENGINE_AUTO_BUILD=0",
                f"LIFEWORLD_ENGINE_IMAGE={image}",
                f"LIFEWORLD_MANUAL_TASK_PACKAGE={repository}/demo/task",
                f"LIFEWORLD_CUA_SUITE_DIR={suite}",
                f"LIFEWORLD_DEVELOPMENT_ROOT={original}/development",
                f"LIFEWORLD_DEVELOPMENT_INBOX={original}/inbox",
                f"LIFEWORLD_DATASET_ROOT={repository}/data"
                if explicit_dataset_root
                else "",
                "LIFEWORLD_MODEL_NAME=offline",
                "LIFEWORLD_MODEL_PROTOCOL=openai",
                f"LIFEWORLD_MODEL_CREDENTIAL_ENV={profile}",
                "dsw_host=",
                "JUPYTER_NAME=",
            ]
        )
        + "\n"
    )
    capture = tmp_path / "launch.json"
    environment = dict(
        os.environ,
        PATH=str(tools) + os.pathsep + os.environ["PATH"],
        CAPTURE_LAUNCH=str(capture),
    )
    environment.pop("LIFEWORLD_DATASET_ROOT", None)
    environment.pop("LIFEWORLD_DATASET_HOST_PATH", None)
    (original / "runs").mkdir()
    result = subprocess.run(
        [
            "bash",
            str(original / "scripts/run_human_ops_pool.sh"),
            "--config",
            str(config),
            "--slots",
            "0",
        ],
        env=environment,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    arguments = json.loads(capture.read_text())
    assert arguments[arguments.index("--world-engine-root") + 1] == str(repository)
    assert "--promotion-source-root" not in arguments
    assert arguments[arguments.index("--development-root") + 1] == str(
        original / "development"
    )
    assert arguments[arguments.index("--development-inbox") + 1] == str(
        original / "inbox"
    )
    suite_runs = [path for path in suite.iterdir() if path.is_dir()]
    assert len(suite_runs) == 1
    compiled = json.loads((suite_runs[0] / "compiled.json").read_text())
    assert compiled["compiler"] == str(repository)
    assert compiled["task"] == str(Path(str(repository)) / "demo/task")
    expected_data = repository / (
        "data" if explicit_dataset_root else "packages/dataset/releases"
    )
    assert compiled["data_root"] == str(expected_data)
    assert compiled["host_path"] == str(expected_data)
