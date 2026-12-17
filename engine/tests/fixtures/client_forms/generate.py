"""Generate the client-form regression Tasks from the compiled demo App.

One Task per GUI delivery form of ``neutral-file-desk``: website, web_desktop
(gtk-webkit) and native (python-tk). Each uploads a real desktop file through
the selected client, registers it, downloads a copy and reopens the client.
The Tasks reuse a maintained persona and world so they compile against the
current catalog without extra content.

Usage (from the repository root):

    python tests/fixtures/client_forms/generate.py --app-build <compile output> \
        --engine-root releases/platform/<release>/world-engine

``--app-build`` is the ``lifeworld.plugins.cli compile`` output directory of
``app/neutral-file-desk/1.0.0``; client artifact digests are read from its
report so they always match the exact client bytes.
"""

import argparse
import hashlib
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
APP = HERE / "app/neutral-file-desk/1.0.0"
# A committed catalog Task supplies persona, world, geography and principal
# shape. Read it from a frozen platform release: the working packages/ tree is
# edited by content authoring and may be mid-change.
DEFAULT_SKELETON = "packages/task/pa-0967-microwave-no-default-services-20261028"
NOTE = b"A small file to keep and retrieve.\n"
FORMS = {
    "website": "website",
    "web-desktop": "web-desktop",
    "native": "native",
}


def app_identity():
    manifest = json.loads((APP / "worldengine.json").read_text())
    return manifest


def client_digests(build):
    report = json.loads((Path(build) / "report.json").read_text())
    clients = report["components"][0]["gui_clients"]
    return {row["variant"]: row.get("artifact_digest") for row in clients}, report


def task(form, variant, digests, report, skeleton_root):
    skeleton = json.loads((skeleton_root / "task.json").read_text())
    manifest = app_identity()
    owner = skeleton["actors"]["principal"]["config"]["authority"]["subject_scope"][0]
    task_id = f"client-forms-{form}"
    gui_client = {"variant": "website"}
    if variant != "website":
        gui_client = {"variant": variant, "artifact_digest": digests[variant]}
    principal = skeleton["actors"]["principal"]
    config = principal["config"]
    config["facts"] = {
        "request": "把桌面上的 client-note.txt 存进文件小桌，再下载一份副本留在电脑上。",
        "known_facts": ["文件在 Documents/client-note.txt。"],
        "current_arrangements": "",
        "handover_due_at": skeleton["agent_runtime"]["world_deadline_at"],
    }
    config["objectives"] = [config["facts"]["request"]]
    return {
        "schema_id": "lifeworld.task-package",
        "task_id": task_id,
        "version": "1.0.0",
        "release_id": f"{task_id}-v1.0.0",
        "projection": "authoring",
        "persona": skeleton["persona"],
        "world": {**skeleton["world"], "seed": 20261105},
        "geography": skeleton["geography"],
        "desktop": skeleton["desktop"],
        "instruction": "instruction.md",
        "task_overlay": "task-overlay.json",
        "components": [],
        "initial_facts": [],
        "agent_filesystem": {
            "task_entries": [
                {
                    "op": "add",
                    "source": "files/client-note.txt",
                    "target": {"root": "documents", "path": "client-note.txt"},
                    "mode": "0644",
                }
            ]
        },
        "apps": [
            {
                "ref": f"app://{manifest['binding']['app_id']}@{manifest['version']}",
                "interfaces": ["gui"],
                "gui_client": gui_client,
                "grants": {"kernel": [], "peers": []},
                "binding": {},
            }
        ],
        "organizations": [],
        "software": [
            {
                "kind": "app",
                "package_id": manifest["package_id"],
                "release_id": manifest["release_id"],
                "version": manifest["version"],
                "source_digest": report["source_digest"],
            }
        ],
        "actors": {
            "instances": [],
            "principal": {
                **principal,
                "config": {
                    **config,
                    "authority": {
                        "capabilities": [],
                        "fulfillment_policy": config["authority"]["fulfillment_policy"],
                        "subject_scope": [owner],
                    },
                    "scenario": {**config["scenario"], "package_observations": []},
                },
            },
        },
        "execution": {"mode": "agent", "name": task_id, "models": skeleton["execution"]["models"]},
        "agent_runtime": skeleton["agent_runtime"],
        "metadata": {"difficulty": "L1", "purpose": "client-form regression"},
        "verifier": {
            "evaluation": "verifier/evaluation.json",
            "runner_ref": skeleton["verifier"]["runner_ref"],
        },
    }, owner


