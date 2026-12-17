"""v3.6 F-11/F-1: what a careful agent sees by probing must look like a personal PC.

Static checklist over every source that becomes agent-visible: installed paths
(`ls /usr/local/lib /opt`), process command lines (`ps aux`), cgroup names
(`cat /proc/self/cgroup`), `/etc/hosts`, `/etc/hostname`, `/etc/resolv.conf`,
the kernel identity (`uname -a`) and the shell environment (`env`). The real
guest probe (`scripts/audit_guest_surface.py`) checks the built image; this test
keeps the sources from regressing between image builds.
"""

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HARBOR = ROOT.parents[2] / "dots-harbor"
GUEST = ROOT / "harbor/native_guest"

# Words that reveal an evaluation runtime, the project or a private gateway.
FORBIDDEN = re.compile(
    r"lifeworld|computer-runtime|desktop-computer|application-mcp|desktop-control-mcp"
    r"|computer-session|work_cli|\bharbor\b|\bnex\b|AI_AGENT|192\.168\.254\.1"
    r"|workstation|application-clients",
    re.IGNORECASE,
)


def _string_constants(path: Path):
    """String literals a Python guest program writes or executes."""
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.value


def _guest_paths(value: str) -> bool:
    return value.startswith(("/usr/", "/opt/", "/var/", "/etc/", "/sys/fs/cgroup", "0::/"))


@pytest.mark.parametrize(
    "source",
    [
        GUEST / "guest_paths.py",
        GUEST / "init.py",
        GUEST / "desktop_products.py",
        ROOT / "lifeworld/time_runtime/guest_session.py",
        ROOT / "lifeworld/time_runtime/guest_setup.py",
        ROOT / "lifeworld/time_runtime/daemon.py",
        ROOT / "lifeworld/task_package/environment.py",
    ],
    ids=lambda p: p.name,
)
def test_installed_paths_and_cgroups_are_ordinary(source):
    leaks = [v for v in _string_constants(source) if _guest_paths(v) and FORBIDDEN.search(v)]
    assert not leaks, leaks


def test_cgroup_scopes_look_like_a_systemd_user_session():
    from lifeworld.time_runtime import guest_session

    assert str(guest_session.GROUP) == "/sys/fs/cgroup/user.slice/user-1000.slice"
    assert (guest_session.WORK, guest_session.WORK_CLI, guest_session.BACKGROUND) == (
        "session-2.scope",
        "vte-spawn-1.scope",
        "app-cron.scope",
    )
    # The guest kernel enforces isolation on exactly these visible names.
    for patch in (
        "linux-6.16-controlled-gateway.patch",
        "linux-6.16-guest-control-visibility.patch",
    ):
        text = (ROOT / "experiments/unified_time" / patch).read_text()
        added = "\n".join(line for line in text.splitlines() if line.startswith("+"))
        assert '"user-1000.slice"' in added
        assert not re.search(r'"(work|work_cli|background|computer-session)"', added)


def test_shell_launchers_and_connectors_use_the_same_scopes():
    sandbox = (GUEST / "shell_sandbox.c").read_text()
    assert '"/sys/fs/cgroup/user.slice/user-1000.slice/vte-spawn-1.scope/cgroup.procs"' in sandbox
    assert 'LW_TRUSTED_CGROUP "0::/user.slice/user-1000.slice"' in sandbox
    connector = HARBOR / "adapters/lifeworld/app_mcp_server/application_mcp.c"
    if connector.exists():
        text = connector.read_text()
        assert '"0::/user.slice/user-1000.slice"' in text
        assert "computer-session" not in text


