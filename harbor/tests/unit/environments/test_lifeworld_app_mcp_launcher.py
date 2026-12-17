"""The installed C launcher accepts the same package IDs as the product bridge."""

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest


@pytest.fixture(scope="module")
def app_id_validator(tmp_path_factory):
    compiler = shutil.which("cc")
    if compiler is None:
        pytest.skip("C compiler is required to verify the installed launcher")
    root = Path(__file__).resolve().parents[3]
    launcher = root / "adapters/lifeworld/app_mcp_server/application_mcp.c"
    work = tmp_path_factory.mktemp("product-launcher")
    source = work / "validate.c"
    source.write_text(
        "#define main installed_launcher_main\n"
        f"#include {json.dumps(str(launcher))}\n"
        "#undef main\n"
        "int main(int argc, char **argv) {\n"
        '    if (argc >= 2 && strcmp(argv[1], "--host") == 0)\n'
        "        return argc == 3 && is_hostname(argv[2]) ? 0 : 1;\n"
        "    return argc == 2 && is_app_id(argv[1]) ? 0 : 64;\n"
        "}\n"
    )
    binary = work / "validate"
    subprocess.run(
        [compiler, "-Wall", "-Wextra", "-Werror", str(source), "-o", str(binary)],
        check=True,
        capture_output=True,
    )
    return binary


@pytest.mark.parametrize("app_id", ["bank", "community-notices", "service_v2", "a-2_b"])
def test_launcher_accepts_product_package_identifiers(app_id_validator, app_id):
    assert subprocess.run([str(app_id_validator), app_id]).returncode == 0


@pytest.mark.parametrize("app_id", ["", "Bank", "../bank", "a/b", "a b", "-a"])
def test_launcher_rejects_invalid_identifiers(app_id_validator, app_id):
    assert subprocess.run([str(app_id_validator), app_id]).returncode == 64


@pytest.mark.parametrize(
    "hostname",
    ["weather.qingyu.cn", "calendar.zncloud.cn", "a-b.example"],
)
def test_launcher_accepts_public_product_hostnames(app_id_validator, hostname):
    assert subprocess.run([str(app_id_validator), "--host", hostname]).returncode == 0


@pytest.mark.parametrize(
    "hostname",
    ["", ".example", "example.", "-example", "example..cn", "a/b", "A.example"],
)
def test_launcher_rejects_invalid_public_hostnames(app_id_validator, hostname):
    assert subprocess.run([str(app_id_validator), "--host", hostname]).returncode != 0


@pytest.fixture
def installed_launcher(tmp_path):
    """Compile the production launcher against an isolated catalogue/runtime."""
    return compile_launcher(tmp_path)


def compile_launcher(tmp_path):
    node = shutil.which("node")
    compiler = shutil.which("cc")
    if os.geteuid() != 0 or not node or not compiler:
        pytest.skip("root-owned launch fixtures, Node and a C compiler are required")
    root = Path(__file__).resolve().parents[3]
    table = tmp_path / "hosts"
    table.write_text("bank bank.example\n")
    table.chmod(0o644)
    bridge = tmp_path / "bridge.js"
    bridge.write_text(
        "process.stdout.write(JSON.stringify({env:process.env,argv:process.argv,"
        "cwd:process.cwd(),uid:process.getuid(),euid:process.geteuid(),"
        "gid:process.getgid(),groups:process.getgroups()}));"
    )
    source = (root / "adapters/lifeworld/app_mcp_server/application_mcp.c").read_text()
    for old, new in {
        '"/etc/app-connector/hosts"': json.dumps(str(table)),
        '"/usr/local/libexec/app-connector/src/index.js"': json.dumps(str(bridge)),
        '"/usr/local/libexec/app-connector"': json.dumps(str(tmp_path)),
        '"/usr/local/bin/node"': json.dumps(node),
        '"/sys/fs/cgroup/user.slice/user-1000.slice/cgroup.procs"': json.dumps(
            str(tmp_path / "cgroup.procs")
        ),
    }.items():
        source = source.replace(old, new)
    code = tmp_path / "launcher.c"
    code.write_text(source)
    binary = tmp_path / "app-connector"
    subprocess.run(
        [compiler, "-Wall", "-Wextra", "-Werror", str(code), "-o", str(binary)],
        check=True,
    )
    return binary, table


def test_setuid_launcher_reads_sealed_table_then_drops_all_privileges():
    # Use a traversable directory outside pytest's root-only parent. Only the
    # privileged C launcher can access these two controller-owned files.
    with tempfile.TemporaryDirectory(prefix="lifeworld-launcher-") as directory:
        work = Path(directory)
        work.chmod(0o755)
        binary, table = compile_launcher(work)
        table.chmod(0o600)
        cgroup = work / "cgroup.procs"
        cgroup.write_text("")
        cgroup.chmod(0o600)
        binary.chmod(0o4755)
        result = subprocess.run(
            [str(binary), "bank", "--host", "bank.example", "--list-tools"],
            user=1000,
            group=1000,
            extra_groups=[1234],
            env={"NODE_OPTIONS": "--require=/nonexistent-preload.js"},
            check=True,
            capture_output=True,
            text=True,
        )
        data = json.loads(result.stdout)
        assert data["uid"] == data["euid"] == data["gid"] == 1000
        assert set(data["groups"]) <= {1000}
        assert data["env"]["APPLICATION_HOST"] == "bank.example"
        assert cgroup.read_text().strip().isdigit()


def test_real_launcher_discards_node_preload_and_untrusted_environment(
    installed_launcher, tmp_path
):
    binary, _ = installed_launcher
    marker = tmp_path / "injected"
    preload = tmp_path / "preload.js"
    preload.write_text(
        f"require('fs').writeFileSync({json.dumps(str(marker))}, 'executed');"
    )
    output = subprocess.run(
        [str(binary), "bank", "--host", "bank.example", "--list-tools"],
        env={
            **os.environ,
            "NODE_OPTIONS": f"--require={preload}",
            "NODE_PATH": str(tmp_path),
            "APPLICATION_HOST": "mailbox.example",
            "HTTP_PROXY": "http://attacker.invalid",
            "DESKTOP_MODEL_API_KEY": "fixture-secret",
        },
        check=True,
        capture_output=True,
        text=True,
    )
    data = json.loads(output.stdout)
    assert not marker.exists()
    assert data["env"] == {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": "/home/user",
        "LANG": "C.UTF-8",
        "TMPDIR": "/tmp",
        "APPLICATION_HOST": "bank.example",
    }
    assert data["argv"][-2:] == ["bank", "--list-tools"]
    assert data["cwd"] == str(tmp_path)


@pytest.mark.parametrize(
    "app, host", [("mailbox", "mailbox.example"), ("bank", "mailbox.example")]
)
def test_launcher_rejects_gui_only_app_or_host_substitution(
    installed_launcher, app, host
):
    binary, _ = installed_launcher
    result = subprocess.run(
        [str(binary), app, "--host", host], capture_output=True, text=True
    )
    assert result.returncode == 69 and not result.stdout


@pytest.mark.parametrize("tamper", ["writable", "symlink", "malformed"])
def test_launcher_requires_a_protected_valid_catalogue(installed_launcher, tamper):
    binary, table = installed_launcher
    if tamper == "writable":
        table.chmod(0o666)
    elif tamper == "symlink":
        destination = table.with_suffix(".original")
        table.rename(destination)
        table.symlink_to(destination)
    else:
        table.write_text("bank bank.example extra\n")
    result = subprocess.run(
        [str(binary), "bank", "--host", "bank.example"], capture_output=True
    )
    assert result.returncode == 69 and not result.stdout
