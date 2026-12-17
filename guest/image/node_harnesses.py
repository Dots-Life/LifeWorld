"""Install the two npm-locked runtimes while a guest image is still unbound.

Only npm's integrity-checked dependency graph is admitted. Lifecycle scripts
cannot download unrecorded binaries or mutate the pinned dependency closure.
"""

import json
from pathlib import Path

from dsh_timeout_patch import install_patch as install_dsh_timeout_patch
from guest_paths import AGENTS_ROOT, BUILD_ROOT, relative
from openclaw_broadcast_observer import install_patch as install_broadcast_observer
from openclaw_cron_patch import install_patch
from openclaw_error_patch import install_patch as install_error_patch


def install_node_harnesses(
    root, sources, *, guest, sha256, copy_readonly, root_owned, symlink
):
    recipes = Path(__file__).with_name("node_harnesses")
    versions = {}
    patches = {}
    for name in ("openclaw", "dsh"):
        lock = sources[name]
        recipe = recipes / name
        destination = root / relative(AGENTS_ROOT) / name
        destination.mkdir(parents=True, exist_ok=True)
        for filename, key in (
            ("package.json", "package_sha256"),
            ("package-lock.json", "lock_sha256"),
        ):
            source = recipe / filename
            if sha256(source) != lock[key]:
                raise ValueError(
                    "native npm recipe differs from its source lock: " + name
                )
            copy_readonly(source, destination / filename)
        guest(
            root,
            "/usr/local/bin/npm",
            "ci",
            "--omit=dev",
            "--ignore-scripts",
            "--no-audit",
            "--no-fund",
            "--prefix",
            AGENTS_ROOT + "/" + name,
            "--cache",
            BUILD_ROOT + "/npm-cache",
            "--no-update-notifier",
        )
        manifest = destination / "node_modules" / lock["package"] / "package.json"
        version = json.loads(manifest.read_text())["version"]
        if version != lock["version"]:
            raise ValueError(
                "installed native npm runtime differs from its pinned version"
            )
        versions[name] = version
        if name == "openclaw":
            patches[name] = install_patch(destination / "node_modules/openclaw", lock)
            patches[name]["broadcast_observer"] = install_broadcast_observer(
                destination / "node_modules/openclaw", lock
            )
            patches[name]["attempt_error"] = install_error_patch(
                destination / "node_modules/openclaw", lock
            )
            symlink(
                root,
                AGENTS_ROOT + "/openclaw/node_modules/openclaw/openclaw.mjs",
                "/usr/local/bin/openclaw",
            )
        else:
            patches[name] = {
                "stream_timeout": install_dsh_timeout_patch(
                    destination / "node_modules/@deepseek-ai/dsh-llm-pi-ai", lock
                )
            }
            symlink(
                root,
                AGENTS_ROOT
                + "/dsh/node_modules/@deepseek-ai/dsh-sdk-jsonrpc-demo/lib/packaged-bin.js",
                "/usr/local/bin/dsh-jsonrpc-agent",
            )
        root_owned(destination)
    # These are the only native addons needed by the selected GUI/shell stacks.
    for prefix, module in (
        ("openclaw", "sharp"),
        ("openclaw", "@lydell/node-pty"),
        ("dsh", "sharp"),
    ):
        guest(
            root,
            "/usr/local/bin/node",
            "-e",
            "require("
            + json.dumps(AGENTS_ROOT + "/" + prefix + "/node_modules/" + module)
            + ")",
        )
    return versions, patches
