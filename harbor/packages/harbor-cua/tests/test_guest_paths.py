"""The agent-visible guest layout uses neutral names, defined in one place."""

import re
from pathlib import Path

from harbor_cua import guest_paths

SOURCE = Path(guest_paths.__file__).resolve().parent
REPOSITORY = SOURCE.parents[3]
# Names that reveal the evaluation harness to an agent listing the computer.
LEAKY = re.compile(
    r"/opt/harbor-|/usr/local/(lib|share)/harbor\b|/var/lib/harbor\b|lifeworld-browser"
)


def test_layout_constants_are_neutral():
    values = [
        v for k, v in vars(guest_paths).items() if k.isupper() and isinstance(v, str)
    ]
    assert values and all("harbor" not in v and "lifeworld" not in v for v in values)


def test_shipped_guest_code_has_no_harness_paths():
    shipped = [
        *SOURCE.glob("*.py"),
        *SOURCE.glob("*.mjs"),
        *(REPOSITORY / "src/harbor/agents/lifeworld").glob("*.py"),
        REPOSITORY / "src/harbor/environments/lifeworld/environment.py",
        REPOSITORY / "adapters/lifeworld/desktop_apps/browser_policy.py",
    ]
    offenders = [str(p) for p in shipped if LEAKY.search(p.read_text())]
    assert not offenders


def test_javascript_clients_use_the_python_layout():
    for name in ("dsh_runtime_entry.mjs", "persistent_runtime_client.mjs"):
        text = (SOURCE / name).read_text()
        for path in re.findall(
            r"/opt/[a-z-]+/agents/|/usr/local/lib/[a-z-]+/clients/", text
        ):
            assert path.rstrip("/") in (
                guest_paths.AGENTS_ROOT,
                guest_paths.CLIENT_ROOT,
            )


def test_browser_profile_matches_the_adapter():
    adapter = (
        REPOSITORY / "adapters/lifeworld/desktop_apps/browser_policy.py"
    ).read_text()
    assert f'_USER_DATA_DIR = "{guest_paths.BROWSER_PROFILE}"' in adapter
