#!/usr/bin/env bash
# Compile a task source into a Harbor-ready task build, using the exact
# Python/Engine/SDK environment the local World Engine image provides.
#
# Why this exists: each app's compiled runtime is locked to the Python,
# native libraries, SDK and Engine-version fingerprint of the Engine that
# compiled it (lifeworld/plugins/packaging.py: python_runtime_root). A task
# built against any other environment -- including a locally installed
# python3.13 outside the image -- fails at World startup with:
#   "product runtime cannot be loaded: Python runtime environment differs
#    from the locked Engine/SDK; rebuild the package"
# so compilation must run inside the same image Docker will start the World
# Engine from.
#
#   bash scripts/compile_task.sh TASK_SOURCE_DIR OUTPUT_DIR \
#       --software-source DIR [--software-source DIR ...] \
#       [--persona-source DIR] [--content-root DIR] [--python-cache-root DIR] \
#       [ENGINE_IMAGE]
#
# TASK_SOURCE_DIR must contain task.json (an authored task package). Every
# app/organization the task's software list names needs its own
# --software-source pointing at that package's source directory (or a ZIP).
# ENGINE_IMAGE defaults to the image scripts/build_engine_image.sh reports
# (building it first if missing).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SOURCE=$(realpath "$1"); OUTPUT=$(realpath -m "$2"); shift 2

ARGS=()
IMAGE=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --software-source|--persona-source|--content-root|--dataset-root|--python-cache-root)
      ARGS+=("$1" "$(realpath -m "$2")"); shift 2 ;;
    *)
      IMAGE="$1"; shift ;;
  esac
done
[[ -n "$IMAGE" ]] || IMAGE=$(bash "$ROOT/scripts/build_engine_image.sh" 2>/dev/null | tail -1)

[[ -d "$SOURCE" ]] || { echo "TASK_SOURCE_DIR not found: $SOURCE" >&2; exit 2; }
[[ -e "$OUTPUT" ]] && { echo "OUTPUT_DIR must not exist: $OUTPUT" >&2; exit 2; }
mkdir -p "$OUTPUT"

# Mount every source path (and CONTENT_ROOT, if given) read-only at its own
# host path, so --software-source/--content-root arguments resolve unchanged
# inside the container.
MOUNTS=(-v "$SOURCE:$SOURCE:ro" -v "$OUTPUT:$OUTPUT")
for ((i = 0; i < ${#ARGS[@]}; i += 2)); do
  case "${ARGS[i]}" in
    --python-cache-root) mkdir -p "${ARGS[i+1]}"; MOUNTS+=(-v "${ARGS[i+1]}:${ARGS[i+1]}") ;;
    *) MOUNTS+=(-v "${ARGS[i+1]}:${ARGS[i+1]}:ro") ;;
  esac
done

echo "==> Compiling with $IMAGE" >&2
docker run --rm "${MOUNTS[@]}" \
  -e PYTHONDONTWRITEBYTECODE=1 -e PYTHONPATH=/engine \
  -e LIFEWORLD_DEVELOPMENT_BUILD_TIMEOUT_SEC="${LIFEWORLD_DEVELOPMENT_BUILD_TIMEOUT_SEC:-1800}" \
  "$IMAGE" python3 -m lifeworld.plugins.cli compile-task "$SOURCE" \
    --output "$OUTPUT" "${ARGS[@]}" >&2

python3 -c "
import json
r = json.load(open('$OUTPUT/report.json'))
print(r.get('status'), r.get('error', ''))
"
echo "$OUTPUT/task"
