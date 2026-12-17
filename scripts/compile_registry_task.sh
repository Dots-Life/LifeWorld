#!/usr/bin/env bash
# Compile one task from a content registry (a directory with catalog.json,
# task/, collections/ and the pinned app/organization/persona packages) inside
# the local Engine image, using the exact software/persona revisions the task
# pins (see scripts/compile_task.sh for why the image matters).
#
#   bash scripts/compile_registry_task.sh REGISTRY_DIR TASK_ID OUTPUT_DIR [ENGINE_IMAGE] [--python-cache-root DIR]
#
# OUTPUT_DIR must not exist.
# Optional shared Python wheel cache: pass --python-cache-root DIR or set
# LIFEWORLD_PYTHON_CACHE_ROOT so multiple tasks reuse compiled app dependencies.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REG=$(realpath "$1"); TASK_ID=$2; OUTPUT=$3; shift 3
IMAGE=""
CACHE_ROOT=${LIFEWORLD_PYTHON_CACHE_ROOT:-}
while [[ $# -gt 0 ]]; do
  case "$1" in
    --python-cache-root) CACHE_ROOT=$2; shift 2 ;;
    *) IMAGE=$1; shift ;;
  esac
done

[[ -f "$REG/catalog.json" ]] || { echo "Not a content registry (no catalog.json): $REG" >&2; exit 2; }
[[ -d "$REG/task/$TASK_ID" ]] || { echo "Unknown TASK_ID: $TASK_ID (see $REG/task/*)" >&2; exit 2; }

ARGS=()
while IFS= read -r line; do ARGS+=("$line"); done < <(python3 - "$REG" "$TASK_ID" <<'PY'
import json, sys
reg, task_id = sys.argv[1], sys.argv[2]
catalog = json.load(open(f"{reg}/catalog.json"))
task = json.load(open(f"{reg}/task/{task_id}/task.json"))
for row in task["software"]:
    ref = f"{row['kind']}://{row['package_id']}@{row['version']}"
    print("--software-source"); print(f"{reg}/{catalog['software'][ref]['path']}")
print("--persona-source"); print(f"{reg}/{catalog['personas'][task['persona']['ref']]['path']}")
PY
)
[[ -n "$CACHE_ROOT" ]] && ARGS+=(--python-cache-root "$CACHE_ROOT")

exec bash "$ROOT/scripts/compile_task.sh" \
  "$REG/task/$TASK_ID" "$OUTPUT" \
  "${ARGS[@]}" --content-root "$REG" \
  ${IMAGE:+"$IMAGE"}
