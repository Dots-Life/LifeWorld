"""Controller-side interpretation of the selected, sealed client artifact."""

import base64
import json
import re
import shlex


RUNTIME = "/usr/local/lib/product-clients/client_runtime.py"
INSTALLER = "/usr/local/lib/product-clients/install_client.py"
ADAPTERS = {
    "gtk-webkit": ("web_desktop", ["python-3.10", "gtk-3.0", "webkit2-4.1"]),
    "python-tk": ("native", ["python-3.10", "tk-8.6"]),
}


def validate_selection(value):
    if type(value) is not dict:
        raise ValueError("GUI client selection must be an object")
    if value == {}:
        return value
    if value.get("kind") == "website":
        if (
            set(value) != {"variant", "kind", "adapter"}
            or value["variant"] != "website"
            or value["adapter"] not in {"renderer", "static"}
        ):
            raise ValueError("Invalid website client selection")
        return value
    if set(value) != {
        "variant",
        "kind",
        "adapter",
        "target",
        "dependencies",
        "artifact_digest",
    }:
        raise ValueError("Invalid desktop client selection")
    if (
        type(value["variant"]) is not str
        or not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", value["variant"])
        or value["variant"] == "website"
    ):
        raise ValueError("Invalid desktop client variant")
    adapter = value["adapter"]
    if type(adapter) is not str or adapter not in ADAPTERS:
        raise ValueError("Unsupported desktop client adapter")
    kind, dependencies = ADAPTERS[adapter]
    if (
        value["kind"] != kind
        or value["target"] != "linux-x86_64"
        or value["dependencies"] != dependencies
    ):
        raise ValueError("Unsupported desktop client target or runtime ABI")
    if type(value["artifact_digest"]) is not str or not re.fullmatch(
        r"sha256:[0-9a-f]{64}", value["artifact_digest"]
    ):
        raise ValueError("Invalid desktop client digest")
    return value


def desktop_bridge_ports(apps):
    """Controller-owned loopback endpoints for selected WebKit installations.

    This reserved range is outside control/model ports and ephemeral allocation.
    Packages and Task manifests cannot choose these trusted runtime endpoints.
    """
    selected = [app for app in apps if app.gui_client.get("kind") == "web_desktop"]
    if any(app.gui_client.get("adapter") != "gtk-webkit" for app in selected):
        raise ValueError("Unsupported local desktop bridge adapter")
    ids = sorted(app.app_id for app in selected)
    if len(ids) != len(set(ids)) or len(ids) > 1000:
        raise ValueError("Invalid or excessive WebKit client installations")
    return {app_id: 19000 + index for index, app_id in enumerate(ids)}


def configuration_path(user, app_id):
    if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", user) or not re.fullmatch(
        r"[a-z][a-z0-9_-]{0,63}", app_id
    ):
        raise ValueError("Invalid client user or application identity")
    # Runtime credentials live outside the user-owned home tree so an evaluated
    # shell cannot rename a parent directory and reopen them under an unguarded
    # path. The installer makes this root-owned and group-readable by the
    # selected desktop account.
    return f"/etc/app-connector/clients/{app_id}.json"


def launch_argv(user, app_id, *, check=False):
    return [
        "/usr/bin/python3",
        RUNTIME,
        *(["--check"] if check else []),
        configuration_path(user, app_id),
    ]


async def install_desktop(environment, app):
    selected = validate_selection(app.gui_client)
    if selected.get("kind") not in {"native", "web_desktop"}:
        raise ValueError("Client installation requires a selected desktop artifact")
    probe = await environment.exec(
        shlex.join(["/usr/bin/python3", RUNTIME, "--probe", selected["adapter"]]),
        timeout_sec=30,
    )
    if probe.return_code != 0:
        raise RuntimeError("client_runtime_unavailable: " + selected["adapter"])
    delivery = await environment._engine.request_privileged(
        "POST", "/client-installation", {"app_id": app.app_id, "gui_client": selected}
    )
    if delivery.get("gui_client") != selected:
        raise RuntimeError("client_installation_mismatch")
    body = {
        "app_id": app.app_id,
        "name": app.name,
        "user": environment._cua_user,
        "profile_id": environment._client_profile_id,
        "delivery": delivery,
        "bridge_port": desktop_bridge_ports(environment._gui_apps).get(app.app_id),
    }
    payload = base64.b64encode(json.dumps(body).encode()).decode()
    result = await environment.exec(
        "printf %s "
        + shlex.quote(payload)
        + " | base64 -d | /usr/bin/python3 -I "
        + INSTALLER,
        user="root",
        timeout_sec=60,
    )
    if result.return_code != 0:
        await environment._engine.request_privileged(
            "POST", "/client-session/revoke", {"app_id": app.app_id}
        )
        raise RuntimeError(
            "client_installation_failed: " + (result.stderr or "")[-500:]
        )
