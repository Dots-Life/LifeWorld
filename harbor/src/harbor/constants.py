import os
from pathlib import Path

CACHE_DIR = Path("~/.cache/harbor").expanduser()
TASK_CACHE_DIR = CACHE_DIR / "tasks"
PACKAGE_CACHE_DIR = CACHE_DIR / "tasks" / "packages"
DATASET_CACHE_DIR = CACHE_DIR / "datasets"
NOTIFICATIONS_PATH = CACHE_DIR / "notifications.json"
DEFAULT_REGISTRY_URL = (
    "https://raw.githubusercontent.com/laude-institute/harbor/main/registry.json"
)
HARBOR_REGISTRY_WEBSITE_URL = "https://registry.harborframework.com"
HARBOR_REGISTRY_TASKS_URL = f"{HARBOR_REGISTRY_WEBSITE_URL}/tasks"
HARBOR_REGISTRY_DATASETS_URL = f"{HARBOR_REGISTRY_WEBSITE_URL}/datasets"
ARCHIVE_FILENAME = "dist.tar.gz"
ORG_NAME_PATTERN = r"^[a-zA-Z0-9][a-zA-Z0-9._-]*/[a-zA-Z0-9][a-zA-Z0-9._-]*$"
AGENT_POSTSETUP_TIMEOUT_SEC = 30
NEX_OSS_MOUNT_PATH = "/oss_data"
NEX_AGENT_CACHE_OSS_PREFIX = "nex-agent-cache"
NEX_AGENT_CACHE_MOUNT_ROOT = "/nex-agent-cache"
NEX_CLAUDE_PROXY_IMAGEVOLUME_IMAGE = os.environ.get(
    "NEX_CLAUDE_PROXY_IMAGEVOLUME_IMAGE", ""
)
NEX_CLAUDE_CODE_CACHE_DIR = "/run/proxy/cache/claude-code-cache"
NEX_SANDBOX_OVERRIDE_COMMAND = "/bin/bash"
NEX_STATIC_TMUX_OSS_DIR = NEX_OSS_MOUNT_PATH + "/cli-agent/static-tmux"
