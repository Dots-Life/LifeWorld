"""Guest filesystem layout visible to the evaluated agent (image side).

Mirrors dots-harbor ``harbor_cua.guest_paths``; ``tests/test_guest_paths.py``
keeps the two in sync. Agent-visible paths never name the evaluation harness.
"""

ROOT_NAME = "desktop-helpers"

AGENTS_ROOT = f"/opt/{ROOT_NAME}/agents"
PYTHON_ROOT = f"/opt/{ROOT_NAME}/python"
CLIENT_ROOT = f"/usr/local/lib/{ROOT_NAME}/clients"
SHARE_ROOT = f"/usr/local/share/{ROOT_NAME}"
AGENTS_RECEIPT = f"{SHARE_ROOT}/agents.json"
DESKTOP_PRODUCTS = f"{SHARE_ROOT}/desktop-products.json"
STATE_ROOT = f"/var/lib/{ROOT_NAME}"
BROWSER_ROOT = "/var/lib/chromium"
CONTROL_PORT = "computer-control"

# Build-only scratch (removed from the sealed image).
BUILD_ROOT = "/tmp/desktop-helpers-prebake"
PROBE_ROOT = "/tmp/desktop-helpers-probe"


def relative(path: str) -> str:
    """Image-tree path for an absolute guest path."""
    return path.lstrip("/")