def test_hosts_hostname_and_resolver_are_stock():
    from lifeworld.time_runtime import guest_setup

    hosts = guest_setup.stock_hosts("alice-laptop")
    assert hosts.startswith("127.0.0.1\tlocalhost\n127.0.1.1\talice-laptop\n")
    assert "ip6-localhost" in hosts and not FORBIDDEN.search(hosts)
    init = (GUEST / "init.py").read_text()
    assert 'command(["hostname", "workstation"])' not in init
    image = (GUEST / "assemble_image.py").read_text()
    assert '"etc/hostname").write_text("ubuntu\\n")' in image
    assert '"workstation"' not in image
    # Product routing stays in the root-only resolver table, never /etc/hosts.
    setup = (ROOT / "lifeworld/time_runtime/guest_setup.py").read_text()
    assert "SYSTEM_HOSTS.write_text(stock_hosts(hostname))" in setup
    assert guest_setup.HOSTNAME.fullmatch("alice-laptop")
    assert not guest_setup.HOSTNAME.fullmatch("workstation-lifeworld_1")


def test_kernel_identity_reads_like_a_distribution_kernel():
    build = (ROOT / "experiments/unified_time/build_kernel.py").read_text()
    assert '"--set-str", "LOCALVERSION", "-29-generic"' in build
    assert '"KBUILD_BUILD_VERSION": "29~22.04.1-Ubuntu SMP PREEMPT_DYNAMIC"' in build
    assert '"KBUILD_BUILD_TIMESTAMP": "2026-09-21 00:00:00 +0000"' not in build


def test_agent_shell_environment_drops_agent_and_endpoint_variables():
    sandbox = (GUEST / "shell_sandbox.c").read_text()
    for prefix in ("AI_AGENT", "CLAUDE_CODE_", "ANTHROPIC_", "OPENAI_BASE_URL", "CODEX_"):
        assert f'"{prefix}"' in sandbox, prefix


def test_model_endpoint_is_a_name_not_a_private_address():
    environment = HARBOR / "src/harbor/environments/lifeworld/environment.py"
    if not environment.exists():
        pytest.skip("dots-harbor checkout absent")
    text = environment.read_text()
    assert 'GUEST_MODEL_HOST = "assistant.home.arpa"' in text
    assert '"http://192.168.254.1:8000"' not in text


def test_display_cookie_does_not_depend_on_the_hostname():
    """v3.6 F-11: product setup renames the machine after X11 has started."""
    init = (GUEST / "init.py").read_text()
    assert '"add", ":0", "."' not in init
    assert '"nmerge", "-"' in init
    tree = ast.parse(init)
    helper = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "xauth_wild_entry"
    )
    namespace = {"re": re}
    exec(compile(ast.Module([helper], []), "init.py", "exec"), namespace)
    entry = namespace["xauth_wild_entry"](0, "0123456789abcdef" * 2)
    # FamilyWild (0xffff), empty address: libXau matches it for any hostname.
    assert entry == (
        "ffff 0000  0001 30 0012 4d49542d4d414749432d434f4f4b49452d31 "
        "0010 0123456789abcdef0123456789abcdef\n"
    )
    with pytest.raises(ValueError):
        namespace["xauth_wild_entry"](0, "not-a-cookie")


def test_shell_reaches_product_websites_but_not_private_surfaces():
    """v3.6 F-1: the guest kernel no longer denies product HTTP(S) to a shell."""
    text = (ROOT / "experiments/unified_time/linux-6.16-controlled-gateway.patch").read_text()
    added = "\n".join(line[1:] for line in text.splitlines() if line.startswith("+"))
    start = added.index("bool uml_tt_product_connect_blocked(const struct sockaddr *address)\n{")
    blocked = added[start : added.index("\n}\n", start)]
    assert "htons(443)" not in blocked and "htons(80)" not in blocked
    # The installed-client bridge and the model port for tool children remain.
    assert ">= 19000" in blocked and "htons(8000) && uml_tt_work_cli()" in blocked
    # Product private files (sessions, browser profile, catalogue) stay denied.
    for root in ('"/etc/app-connector"', '"/var/lib/chromium"',
                 '"/opt/product-clients"'):
        assert root in added
    # The public product blocks are gateway traffic in the guest kernel too.
    for value in ("0x68180000U", "0x34540000U", "0x97650000U"):
        assert value in added
