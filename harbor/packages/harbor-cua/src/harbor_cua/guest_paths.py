"""Guest filesystem layout visible to the evaluated agent.

Every path an agent could list inside the computer uses this neutral naming.
The native guest image builder (world-engine harbor/native_guest/guest_paths.py)
installs to the same paths; tests keep the two and the JavaScript clients in sync.
"""

ROOT_NAME = "desktop-helpers"

# Preinstalled native agent CLIs and the OpenHands interpreter.
AGENTS_ROOT = f"/opt/{ROOT_NAME}/agents"
PYTHON_ROOT = f"/opt/{ROOT_NAME}/python"
BOOTSTRAP_ROOT = f"/opt/{ROOT_NAME}/bootstrap"

# Root-owned controller clients copied into the image.
CLIENT_ROOT = f"/usr/local/lib/{ROOT_NAME}/clients"
SHARE_ROOT = f"/usr/local/share/{ROOT_NAME}"
AGENTS_RECEIPT = f"{SHARE_ROOT}/agents.json"

# Per-session native transport directories and install staging.
STATE_ROOT = f"/var/lib/{ROOT_NAME}"
SESSIONS_ROOT = f"{STATE_ROOT}/sessions"
OPENHANDS_INSTALL_ROOT = f"{STATE_ROOT}/openhands-install"
BROWSER_ROOT = "/var/lib/chromium"
BROWSER_PROFILE = f"{BROWSER_ROOT}/profile"


def agent_path(name: str, *parts: str) -> str:
    return "/".join((AGENTS_ROOT, name, *parts))


def client_path(name: str) -> str:
    return f"{CLIENT_ROOT}/{name}"


def session_root(identity: str) -> str:
    return f"{SESSIONS_ROOT}/{identity}"
