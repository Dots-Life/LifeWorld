"""Resolve declared process effects against installed, typed capability owners."""

import json

from worldengine_sdk import PluginError
from .contracts import capability
from ..apps.package_schema import AppPackageError


def permission_key(row):
    name = row.get("capability")
    if type(name) is not str or not name or name != name.strip():
        raise AppPackageError("process capability must be an exact nonempty name")
    return json.dumps(
        [row.get("instance_id", ""), row.get("capability", "")],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def process_contract(context, row, *, organization_ref="", process_id=""):
    name = row["capability"]
    instance_id = row.get("instance_id")
    if instance_id is None:
        if name not in context.kernel.registry.command_kinds():
            raise AppPackageError(f"unsupported process capability {name!r}")
        return capability(name, kind="command")
    if not context.has_system("plugins"):
        raise AppPackageError(f"unknown process package instance {instance_id!r}")
    runtime = context.get_system("plugins").instances.get(instance_id)
    if runtime is None:
        raise AppPackageError(f"unknown process package instance {instance_id!r}")
    try:
        contract = runtime.process_command_contract(name)
        if organization_ref:
            runtime.authorize_process(name, organization_ref, process_id)
        return contract
    except PluginError as exc:
        raise AppPackageError(
            f"{instance_id}/{name}: {exc.code}: {exc.message}"
        ) from exc