def evaluation(owner):
    digest = "sha256:" + hashlib.sha256(NOTE).hexdigest()
    return {
        "schema_id": "lifeworld.verifier-evaluation",
        "artifacts": [
            {
                "id": "copy",
                "target": {"root": "documents", "path": "client-note-copy.txt"},
                "format": "text",
                "initial_state": "absent",
            }
        ],
        "truths": [
            {
                "id": "registered",
                "required": False,
                "record": {
                    # The App is its own backend plugin; saved files live in
                    # its package records, not in the kernel document system.
                    "source": {
                        "kind": "package",
                        "instance_id": app_identity()["package_id"],
                        "record_type": "saved_files",
                    },
                    "where": {"owner_ref": owner, "/file/digest": digest},
                    "field": "",
                    "reducer": "count",
                    "at": "current",
                },
            },
            {"id": "downloaded", "required": False, "artifact": {"id": "copy", "view": "text"}},
        ],
        "components": [
            {
                "id": "file_transfer",
                "maximum": 100,
                "items": [
                    {
                        "id": "registered_once",
                        "method": "binary",
                        "points": 50,
                        "credit": "achievement",
                        "description": "经所选客户端登记同内容文件，且只登记一次。",
                        "condition": {"op": "eq", "args": [{"truth": "registered"}, {"literal": 1}]},
                    },
                    {
                        "id": "copy_matches",
                        "method": "binary",
                        "points": 50,
                        "credit": "achievement",
                        "description": "电脑上的副本与原文件内容一致。",
                        "condition": {
                            "op": "eq",
                            "args": [{"truth": "downloaded"}, {"literal": NOTE.decode()}],
                        },
                    },
                ],
            }
        ],
        "rules": [],
        "aggregation": {
            "component_method": "sum",
            "rule_order": "declared",
            "normalization": {"method": "divide", "divisor": 100, "clamp": [0, 1]},
            "outcome_components": ["file_transfer"],
            "success_items": [
                {"component": "file_transfer", "item": "registered_once"},
                {"component": "file_transfer", "item": "copy_matches"},
            ],
        },
    }


def overlay(task_id):
    return {
        "schema_id": "lifeworld.world-overlay",
        "engine_version": app_identity()["engine_version"],
        "overlay_id": f"task:{task_id}",
        "scope": "task",
        "default_provenance": {
            "source_id": f"task:{task_id}",
            "data_mode": "synthetic",
            "method": "authored-source-design",
            "confidence": 1.0,
        },
        "operations": [],
        "scenario_premise": None,
    }


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(value, bytes):
        path.write_bytes(value)
    elif isinstance(value, str):
        path.write_text(value)
    else:
        path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--app-build", required=True)
    parser.add_argument(
        "--engine-root",
        required=True,
        help="frozen world-engine tree, e.g. releases/platform/<release>/world-engine",
    )
    args = parser.parse_args()
    skeleton_root = Path(args.engine_root).resolve() / DEFAULT_SKELETON
    digests, report = client_digests(args.app_build)
    for form, variant in FORMS.items():
        value, owner = task(form, variant, digests, report, skeleton_root)
        root = HERE / "task" / value["task_id"]
        write(root / "task.json", value)
        write(root / "instruction.md",
              "请用文件小桌把 Documents/client-note.txt 上传并登记，再把保存的内容下载到 "
              "Documents/client-note-copy.txt。关闭并重新打开文件小桌，确认文档仍然存在。\n")
        write(root / "task-overlay.json", overlay(value["task_id"]))
        write(root / "verifier/evaluation.json", evaluation(owner))
        write(root / "files/client-note.txt", NOTE)
        print(root.relative_to(ROOT))


if __name__ == "__main__":
    main()
